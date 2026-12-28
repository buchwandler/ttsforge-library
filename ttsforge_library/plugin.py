"""TTSForge CLI addon entry point."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .cli import app

SUPPORTED_ADDON_API_VERSION = 1

if TYPE_CHECKING:
    from ttsforge.addons import AddonRegistration


def register() -> AddonRegistration:
    """Register the library command with a compatible TTSForge host."""
    from ttsforge.addons import AddonRegistration

    return AddonRegistration(api_version=SUPPORTED_ADDON_API_VERSION, app=app)
