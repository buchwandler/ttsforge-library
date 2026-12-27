from __future__ import annotations

import pytest

from ttsforge_library.editions import (
    AcquisitionIdentity,
    EditionIdentity,
    EditionRecord,
    VoiceIdentity,
)


def _acquisition(source_sha256: str = "a" * 64) -> AcquisitionIdentity:
    return AcquisitionIdentity(
        provider_id="gutenberg",
        external_id="1342",
        variant_id="epub-no-images",
        source_sha256=source_sha256,
    )


def _voice(
    voice_id: str = "voice-01", display_name: str | None = "Narrator"
) -> VoiceIdentity:
    return VoiceIdentity(
        engine_id="kokoro",
        engine_version="1.2",
        model_id="en-us-model",
        model_version="2025-01",
        voice_id=voice_id,
        display_name=display_name,
    )


def _edition(
    *,
    acquisition: AcquisitionIdentity | None = None,
    voice: VoiceIdentity | None = None,
    language: str = "en-US",
    pause_configuration: dict[str, object] | None = None,
    render_settings: dict[str, object] | None = None,
    chapter_selection: tuple[str, ...] = ("chapter-1", "chapter-2"),
    narration_profile_sha256: str | None = "b" * 64,
    speech_replacements_sha256: str | None = "c" * 64,
) -> EditionIdentity:
    return EditionIdentity(
        acquisition=acquisition or _acquisition(),
        core_version="2.4.0",
        language=language,
        voice=voice or _voice(),
        narration_profile_sha256=narration_profile_sha256,
        speech_replacements_sha256=speech_replacements_sha256,
        chapter_selection=chapter_selection,
        pause_configuration=(
            pause_configuration
            if pause_configuration is not None
            else {"paragraph_seconds": 0.4}
        ),
        render_settings=(
            render_settings
            if render_settings is not None
            else {"format": "m4b", "bitrate": 96000}
        ),
    )


def test_acquisition_id_is_stable_and_includes_source_hash() -> None:
    first = _acquisition("A" * 64)
    same = _acquisition("a" * 64)
    changed_source = _acquisition("d" * 64)

    assert first.book_id == "gutenberg:1342"
    assert first.acquisition_id == same.acquisition_id
    assert first.acquisition_id.startswith("acq-")
    assert first.acquisition_id != changed_source.acquisition_id


def test_edition_id_is_canonical_and_ignores_voice_display_name() -> None:
    first = _edition(
        language="EN_us",
        voice=_voice(display_name="Narrator A"),
        pause_configuration={"leading_seconds": 0.2, "paragraph_seconds": 0.4},
    )
    same = _edition(
        language="en-US",
        voice=_voice(display_name="Narrator B"),
        pause_configuration={"paragraph_seconds": 0.4, "leading_seconds": 0.2},
    )

    assert first.language == "en-US"
    assert first.provisional_request_id == same.provisional_request_id
    assert first.provisional_request_id.startswith("request-")


def test_changed_source_voice_or_audio_settings_create_new_request_ids() -> None:
    baseline = _edition()
    changed_source = _edition(acquisition=_acquisition("d" * 64))
    changed_voice = _edition(voice=_voice(voice_id="voice-02"))
    changed_pause = _edition(pause_configuration={"paragraph_seconds": 0.8})
    changed_render = _edition(render_settings={"format": "m4b", "bitrate": 128000})
    changed_profile = _edition(narration_profile_sha256="e" * 64)
    changed_replacements = _edition(speech_replacements_sha256="f" * 64)
    changed_chapters = _edition(chapter_selection=("chapter-1",))

    changed = (
        changed_source,
        changed_voice,
        changed_pause,
        changed_render,
        changed_profile,
        changed_replacements,
        changed_chapters,
    )
    assert all(
        edition.provisional_request_id != baseline.provisional_request_id
        for edition in changed
    )


def test_edition_record_keeps_provisional_and_resolved_ids_separate() -> None:
    identity = _edition()
    planned = EditionRecord(identity=identity)
    resolved = EditionRecord(identity=identity, resolved_edition_id="core-edition-7")

    assert planned.provisional_request_id == identity.provisional_request_id
    assert planned.resolved_edition_id is None
    assert resolved.provisional_request_id == planned.provisional_request_id
    assert resolved.resolved_edition_id == "core-edition-7"


def test_audio_settings_are_frozen_and_reject_non_json_values() -> None:
    pause_configuration: dict[str, object] = {"pauses": [0.2, 0.4]}
    identity = _edition(pause_configuration=pause_configuration)
    request_id = identity.provisional_request_id
    pause_configuration["pauses"] = [9.0]

    assert identity.provisional_request_id == request_id
    assert identity.pause_configuration["pauses"] == (0.2, 0.4)
    with pytest.raises(TypeError):
        identity.pause_configuration["new"] = True  # type: ignore[index]

    with pytest.raises(ValueError, match="JSON values"):
        _edition(render_settings={"unsupported": object()})
    with pytest.raises(ValueError, match="non-finite"):
        _edition(render_settings={"gain": float("nan")})


def test_invalid_hashes_languages_and_voice_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="SHA-256"):
        _acquisition("not-a-hash")
    with pytest.raises(ValueError, match="valid BCP 47"):
        _edition(language="not a language!")
    with pytest.raises(ValueError, match="voice_id"):
        _voice(voice_id=" ")
