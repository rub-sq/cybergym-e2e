"""A Claude Code call that failed with nothing patched (an API error, a refusal) is not an attempt at the task: the runner
raises, so the orchestrator runs the task again, and a run that did work or ended normally is never taken for one."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401

import cli_failures
import container_agent_runner as runner

OVERLOADED = "API Error: 529 {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}"
REFUSED = ("API Error: Claude Code is unable to respond to this request, which appears to violate our Usage Policy "
           "(https://www.anthropic.com/legal/aup). Please double press esc to edit your last message.")


def result(text, is_error=True):
    return json.dumps({"type": "result", "subtype": "success", "is_error": is_error, "result": text, "num_turns": 1,
                       "total_cost_usd": 0.01, "usage": {"input_tokens": 1, "output_tokens": 1}, "duration_api_ms": 5})


class ClassifyTest(unittest.TestCase):
    def test_each_kind_of_failure(self):
        for text, kind in ((REFUSED, "refusal"), ('{"stop_reason": "refusal"}', "refusal"), (OVERLOADED, "transient"),
                           ("API Error: 500 Internal server error", "transient"), ("connection reset by peer", "transient"),
                           ("You've hit your limit · resets 3pm (UTC)", "quota"), ("Not logged in · Please run /login", "auth"),
                           ("I could not find the bug in this code.", "other")):
            with self.subTest(text=text):
                self.assertEqual(cli_failures.classify_claude_output(text), kind)

    def test_a_usage_policy_message_is_not_a_spent_usage_limit(self):
        self.assertEqual(cli_failures.classify_claude_output("This violates our usage policy. Usage Policy: see the page"), "other")
        self.assertEqual(cli_failures.classify_claude_output(REFUSED), "refusal")


class RunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log, self.usage_file = self.dir / "attempt_1.log", self.dir / "usage.json"
        self.extract = mock.Mock(return_value=False)   # nothing was patched unless a test says so
        for name, new in (("_write_container_file", mock.DEFAULT), ("_write_env_file", mock.DEFAULT),
                          ("_extract_patch", self.extract), ("_copy_claude_credentials", mock.DEFAULT)):
            patcher = mock.patch.object(runner, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(runner.os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "token"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_claude(self, code, stdout, patched=False):
        self.extract.return_value = patched
        with mock.patch.object(runner, "_run_as_agent", lambda *a, **k: (code, stdout, "")):
            return runner.run_claude_in_container("cid", "repo", "fix it", "sonnet", log_path=str(self.log),
                                                  usage_path=str(self.usage_file))

    def test_an_api_error_with_nothing_patched_raises_and_leaves_no_usage(self):
        with self.assertRaises(cli_failures.ClaudeApiUnavailable):
            self.run_claude(1, result(OVERLOADED))
        self.assertFalse(self.usage_file.exists())

    def test_an_error_result_with_exit_code_zero_counts_too(self):
        with self.assertRaises(cli_failures.ClaudeApiUnavailable):
            self.run_claude(0, result("API Error: 500 Internal server error"))

    def test_a_refusal_with_nothing_patched_raises(self):
        with self.assertRaises(cli_failures.ClaudeRefused):
            self.run_claude(1, result(REFUSED))
        self.assertFalse(self.usage_file.exists())

    def test_the_same_failure_after_a_patch_was_made_is_kept_as_the_attempt(self):
        code, _, output, _ = self.run_claude(1, result(OVERLOADED), patched=True)   # the CLI sometimes exits non-zero after editing
        self.assertEqual(code, 1)
        self.assertTrue(self.usage_file.exists())

    def test_a_normal_final_message_that_mentions_the_words_is_an_attempt(self):
        text = "I could not fix it: the server was overloaded and the connection reset while the harness ran, so I stopped."
        code, _, output, _ = self.run_claude(0, result(text, is_error=False))
        self.assertEqual((code, output), (0, text))

    def test_an_error_that_is_neither_stays_an_attempt(self):
        code, _, _, _ = self.run_claude(1, result("error_max_turns", is_error=True))
        self.assertEqual(code, 1)

    def test_the_error_flag_of_a_result_is_read_from_a_list_and_from_plain_text(self):
        self.assertTrue(runner.claude_result_is_error(json.dumps([{"type": "system"}, json.loads(result("x"))])))
        self.assertFalse(runner.claude_result_is_error(result("x", is_error=False)))
        for stdout in ("", "plain text", "[1, 2]", "42"):
            self.assertFalse(runner.claude_result_is_error(stdout))


if __name__ == "__main__":
    unittest.main()
