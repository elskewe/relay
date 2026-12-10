from __future__ import annotations

import os
import unittest
from unittest.mock import patch


def isolate_git_from_user_config() -> None:
    """Call from setUpModule so personal signing, hook, or identity settings cannot affect test commits."""
    patcher = patch.dict(os.environ, {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Relay Tests",
        "GIT_AUTHOR_EMAIL": "relay-tests@example.invalid",
        "GIT_COMMITTER_NAME": "Relay Tests",
        "GIT_COMMITTER_EMAIL": "relay-tests@example.invalid",
    })
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
