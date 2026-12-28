from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest
import typer

from ttsforge_library import plugin


@dataclass(frozen=True)
class HostRegistration:
    api_version: int
    app: typer.Typer


@pytest.mark.parametrize("host_api_version", [1, 2])
def test_register_declares_library_api_without_echoing_host_version(
    monkeypatch: pytest.MonkeyPatch,
    host_api_version: int,
) -> None:
    host_addons = ModuleType("ttsforge.addons")
    host_addons.AddonRegistration = HostRegistration
    host_addons.ADDON_API_VERSION = host_api_version
    monkeypatch.setitem(sys.modules, "ttsforge.addons", host_addons)

    registration = plugin.register()

    assert registration.api_version == plugin.SUPPORTED_ADDON_API_VERSION == 1
    assert registration.app is plugin.app
    if host_api_version == 2:
        assert registration.api_version != host_api_version


def test_cli_and_plugin_import_without_optional_host() -> None:
    repository = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['ttsforge'] = None; "
            "import ttsforge_library.cli; import ttsforge_library.plugin",
        ],
        cwd=repository,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
