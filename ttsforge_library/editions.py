"""Stable source and audiobook edition identities."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ttsforge_library.models import normalize_bcp47

_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.IGNORECASE)


def _sha256(value: str, name: str) -> str:
    if not _SHA256.fullmatch(value):
        raise ValueError(f"{name} must be a 64-character SHA-256 digest.")
    return value.lower()


def _freeze_json(value: object, location: str) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{location} must not contain non-finite numbers.")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, object] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{location} keys must be strings.")
            frozen[key] = _freeze_json(nested, f"{location}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item, location) for item in value)
    raise ValueError(f"{location} must contain JSON values only.")


def _plain_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain_json(nested) for key, nested in value.items()}
    if isinstance(value, tuple):
        return [_plain_json(item) for item in value]
    return value


def _canonical_id(payload: Mapping[str, object]) -> str:
    serialized = json.dumps(
        _plain_json(payload),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class AcquisitionIdentity:
    provider_id: str
    external_id: str
    variant_id: str
    source_sha256: str

    def __post_init__(self) -> None:
        if not _PROVIDER_ID.fullmatch(self.provider_id):
            raise ValueError(f"Invalid provider ID: {self.provider_id!r}.")
        if not self.external_id.strip():
            raise ValueError("Provider external ID must not be empty.")
        if not self.variant_id.strip():
            raise ValueError("Acquisition variant ID must not be empty.")
        object.__setattr__(
            self, "source_sha256", _sha256(self.source_sha256, "source_sha256")
        )

    @property
    def book_id(self) -> str:
        return f"{self.provider_id}:{self.external_id}"

    @property
    def acquisition_id(self) -> str:
        return "acq-" + _canonical_id(
            {
                "provider_id": self.provider_id,
                "external_id": self.external_id,
                "variant_id": self.variant_id,
                "source_sha256": self.source_sha256,
            }
        )


@dataclass(frozen=True, slots=True)
class VoiceIdentity:
    engine_id: str
    model_id: str
    voice_id: str
    engine_version: str | None = None
    model_version: str | None = None
    voice_version: str | None = None
    display_name: str | None = None

    def __post_init__(self) -> None:
        for name in ("engine_id", "model_id", "voice_id"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be empty.")


@dataclass(frozen=True, slots=True)
class EditionIdentity:
    acquisition: AcquisitionIdentity
    core_version: str
    language: str
    voice: VoiceIdentity
    narration_profile_sha256: str | None = None
    speech_replacements_sha256: str | None = None
    chapter_selection: tuple[str, ...] = ()
    pause_configuration: Mapping[str, object] = field(default_factory=dict)
    render_settings: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.core_version.strip():
            raise ValueError("core_version must not be empty.")
        normalized_language = normalize_bcp47(self.language)
        if normalized_language is None:
            raise ValueError("language must be a valid BCP 47 tag.")
        object.__setattr__(self, "language", normalized_language)
        for name in ("narration_profile_sha256", "speech_replacements_sha256"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _sha256(value, name))
        if any(not chapter.strip() for chapter in self.chapter_selection):
            raise ValueError("chapter_selection entries must not be empty.")
        for name in ("pause_configuration", "render_settings"):
            value = getattr(self, name)
            if not isinstance(value, Mapping):
                raise ValueError(f"{name} must be a structured mapping.")
            frozen = _freeze_json(value, name)
            object.__setattr__(self, name, frozen)

    @property
    def provisional_request_id(self) -> str:
        return "request-" + _canonical_id(
            {
                "acquisition_id": self.acquisition.acquisition_id,
                "core_version": self.core_version,
                "language": self.language,
                "voice": {
                    "engine_id": self.voice.engine_id,
                    "engine_version": self.voice.engine_version,
                    "model_id": self.voice.model_id,
                    "model_version": self.voice.model_version,
                    "voice_id": self.voice.voice_id,
                    "voice_version": self.voice.voice_version,
                },
                "narration_profile_sha256": self.narration_profile_sha256,
                "speech_replacements_sha256": self.speech_replacements_sha256,
                "chapter_selection": self.chapter_selection,
                "pause_configuration": self.pause_configuration,
                "render_settings": self.render_settings,
            }
        )


@dataclass(frozen=True, slots=True)
class EditionRecord:
    identity: EditionIdentity
    resolved_edition_id: str | None = None

    def __post_init__(self) -> None:
        if (
            self.resolved_edition_id is not None
            and not self.resolved_edition_id.strip()
        ):
            raise ValueError("resolved_edition_id must not be empty when provided.")

    @property
    def provisional_request_id(self) -> str:
        return self.identity.provisional_request_id
