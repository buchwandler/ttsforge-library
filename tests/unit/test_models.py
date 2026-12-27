from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    Contributor,
    LanguageTag,
    RightsStatus,
    normalize_bcp47,
    sanitize_description,
)


def test_book_record_has_provider_qualified_identity_and_unknown_defaults() -> None:
    record = BookRecord(provider_id="gutenberg", external_id="123", title="A Book")

    assert record.book_id == "gutenberg:123"
    assert record.rights_status is RightsStatus.UNKNOWN
    assert record.languages == ()
    assert record.publication_date is None
    assert record.edition_date is None
    assert record.normalized_languages == ()


def test_rights_status_preserves_provider_classification() -> None:
    record = BookRecord(
        provider_id="gutenberg",
        external_id="123",
        title="A Book",
        rights_status=RightsStatus.RESTRICTED,
        rights_statement="Rights are restricted in this jurisdiction.",
    )

    assert record.rights_status is RightsStatus.RESTRICTED
    assert record.rights_statement == "Rights are restricted in this jurisdiction."


def test_languages_keep_raw_values_and_normalize_supported_tags() -> None:
    languages = tuple(
        LanguageTag.from_raw(value) for value in ("EN_us", "zh-hant-tw", "English!")
    )
    record = BookRecord(
        provider_id="standardebooks",
        external_id="example",
        title="A Book",
        languages=languages,
    )

    assert [language.raw for language in record.languages] == [
        "EN_us",
        "zh-hant-tw",
        "English!",
    ]
    assert record.normalized_languages == ("en-US", "zh-Hant-TW")
    assert normalize_bcp47("   ") is None
    assert normalize_bcp47("en--US") is None


def test_contributor_preserves_role_and_partial_dates() -> None:
    contributor = Contributor(
        name="Ada Example",
        role="translator",
        birth_date="1815",
        death_date="1852-11-27",
    )

    assert contributor.role == "translator"
    assert contributor.birth_date == "1815"
    assert contributor.death_date == "1852-11-27"


def test_acquisition_is_convertible_only_when_free_and_drm_free_are_explicit() -> None:
    unknown = AcquisitionVariant(
        variant_id="epub-images",
        url="https://example.test/book.epub",
        media_type="application/epub+zip",
        format="epub",
        size_bytes=1234,
        checksum_algorithm="sha256",
        checksum="abc123",
        is_free=True,
    )
    safe = AcquisitionVariant(
        variant_id="epub-no-images",
        url="https://example.test/book-no-images.epub",
        media_type="application/epub+zip",
        format="epub",
        is_free=True,
        drm_free=True,
    )

    assert not unknown.convertible
    assert safe.convertible


def test_record_rejects_bad_identity_metadata_and_naive_timestamps() -> None:
    with pytest.raises(ValueError, match="Invalid provider ID"):
        BookRecord(provider_id="Bad ID", external_id="123", title="A Book")

    with pytest.raises(ValueError, match="8192-byte limit"):
        BookRecord(
            provider_id="gutenberg",
            external_id="123",
            title="A Book",
            provider_metadata={"large": "x" * 8192},
        )

    with pytest.raises(ValueError, match="timezone-aware"):
        BookRecord(
            provider_id="gutenberg",
            external_id="123",
            title="A Book",
            provider_updated_at=datetime(2025, 1, 1),
        )

    record = BookRecord(
        provider_id="gutenberg",
        external_id="123",
        title="A Book",
        provider_updated_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    assert record.provider_updated_at is not None


@pytest.mark.parametrize("value", [True, -1.0, float("inf")])
def test_provider_popularity_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError, match="provider_popularity"):
        BookRecord(
            provider_id="gutenberg",
            external_id="123",
            title="A Book",
            provider_popularity=value,  # type: ignore[arg-type]
        )


def test_acquisition_rejects_invalid_size_and_embedded_url_credentials() -> None:
    with pytest.raises(ValueError, match="non-negative integer"):
        AcquisitionVariant(
            variant_id="epub",
            url="https://example.test/book.epub",
            media_type="application/epub+zip",
            format="epub",
            size_bytes=-1,
        )

    with pytest.raises(ValueError, match="embedded credentials"):
        AcquisitionVariant(
            variant_id="epub",
            url="https://user:password@example.test/book.epub",
            media_type="application/epub+zip",
            format="epub",
        )


def test_description_is_plain_text_without_scripts_or_terminal_controls() -> None:
    text = sanitize_description(
        "<p>Hello <b>reader</b></p><script>alert('no')</script> "
        "<style>.hidden{}</style>\x1b[31mworld\x1b[0m"
    )

    assert text == "Hello reader world"
