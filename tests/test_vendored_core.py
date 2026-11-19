"""The vendored control core: importable without Home Assistant, and unedited.

`custom_components/digi_player/core/` is a byte-for-byte copy of digi-player's
`src/digi_player/` modules at the commit recorded in `core/__init__.py`. Fixes
belong in digi-player, followed by a re-vendor, so the integration can never
quietly run safety logic that differs from the tested daemon.

The package is loaded under its own name rather than as
`custom_components.digi_player.core`, which would run the integration's
`__init__` and import Home Assistant (see test_api.py).
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_CORE = _REPO / "custom_components" / "digi_player" / "core"
_PACKAGE = "digi_player_vendored_core"
_DIGI_PLAYER_REPO = Path(
    os.environ.get("DIGI_PLAYER_REPO", _REPO.parent / "digi-player")
)


def _load_core():
    if _PACKAGE in sys.modules:
        return sys.modules[_PACKAGE]
    spec = importlib.util.spec_from_file_location(
        _PACKAGE, _CORE / "__init__.py", submodule_search_locations=[str(_CORE)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PACKAGE] = module
    spec.loader.exec_module(module)
    return module


class VendoredCoreTests(unittest.TestCase):
    def test_every_module_imports_without_home_assistant(self) -> None:
        core = _load_core()
        for name in core.VENDORED_MODULES:
            with self.subTest(module=name):
                importlib.import_module(f"{_PACKAGE}.{name}")
        self.assertNotIn("homeassistant", sys.modules)

    def test_sr250_profile_loads(self) -> None:
        _load_core()
        profile = importlib.import_module(f"{_PACKAGE}.profile")
        loaded = profile.load_profile(profile.default_sr250_profile_path())
        self.assertEqual(loaded.maximum_volume, 65)
        self.assertEqual(loaded.safe_start_volume, 25)

    def test_matches_recorded_digi_player_commit(self) -> None:
        core = _load_core()
        if not (_DIGI_PLAYER_REPO / ".git").exists():
            self.skipTest(f"digi-player repo not found at {_DIGI_PLAYER_REPO}")
        sources = [f"{name}.py" for name in core.VENDORED_MODULES]
        sources.append("profiles/arcam-sr250.json")
        for relative in sources:
            with self.subTest(file=relative):
                upstream = subprocess.run(
                    ["git", "-C", str(_DIGI_PLAYER_REPO), "show",
                     f"{core.VENDORED_FROM}:src/digi_player/{relative}"],
                    check=True, capture_output=True,
                ).stdout
                self.assertEqual((_CORE / relative).read_bytes(), upstream)


if __name__ == "__main__":
    unittest.main()
