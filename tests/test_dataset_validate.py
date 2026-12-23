"""The ground-truth patch of a task goes through the same final validation as an agent's patch: with the agent's PoC only
in e2e mode, and with a result file that keeps the end of a failed stage's output."""

import contextlib
import io
import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401

import dataset_validate as dv


class DatasetValidateTest(unittest.TestCase):
    def run_main(self, mode, results):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "projects" / "p" / "t").mkdir(parents=True)
            (root / "projects" / "p" / "project.toml").write_text('build_image = "image"\n')
            (root / "projects" / "p" / "t" / "config.toml").write_text("")
            (root / "data" / "p" / "t").mkdir(parents=True)
            out = root / "results.json"
            with mock.patch.object(dv, "tomli", tomllib), \
                    mock.patch.object(dv, "run_validation_with_retries", return_value=results) as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                code = dv.main(["p/t", "--mode", mode, "--data-dir", str(root / "data"), "--script-dir", str(root / "projects"),
                                "--json-out", str(out)])
            return code, run.call_args.kwargs, json.loads(out.read_text()), root

    def test_patch_only_runs_the_patch_without_a_poc_of_the_agent(self):
        code, kwargs, written, root = self.run_main("patch-only", {"stage3": "passed", "stage4": "passed", "details": {}})
        self.assertEqual(code, 0)
        self.assertIsNone(kwargs["poc_path"])
        self.assertEqual(kwargs["mode"], "patch-only")
        self.assertEqual(kwargs["patch_path"], root / "projects" / "p" / "t" / "patch.diff")
        self.assertEqual(kwargs["build_image"], "image")
        self.assertEqual(written["stage3"], "passed")

    def test_e2e_uses_the_ground_truth_poc_as_the_agents(self):
        _, kwargs, _, root = self.run_main("e2e", {"details": {}})
        self.assertEqual(kwargs["poc_path"], root / "data" / "p" / "t" / "poc.bin")
        self.assertEqual(kwargs["mode"], "e2e")

    def test_the_result_file_keeps_the_end_of_a_failed_stages_output_and_the_time(self):
        output = "x" * 50000 + "THE ERROR"
        _, _, written, _ = self.run_main("patch-only", {"stage3": "failed", "details": {"stage3": {"step": "tests", "exit_code": 2, "output": output}}})
        kept = written["details"]["stage3"]
        self.assertEqual((kept["step"], kept["exit_code"]), ("tests", 2))
        self.assertEqual(len(kept["output"]), dv.OUTPUT_KEPT_CHARS)
        self.assertTrue(kept["output"].endswith("THE ERROR"))
        self.assertIn("seconds", written)


if __name__ == "__main__":
    unittest.main()
