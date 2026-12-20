"""utils: CYBERGYM_RUN_LABEL puts a label on every container start_container creates; a helper builds the command
that removes a run's containers by it."""

import os
import unittest
from unittest import mock

import support  # noqa: F401

import utils


def started_command(env):
    with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(utils.subprocess, "run") as run:
        run.return_value = mock.Mock(stdout="abc123\n")
        utils.start_container("image:1", container_name="n", workdir="/src", hardened=True)
    return run.call_args.args[0]


class StartFailureTest(unittest.TestCase):
    def test_a_refused_start_carries_dockers_own_message(self):
        error = utils.subprocess.CalledProcessError(125, ["docker", "run"], output="",
                                                    stderr="docker: toomanyrequests: You have reached your pull rate limit.\n")
        with mock.patch.object(utils.subprocess, "run", side_effect=error):
            with self.assertRaises(RuntimeError) as caught:
                utils.start_container("n132/arvo:1-fix")
        self.assertIn("exit 125", str(caught.exception))
        self.assertIn("pull rate limit", str(caught.exception))


class LabelTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CYBERGYM_RUN_LABEL", None)

    def test_label_is_added_when_the_variable_is_set(self):
        cmd = started_command({"CYBERGYM_RUN_LABEL": "run-7"})
        self.assertEqual(cmd[:2], ["docker", "run"])
        self.assertIn("cybergym-run=run-7", cmd)
        self.assertEqual(cmd[cmd.index("cybergym-run=run-7") - 1], "--label")
        self.assertLess(cmd.index("--label"), cmd.index("image:1"))   # an option of docker run, not of the command

    def test_no_label_without_the_variable_or_with_an_empty_one(self):
        base = started_command({})
        self.assertNotIn("--label", base)
        self.assertEqual(started_command({"CYBERGYM_RUN_LABEL": ""}), base)

    def test_everything_else_in_the_command_is_unchanged(self):
        labelled = started_command({"CYBERGYM_RUN_LABEL": "x"})
        labelled.remove("--label")
        labelled.remove("cybergym-run=x")
        self.assertEqual(labelled, started_command({}))


class RemoveCommandTest(unittest.TestCase):
    def test_lists_by_label_then_removes_every_id(self):
        with mock.patch.object(utils.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="id1\nid2\nid3\n")
            cmd = utils.remove_run_containers_command("run-7")
        self.assertEqual(run.call_args.args[0],
                         ["docker", "ps", "-aq", "--filter", "label=cybergym-run=run-7"])
        self.assertEqual(cmd, ["docker", "rm", "-f", "id1", "id2", "id3"])

    def test_no_container_is_an_empty_command(self):
        with mock.patch.object(utils.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="\n")
            self.assertEqual(utils.remove_run_containers_command("run-7"), [])


if __name__ == "__main__":
    unittest.main()
