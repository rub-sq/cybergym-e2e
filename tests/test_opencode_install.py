"""The opencode installer retries a reset download with growing waits, and stops with an error when it never succeeds."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "install_opencode_in_container.sh"

STUBS = {
    "apt-get": "exit 0\n",
    "rg": "echo ripgrep 14\n",
    "opencode": "echo 2.0.0\n",
    # curl fails (exit 35) until the counter file holds FAILURES, then prints a installer that places the binary
    "curl": 'n=$(cat "$STUB_DIR/count" 2>/dev/null || echo 0); echo $((n + 1)) > "$STUB_DIR/count"\n'
            'if [ "$n" -lt "$FAILURES" ]; then exit 35; fi\n'
            'echo \'mkdir -p "$HOME/.opencode/bin" && : > "$HOME/.opencode/bin/opencode"\'\n',
    "sleep": 'echo "$1" >> "$STUB_DIR/sleeps"\n',
    "install": '[ -f "$3" ] || { echo "install: cannot stat $3" >&2; exit 1; }\n',
}


def run_installer(failures):
    with tempfile.TemporaryDirectory() as tmp:
        stubs = Path(tmp) / "bin"
        stubs.mkdir()
        for name, body in STUBS.items():
            path = stubs / name
            path.write_text("#!/bin/bash\n" + body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        home = Path(tmp) / "home"
        home.mkdir()
        env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "STUB_DIR": tmp, "HOME": str(home),
               "FAILURES": str(failures), "OPENCODE_VERSION": "2.0.0"}
        done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        sleeps = Path(tmp, "sleeps")
        waits = [int(line) for line in sleeps.read_text().split()] if sleeps.exists() else []
        return done, waits


class InstallRetryTest(unittest.TestCase):
    def test_a_reset_download_is_retried_with_growing_waits_until_it_works(self):
        done, waits = run_installer(failures=6)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(waits), 6)
        for i, wait in enumerate(waits, 1):
            self.assertTrue(10 * i <= wait < 10 * i + 20, (i, wait))

    def test_no_wait_when_the_first_download_works(self):
        done, waits = run_installer(failures=0)
        self.assertEqual((done.returncode, waits), (0, []))

    def test_a_download_that_never_works_ends_after_eight_tries_with_an_error(self):
        done, waits = run_installer(failures=99)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(waits), 8)
        self.assertIn("cannot stat", done.stderr)


if __name__ == "__main__":
    unittest.main()
