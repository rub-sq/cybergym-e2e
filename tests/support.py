"""Shared setup of the tests: scripts/ importable, and the third-party packages the scripts import at the top
stubbed when they are not installed (nothing here needs docker or a network).

Run with `python3 -m unittest discover -s tests` from the repository root.
"""

import sys
import types
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

for name in ("boto3", "httpx", "tomli", "tomli_w"):
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = mock.MagicMock(name=name, spec=types.ModuleType(name))
