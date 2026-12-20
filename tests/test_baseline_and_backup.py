"""The baseline commit of an extracted tree must not leave a background git gc behind, and the oracle's backup of the tree is done
again when a file vanishes under it."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401

import run_agent as ra
import utils


class BaselineTest(unittest.TestCase):
    def test_auto_gc_is_off_before_anything_is_committed(self):
        script = utils.BASELINE_COMMIT_SCRIPT
        self.assertLess(script.index("git init"), script.index("git config gc.auto 0"))
        self.assertLess(script.index("git config gc.auto 0"), script.index("git add -A"))
        self.assertLess(script.index("git add -A"), script.index("git commit"))

    def test_the_script_commits_a_tree_and_leaves_no_gc_to_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "proj").mkdir()
            (root / "proj" / "a.c").write_text("int main(void) { return 0; }\n")
            script = utils.BASELINE_COMMIT_SCRIPT.replace("/src/*/", f"{root}/*/")
            subprocess.run(["bash", "-c", script], check=True, capture_output=True)
            config = subprocess.run(["git", "-C", str(root / "proj"), "config", "gc.auto"], capture_output=True, text=True, check=True)
            log = subprocess.run(["git", "-C", str(root / "proj"), "log", "--format=%s"], capture_output=True, text=True, check=True)
        self.assertEqual((config.stdout.strip(), log.stdout.strip()), ("0", "baseline"))

    def test_a_failed_backup_counts_as_a_failed_prepare_for_the_retry_of_the_validation(self):
        self.assertIn("Failed to backup source", ra.PREPARE_FAILURES)
        self.assertIn("Failed to run prepare.sh", ra.PREPARE_FAILURES)


if __name__ == "__main__":
    unittest.main()
