"""container_agent_runner: Claude Code runs with --output-format json; its final message stays the log text and
its usage goes to a file."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401

import cli_failures
import container_agent_runner as runner

RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "duration_ms": 90000, "duration_api_ms": 61000,
    "num_turns": 7, "result": "Patched the bounds check.", "session_id": "abc", "total_cost_usd": 0.42,
    "usage": {"input_tokens": 120, "output_tokens": 800, "cache_creation_input_tokens": 5000,
              "cache_read_input_tokens": 40000},
}
USAGE = {"usage": RESULT["usage"], "total_cost_usd": 0.42, "num_turns": 7, "duration_api_ms": 61000}


class ParseTest(unittest.TestCase):
    def test_result_object(self):
        self.assertEqual(runner.parse_claude_output(json.dumps(RESULT)), ("Patched the bounds check.", USAGE))

    def test_verbose_list_uses_its_result_message(self):
        stdout = json.dumps([{"type": "system"}, {"type": "assistant"}, RESULT])
        self.assertEqual(runner.parse_claude_output(stdout), ("Patched the bounds check.", USAGE))

    def test_what_is_not_that_json_is_text(self):
        for stdout in ("Patched the bounds check.\n", "", '{"type": "result", "usage": ', "[1, 2]", "42",
                       '{"unrelated": true}'):
            with self.subTest(stdout=stdout):
                self.assertEqual(runner.parse_claude_output(stdout), (stdout, None))

    def test_an_error_result_without_text_keeps_the_raw_output(self):
        stdout = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 50,
                             "total_cost_usd": 1.5})
        self.assertEqual(runner.parse_claude_output(stdout), (stdout, {"total_cost_usd": 1.5, "num_turns": 50}))


class RunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log, self.usage_file = self.dir / "attempt_1.log", self.dir / "claude_usage_attempt_1.json"
        self.commands = []
        for name, new in (("_write_container_file", mock.DEFAULT), ("_write_env_file", mock.DEFAULT),
                          ("_extract_patch", mock.DEFAULT), ("_copy_claude_credentials", mock.DEFAULT)):
            patcher = mock.patch.object(runner, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(runner.os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "token"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_claude(self, code, stdout, stderr="", usage_path="default"):
        def fake_run_as_agent(container_id, run_cmd, description, timeout):
            self.commands.append(run_cmd)
            return code, stdout, stderr

        with mock.patch.object(runner, "_run_as_agent", fake_run_as_agent):
            return runner.run_claude_in_container(
                "cid", "repo", "fix it", "sonnet", log_path=str(self.log),
                usage_path=str(self.usage_file) if usage_path == "default" else usage_path)

    def test_json_output_format_and_the_final_message_stays_the_log(self):
        code, _, output, _ = self.run_claude(0, json.dumps(RESULT))
        self.assertIn("--output-format json ", self.commands[0])
        self.assertNotIn("--output-format text", self.commands[0])
        self.assertEqual((code, output), (0, "Patched the bounds check."))
        self.assertEqual(self.log.read_text(), "Patched the bounds check.")
        self.assertEqual(json.loads(self.usage_file.read_text()), USAGE)

    def test_stderr_follows_the_message_as_before(self):
        _, _, output, _ = self.run_claude(0, json.dumps(RESULT), stderr="warn")
        self.assertEqual(output, "Patched the bounds check.\n--- stderr ---\nwarn")

    def test_output_that_is_not_json_is_the_text_and_leaves_no_usage(self):
        self.usage_file.write_text("{}")   # an earlier run's file must not survive
        _, _, output, _ = self.run_claude(0, "plain final message\n")
        self.assertEqual((output, self.log.read_text()), ("plain final message\n", "plain final message\n"))
        self.assertFalse(self.usage_file.exists())

    def test_a_usage_file_that_cannot_be_written_does_not_fail_the_attempt(self):
        code, _, output, _ = self.run_claude(0, json.dumps(RESULT), usage_path=str(self.dir / "nope" / "u.json"))
        self.assertEqual((code, output), (0, "Patched the bounds check."))

    def test_no_usage_path_writes_nothing(self):
        self.run_claude(0, json.dumps(RESULT), usage_path=None)
        self.assertFalse(self.usage_file.exists())

    def test_a_spent_quota_in_the_json_result_still_raises_and_leaves_no_usage(self):
        limit = dict(RESULT, is_error=True, result="You've hit your limit · resets 3pm (UTC)")
        with self.assertRaises(cli_failures.ClaudeQuotaExhausted):
            self.run_claude(1, json.dumps(limit))
        self.assertFalse(self.usage_file.exists())

    def test_a_rejected_login_in_the_json_result_still_raises(self):
        denied = dict(RESULT, is_error=True, result="Not logged in · Please run /login")
        with self.assertRaises(cli_failures.ClaudeAuthError):
            self.run_claude(1, json.dumps(denied))


if __name__ == "__main__":
    unittest.main()
