"""The core must run without loading adapters or starting either agent."""

import subprocess
import sys
import unittest
from pathlib import Path


class Architecture(unittest.TestCase):
    def test_core_imports_stand_alone(self):
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import sys
import relay.core.workflow
for name in sys.modules:
    if name.startswith('relay.'):
        assert name.split('.')[1] == 'core', name
""",
            ],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
        )
