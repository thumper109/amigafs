#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compatibility shim: delegates to client/mock_server.py."""

from __future__ import annotations

import importlib.util as _importlib_util
import sys
from pathlib import Path

_CLIENT_DIR = str(Path(__file__).resolve().parent.parent / "client")
if _CLIENT_DIR not in sys.path:
    sys.path.insert(0, _CLIENT_DIR)

_spec = _importlib_util.spec_from_file_location(
    "_amigafs_client_mock_server",
    Path(_CLIENT_DIR) / "mock_server.py",
)
assert _spec is not None and _spec.loader is not None
_mod = _importlib_util.module_from_spec(_spec)
sys.modules[_spec.name] = _mod
_spec.loader.exec_module(_mod)

for _name in dir(_mod):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_mod, _name)

if __name__ == "__main__":
    raise SystemExit(_mod.main())
