"""Packaging invariants.

A PyPI version can never be reused, so a mismatch between the packaged version
and the one the library reports is the kind of mistake that is expensive to
undo. Cheaper to fail here.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import aiodahua

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _project() -> dict:
    return tomllib.loads(PYPROJECT.read_text())["project"]


class TestVersion:
    def test_matches_pyproject(self):
        assert aiodahua.__version__ == _project()["version"]

    def test_is_a_release_number(self):
        parts = aiodahua.__version__.split(".")
        assert len(parts) == 3, aiodahua.__version__
        assert all(p.isdigit() for p in parts), aiodahua.__version__


class TestPublicApi:
    def test_all_names_are_importable(self):
        """__all__ entries that do not resolve break `from aiodahua import X`
        for consumers without failing anything here otherwise."""
        missing = [n for n in aiodahua.__all__ if not hasattr(aiodahua, n)]
        assert missing == [], missing

    def test_client_and_brand_entry_points_present(self):
        for name in ("DahuaClient", "identify_brand", "DahuaUnsafeOperationError"):
            assert name in aiodahua.__all__, name


def test_oldest_lock_matches_the_declared_minimums():
    """CI tests the oldest versions from this lock. If a minimum moves and the
    lock does not, that job goes on testing versions nobody can install. The
    command that regenerates it is in the file's header."""
    minimums = dict(dep.split(">=") for dep in _project()["dependencies"])
    lock = PYPROJECT.with_name("oldest-deps.lock").read_text()
    pins = dict(re.findall(r"^([\w-]+)==([\w.]+)", lock, re.MULTILINE))
    for name, minimum in minimums.items():
        assert f"{pins[name]}.".startswith(f"{minimum}.")
