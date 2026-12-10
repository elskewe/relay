from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _app_test_support import app


class AppConfigTests(unittest.TestCase):
    def test_state_directory_uses_profile_location_and_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            env = {
                "LOCALAPPDATA": str(profile),
                "XDG_STATE_HOME": str(profile),
            }
            with patch.dict(os.environ, env, clear=True):
                expected = (
                    profile / "Relay" / "sessions"
                    if os.name == "nt"
                    else profile / "relay"
                )
                self.assertEqual(app.session_directory(), expected)

                custom = profile / "custom"
                os.environ["RELAY_STATE_DIR"] = str(custom)
                self.assertEqual(app.session_directory(), custom)


if __name__ == "__main__":
    unittest.main()
