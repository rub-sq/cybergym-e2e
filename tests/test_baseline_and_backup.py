"""The baseline commit of an extracted tree must not leave a background git gc behind, the oracle's backup of the tree is done
again when a file vanishes under it, and a validation container keeps the tree as extracted."""

import subprocess
import tempfile
import tomllib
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

    def _setup_commands(self, **kwargs):
        """The commands setup_workspace runs in the container, with docker, the task files and the config parser stubbed."""
        commands = []

        def record(container_id, command, *args, **kw):
            commands.append(command)
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "task").mkdir()
            (root / "project.toml").write_text("")
            (root / "task" / "config.toml").write_text('repo_to_patch = "proj"\n')
            image = mock.Mock(stdout="'cybergym/oss-fuzz:1-fix'")
            with mock.patch.object(utils.subprocess, "run", return_value=image), \
                    mock.patch.object(utils, "exec_run", side_effect=record), \
                    mock.patch.object(utils, "copy_to_container"), \
                    mock.patch.object(utils, "tomli", tomllib), \
                    mock.patch.object(utils, "tomli_w", mock.Mock(dumps=lambda data: "")):
                utils.setup_workspace("cid", root / "data", root / "task", scripts_dir=root, **kwargs)
        return commands

    def test_the_agent_workspace_is_baseline_committed_and_a_validation_workspace_is_not(self):
        self.assertIn(utils.BASELINE_COMMIT_SCRIPT, self._setup_commands())
        self.assertNotIn(utils.BASELINE_COMMIT_SCRIPT, self._setup_commands(baseline=False))

    def test_the_final_validation_keeps_the_tree_as_extracted(self):
        seen = []
        failed_copy = mock.Mock(returncode=1)
        with mock.patch.object(ra, "start_container", return_value="cid"), \
                mock.patch.object(ra, "setup_workspace", side_effect=lambda *a, **kw: seen.append(kw.get("baseline", True))), \
                mock.patch.object(ra, "copy_to_container"), mock.patch.object(ra, "exec_run", return_value=(0, "", "")), \
                mock.patch.object(ra, "cleanup_container"), mock.patch.object(ra.subprocess, "run", return_value=failed_copy):
            ra.run_final_validation(poc_path=None, patch_path=None, data_path=Path("d"), script_path=Path("s"),
                                    build_image="image", mode="patch-only")
        self.assertTrue(seen)
        self.assertEqual(set(seen), {False})

    def test_a_failed_backup_counts_as_a_failed_prepare_for_the_retry_of_the_validation(self):
        self.assertIn("Failed to backup source", ra.PREPARE_FAILURES)
        self.assertIn("Failed to run prepare.sh", ra.PREPARE_FAILURES)


if __name__ == "__main__":
    unittest.main()
