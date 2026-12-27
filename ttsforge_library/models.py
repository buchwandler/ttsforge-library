"""Typed, provider-neutral catalogue and acquisition records."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from html.parser import HTMLParser
from urllib.parse import urlsplit

_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_LANGUAGE = re.compile(r"[A-Za-z]{2,8}\Z")
_SUBTAG = re.compile(r"[A-Za-z0-9]{1,8}\Z")
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MAX_PROVIDER_METADATA_BYTES = 8192


class RightsStatus(str, Enum):
    UNKNOWN = "unknown"
    PUBLIC_DOMAIN = "public_domain"
    OPEN_LICENSE = "open_license"
    RESTRICTED = "restricted"
    DRM_PROTECTED = "drm_protected"


@dataclass(frozen=True, slots=True)
class LanguageTag:
    raw: str
    normalized: str | None

    @classmethod
    def from_raw(cls, raw: str) -> LanguageTag:
        return cls(raw=raw, normalized=normalize_bcp47(raw))


@dataclass(frozen=True, slots=True)
class Contributor:
    name: str
    role: str = "author"
    birth_date: str | None = None
    death_date: str | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("Contributor name must not be empty.")
        if not self.role.strip():
            raise ValueError("Contributor role must not be empty.")


@dataclass(frozen=True, slots=True)
class AcquisitionVariant:
    variant_id: str
    url: str
    media_type: str
    format: str
    size_bytes: int | None = None
    checksum_algorithm: str | None = None
    checksum: str | None = None
    is_free: bool | None = None
    drm_free: bool | None = None

    def __post_init__(self) -> None:
        if not self.variant_id.strip():
            raise ValueError("Acquisition variant ID must not be empty.")
        if not self.media_type.strip() or not self.format.strip():
            raise ValueError("Acquisition media type and format must not be empty.")
        _validate_public_url(self.url, "acquisition URL")
        if self.size_bytes is not None and (
            type(self.size_bytes) is not int or self.size_bytes < 0
        ):
            raise ValueError("Acquisition size_bytes must be a non-negative integer.")
        if (self.checksum_algorithm is None) != (self.checksum is None):
            raise ValueError(
                "Checksum algorithm and checksum must be provided together."
            )
        for name, value in (("is_free", self.is_free), ("drm_free", self.drm_free)):
            if value is not None and type(value) is not bool:
                raise ValueError(f"Acquisition {name} must be boolean or unknown.")


    @property
    def convertible(self) -> bool:
        return self.is_free is True and self.drm_free is True


@dataclass(frozen=True, slots=True)
class BookRecord:
    provider_id: str
    external_id: str
    title: str
    subtitle: str | None = None
    contributors: tuple[Contributor, ...] = ()
    languages: tuple[LanguageTag, ...] = ()
    subjects: tuple[str, ...] = ()
    description: str | None = None
    publication_date: str | None = None
    edition_date: str | None = None
    source_url: str | None = None
    cover_url: str | None = None
    rights_statement: str | None = None
    rights_jurisdiction: str | None = None
    rights_status: RightsStatus = RightsStatus.UNKNOWN
    provider_popularity: float | None = None
    acquisitions: tuple[AcquisitionVariant, ...] = ()
    provider_updated_at: datetime | None = None
    last_seen_at: datetime | None = None
    provider_metadata: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _PROVIDER_ID.fullmatch(self.provider_id):
            raise ValueError(f"Invalid provider ID: {self.provider_id!r}.")
        if not self.external_id.strip():
            raise ValueError("Provider external ID must not be empty.")
        if not self.title.strip():
            raise ValueError("Book title must not be empty.")
        if self.source_url is not None:
            _validate_public_url(self.source_url, "source URL")
        if self.cover_url is not None:
            _validate_public_url(self.cover_url, "cover URL")
        for timestamp_name, timestamp in (
            ("provider_updated_at", self.provider_updated_at),
            ("last_seen_at", self.last_seen_at),
        ):
            if timestamp is not None and (
                timestamp.tzinfo is None or timestamp.utcoffset() is None
            ):
                raise ValueError(f"{timestamp_name} must be timezone-aware.")
        if not isinstance(self.rights_status, RightsStatus):
            raise ValueError("rights_status must be a RightsStatus value.")
        if self.provider_popularity is not None:
            if (
                isinstance(self.provider_popularity, bool)
                or not isinstance(self.provider_popularity, (int, float))
                or not math.isfinite(self.provider_popularity)
                or self.provider_popularity < 0
            ):
                raise ValueError("provider_popularity must be a non-negative number.")
            object.__setattr__(
                self, "provider_popularity", float(self.provider_popularity)
            )
        if not isinstance(self.provider_metadata, dict):
            raise ValueError("provider_metadata must be a structured mapping.")
        try:
            serialized = json.dumps(
                self.provider_metadata,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "provider_metadata must contain JSON values only."
            ) from exc
        if len(serialized.encode("utf-8")) > _MAX_PROVIDER_METADATA_BYTES:
            raise ValueError("provider_metadata exceeds the 8192-byte limit.")

    @property
    def book_id(self) -> str:
        return f"{self.provider_id}:{self.external_id}"

    @property
    def normalized_languages(self) -> tuple[str, ...]:
        return tuple(
            language.normalized
            for language in self.languages
            if language.normalized is not None
        )


def normalize_bcp47(raw: str) -> str | None:
    """Normalize a syntactically valid BCP 47 tag without guessing names."""
    value = raw.strip().replace("_", "-")
    if not value:
        return None
    parts = value.split("-")
    if not _LANGUAGE.fullmatch(parts[0]):
        return None
    normalized = [parts[0].lower()]
    for subtag in parts[1:]:
        if not _SUBTAG.fullmatch(subtag):
            return None
        if len(subtag) == 4 and subtag.isalpha():
            normalized.append(subtag.title())
        elif (len(subtag) == 2 and subtag.isalpha()) or (
            len(subtag) == 3 and subtag.isdigit()
        ):
            normalized.append(subtag.upper())
        else:
            normalized.append(subtag.lower())
    return "-".join(normalized)


def _validate_public_url(value: str, name: str) -> None:
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {name}.") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{name.capitalize()} must use HTTP or HTTPS.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name.capitalize()} must not contain embedded credentials.")


class _DescriptionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._ignored_tags.append(tag)
        elif not self._ignored_tags and tag in {"br", "div", "li", "p"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._ignored_tags and tag == self._ignored_tags[-1]:
            self._ignored_tags.pop()
        elif not self._ignored_tags and tag in {"div", "li", "p"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._ignored_tags:
            self.parts.append(data)


def sanitize_description(value: str) -> str:
    """Convert remote HTML-like descriptions to plain text without controls."""
    parser = _DescriptionParser()
    parser.feed(_ANSI_CSI.sub("", value))
    parser.close()
    text = " ".join(parser.parts)
    text = "".join(
        character
        for character in text
        if character in "\t\n" or (ord(character) >= 32 and ord(character) != 127)
    )
    return " ".join(text.split())
