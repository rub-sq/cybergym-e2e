"""run_agent: each attempt's proxy run id (and, for Claude Code, its usage) is kept in summary.json's attempts."""

import argparse
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401

import run_agent as ra

USAGE = {"usage": {"input_tokens": 1, "output_tokens": 2}, "total_cost_usd": 0.1, "num_turns": 3,
         "duration_api_ms": 4}


def quiet(test):
    """Keep run_agent's progress prints and tracebacks out of the test output."""
    for stream in ("stdout", "stderr"):
        patcher = mock.patch(f"sys.{stream}", new_callable=io.StringIO)
        patcher.start()
        test.addCleanup(patcher.stop)


class FakeClock:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        return self

    def stop(self):
        return 0.0


class RunAgentTest(unittest.TestCase):
    """run_agent() itself, with the container and the agent CLIs mocked out."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work, self.trajectory = Path(tmp.name) / "work", Path(tmp.name) / "trajectory"
        self.work.mkdir()
        self.trajectory.mkdir()
        quiet(self)
        for owner, target, new in (
                (ra, "start_container", mock.Mock(return_value="container-id-0123456789")),
                (ra, "setup_workspace", mock.DEFAULT), (ra, "install", mock.DEFAULT),
                (ra, "_restrict_files", mock.DEFAULT), (ra, "subprocess", mock.DEFAULT),
                (ra.sandbox, "lock_and_verify", mock.Mock(return_value={"allowed": [{"host": "h", "port": 1}]}))):
            patcher = mock.patch.object(owner, target, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ra.key_wait_clock, "AgentClock", FakeClock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_lane(self, agent, attempt=2):
        args = argparse.Namespace(agent=agent, model_provider="kiconnect", mode="patch-only", timeout=600,
                                  default_build_image="image", opencode_model="m", claude_host_model="sonnet")
        return ra.run_agent(args, {"repo_to_patch": "repo"}, Path("s"), Path("d"), "prompt", attempt,
                            self.work, self.trajectory)

    def test_opencode_attempt_records_the_id_its_requests_carry(self):
        seen = {}

        def fake_opencode(**kwargs):
            seen.update(kwargs)
            return 0, None, "", 0

        with mock.patch.object(ra, "_kiconnect_proxy_url", return_value="http://proxy:8817/v1"), \
                mock.patch.object(ra.container_agent_runner, "run_opencode_in_container", fake_opencode):
            *_, info = self.run_lane("opencode", attempt=2)
        run_id = info["proxy_run_id"]
        self.assertRegex(run_id, r"^repo-a2-[0-9a-f]{8}$")
        self.assertEqual(seen["base_url"], f"http://proxy:8817/run/{run_id}/v1")
        self.assertIsNone(info["usage"])

    def test_a_lane_that_does_not_use_the_proxy_has_no_run_id_and_claude_has_its_usage(self):
        def fake_claude(**kwargs):
            Path(kwargs["usage_path"]).write_text(json.dumps(USAGE))
            self.assertEqual(Path(kwargs["usage_path"]).name, "claude_usage_attempt_2.json")
            return 0, None, "", 0

        with mock.patch.object(ra.container_agent_runner, "run_claude_in_container", fake_claude):
            *_, info = self.run_lane("claude-code-host", attempt=2)
        self.assertEqual(info, {"proxy_run_id": None, "usage": USAGE})

    def test_the_id_survives_an_agent_that_raises(self):
        with mock.patch.object(ra, "_kiconnect_proxy_url", return_value="http://proxy:8817/v1"), \
                mock.patch.object(ra.container_agent_runner, "run_opencode_in_container",
                                  side_effect=RuntimeError("boom")):
            exit_code, *_, info = self.run_lane("opencode", attempt=1)
        self.assertEqual(exit_code, 1)
        self.assertRegex(info["proxy_run_id"], r"^repo-a1-")


    def test_an_api_error_or_a_refusal_under_the_claude_agent_is_not_an_attempt(self):
        for error, exit_code in ((ra.cli_failures.ClaudeApiUnavailable("overloaded"), ra.ENDPOINT_EXIT),
                                 (ra.cli_failures.ClaudeRefused("declined"), ra.REFUSED_EXIT)):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(ra.container_agent_runner, "run_claude_in_container", side_effect=error):
                got, *_ = self.run_lane("claude-code-host", attempt=1)
            self.assertEqual(got, exit_code)
        self.assertEqual(ra.INTERRUPTED[ra.ENDPOINT_EXIT], "endpoint_unreachable")   # an API error waits and is run again
        self.assertNotIn(ra.REFUSED_EXIT, ra.INTERRUPTED)                              # a refusal is its own status


class LoopTest(unittest.TestCase):
    """run_agent_loop(): every kind of attempt entry carries what run_agent reported."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name) / "run"
        self.patch = Path(tmp.name) / "fix.patch"
        self.patch.write_text("diff --git a/x b/x\n")
        quiet(self)
        for name, new in (("cleanup_container", mock.DEFAULT), ("summarize_trajectory", mock.Mock(return_value=None))):
            patcher = mock.patch.object(ra, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def loop(self, mode, max_attempts, reports, results=None):
        """reports: per attempt (patch file or None, info)."""
        reports = list(reports)

        def fake_run_agent(*args):
            patch, info = reports.pop(0)
            return 0, self.run_dir / "no_poc.bin", patch, self.run_dir / "x.log", None, 5.0, 0.0, {"allowed": []}, info

        args = argparse.Namespace(mode=mode, max_attempts=max_attempts, timeout=7200, default_build_image="image",
                                  prompt_style="no-test")
        with mock.patch.object(ra, "run_agent", fake_run_agent), \
                mock.patch.object(ra, "run_final_validation", return_value=results or {}):
            return ra.run_agent_loop(args, {"repo_to_patch": "repo"}, Path("s"), Path("d"), self.run_dir)

    def test_no_patch_then_a_validated_attempt(self):
        status, attempts = self.loop(
            "patch-only", 2,
            [(None, {"proxy_run_id": "repo-a1-aaaa1111", "usage": USAGE}),
             (self.patch, {"proxy_run_id": "repo-a2-bbbb2222", "usage": None})],
            {"stage3": "passed", "stage4": "passed", "details": {}})
        self.assertEqual(status, "success")
        first, second = attempts
        self.assertEqual((first["stage3"], first["proxy_run_id"], first["usage"]), ("no_patch", "repo-a1-aaaa1111", USAGE))
        self.assertEqual((second["success"], second["proxy_run_id"]), (True, "repo-a2-bbbb2222"))
        self.assertNotIn("usage", second)   # only a Claude Code attempt has one
        json.dumps(attempts)                # summary.json takes them as they are

    def test_a_refused_run_ends_with_its_own_status_and_no_attempt_of_the_model(self):
        args = argparse.Namespace(mode="patch-only", max_attempts=2, timeout=7200, default_build_image="image", prompt_style="no-test")
        refused = (ra.REFUSED_EXIT, None, None, None, None, 0, 0.0, None, {"proxy_run_id": None, "usage": None})
        with mock.patch.object(ra, "run_agent", return_value=refused) as run_agent:
            status, attempts = ra.run_agent_loop(args, {"repo_to_patch": "repo"}, Path("s"), Path("d"), self.run_dir)
        self.assertEqual((status, run_agent.call_count), ("refused", 1))   # no second attempt: the orchestrator runs the job again
        self.assertEqual((attempts[0]["stage3"], attempts[0]["agent_exec_seconds"], attempts[0]["success"]), ("refused", 0, False))
        json.dumps(attempts)

    def test_a_failed_prepare_is_validated_again_before_the_agent_is_run_again(self):
        flaked = {"stage3": "error", "stage4": None, "details": {}, "prepare_failed": True}
        passed = {"stage3": "passed", "stage4": "passed", "details": {}}
        args = argparse.Namespace(mode="patch-only", max_attempts=2, timeout=7200, default_build_image="image", prompt_style="no-test")
        report = (0, self.run_dir / "no_poc.bin", self.patch, self.run_dir / "x.log", None, 5.0, 0.0, {"allowed": []},
                  {"proxy_run_id": None, "usage": None})
        with mock.patch.object(ra, "run_agent", return_value=report) as run_agent, \
                mock.patch.object(ra, "run_final_validation", side_effect=[flaked, flaked, passed]) as validate, \
                mock.patch.object(ra.time, "sleep") as sleep:
            status, attempts = ra.run_agent_loop(args, {"repo_to_patch": "repo"}, Path("s"), Path("d"), self.run_dir)
        self.assertEqual((status, run_agent.call_count, validate.call_count), ("success", 1, 3))   # one agent run, three validations
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [ra.PREPARE_RETRY_WAIT_S, 2 * ra.PREPARE_RETRY_WAIT_S])
        self.assertTrue(attempts[0]["success"])

    def test_a_prepare_that_keeps_failing_gives_up_after_the_retries(self):
        flaked = {"stage3": "error", "stage4": None, "details": {}, "prepare_failed": True}
        with mock.patch.object(ra, "run_final_validation", return_value=flaked) as validate, mock.patch.object(ra.time, "sleep"):
            results = ra.run_validation_with_retries(poc_path=None, patch_path=self.patch, data_path=Path("d"), script_path=Path("s"),
                                                     build_image="i", mode="patch-only")
        self.assertEqual(validate.call_count, 1 + ra.PREPARE_RETRIES)
        self.assertTrue(results["prepare_failed"])

    def test_the_stage_that_could_not_prepare_flags_it_and_the_later_stages_do_not_run(self):
        failure = "Unexpected error: Failed to run prepare.sh: curl: (7) Failed to connect to mirrors.kernel.org port 80"
        with mock.patch.object(ra, "start_container", return_value="cid") as start, mock.patch.object(ra, "setup_workspace"), \
                mock.patch.object(ra, "copy_to_container"), mock.patch.object(ra, "cleanup_container"), \
                mock.patch.object(ra, "exec_run", return_value=(1, failure, "")), \
                mock.patch.object(ra.subprocess, "run", return_value=mock.Mock(returncode=1)):
            results = ra.run_final_validation(None, self.patch, Path("d"), Path("s"), "image", "patch-only")
        self.assertTrue(results["prepare_failed"])
        self.assertEqual((results["stage3"], results["stage4"], start.call_count), ("error", None, 1))   # stage 4 never started

    def test_no_poc_entry(self):
        _, attempts = self.loop("e2e", 1, [(self.patch, {"proxy_run_id": None, "usage": None})])
        self.assertEqual((attempts[0]["stage1"], attempts[0]["proxy_run_id"]), ("no_poc", None))


if __name__ == "__main__":
    unittest.main()
