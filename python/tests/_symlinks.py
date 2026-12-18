"""Whether this platform can create symlinks, for the tests that need them."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest


def _symlinks_supported() -> bool:
    """Probe once. Only a recognized unsupported-platform failure disables the symlink
    tests (an explicit skip); any other failure is a real error and propagates."""
    probe = Path(tempfile.mkdtemp(prefix="nodes-symlink-probe-"))
    try:
        (probe / "link").symlink_to(probe / "target")
        return True
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            return False
        raise
    finally:
        shutil.rmtree(probe, ignore_errors=True)


SYMLINKS = _symlinks_supported()
needs_symlinks = pytest.mark.skipif(not SYMLINKS, reason="symlinks unsupported on this platform")
