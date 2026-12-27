"""Standard Ebooks' public new-releases Atom feed adapter."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from datetime import datetime
from urllib.parse import urljoin, urlsplit

import httpx
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    Contributor,
    RightsStatus,
    sanitize_description,
)
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.sync import SyncSnapshot

_PROVIDER_ID = "standardebooks"
_BASE_URL = "https://standardebooks.org"
_FEED_URL = f"{_BASE_URL}/feeds/atom/new-releases"
_ATOM_NS = "http://www.w3.org/2005/Atom"
_MEDIA_NS = "http://search.yahoo.com/mrss/"
_NSMAP = {"atom": _ATOM_NS, "media": _MEDIA_NS}
_EPUB_MEDIA_TYPE = "application/epub+zip"
_EXTERNAL_ID = re.compile(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*\Z")


class StandardEbooksProvider:
    """Use only the open 15-item Atom feed, never the member-only full feed."""

    provider_id = _PROVIDER_ID
    display_name = "Standard Ebooks"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        user_agent: str = "TTSForge-Library (local catalogue client)",
        timeout_seconds: float = 30.0,
        minimum_request_interval_seconds: float = 2.0,
        max_feed_bytes: int = 4 * 1024 * 1024,
        max_entries: int = 100,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("user_agent must not be empty.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        if minimum_request_interval_seconds < 0:
            raise ValueError("minimum_request_interval_seconds must not be negative.")
        if min(max_feed_bytes, max_entries) <= 0:
            raise ValueError("Provider response limits must be positive.")
        self._user_agent = user_agent
        self._timeout_seconds = timeout_seconds
        self._minimum_request_interval_seconds = minimum_request_interval_seconds
        self._max_feed_bytes = max_feed_bytes
        self._max_entries = max_entries
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        self._last_request_at: float | None = None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> StandardEbooksProvider:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def fetch_catalogue(
        self, *, etag: str | None = None, last_modified: str | None = None
    ) -> SyncSnapshot:
        """Fetch the documented public new-releases feed as a partial snapshot."""
        validators: dict[str, str] = {}
        if etag:
            validators["If-None-Match"] = etag
        if last_modified:
            validators["If-Modified-Since"] = last_modified
        status, headers, body = self._request(validators)
        if status == 304:
            return SyncSnapshot(
                provider_id=self.provider_id,
                display_name=self.display_name,
                records=(),
                is_complete=False,
                base_url=_BASE_URL,
                etag=headers.get("etag") or etag,
                last_modified=headers.get("last-modified") or last_modified,
                not_modified=True,
            )
        try:
            records = self._parse_feed(body)
        except (DefusedXmlException, ElementTree.ParseError, ValueError) as exc:
            raise ProviderError(
                self.provider_id,
                "catalogue_invalid",
                "Standard Ebooks returned an invalid public feed.",
            ) from exc
        return SyncSnapshot(
            provider_id=self.provider_id,
            display_name=self.display_name,
            records=records,
            is_complete=False,
            base_url=_BASE_URL,
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
        )

    def get_book(self, external_id: str) -> BookRecord:
        """Find one ebook in the current public 15-item feed."""
        if not _EXTERNAL_ID.fullmatch(external_id):
            raise ValueError("Standard Ebooks IDs must use author/ebook-slug form.")
        snapshot = self.fetch_catalogue()
        for record in snapshot.records:
            if record.external_id == external_id:
                return record
        raise ProviderError(
            self.provider_id,
            "book_not_in_public_feed",
            "The ebook is not present in the current public new-releases feed.",
        )

    def _parse_feed(self, body: bytes) -> tuple[BookRecord, ...]:
        root = ElementTree.fromstring(body)
        if root.tag != f"{{{_ATOM_NS}}}feed":
            raise ValueError("Feed root is not Atom.")
        entries = root.findall("atom:entry", _NSMAP)
        if len(entries) > self._max_entries:
            raise ValueError("Feed exceeds the entry limit.")
        publisher = self._text(root.find("atom:author/atom:name", _NSMAP))
        records = tuple(self._parse_entry(entry, publisher) for entry in entries)
        return records

    def _parse_entry(
        self, entry: ElementTree.Element, publisher: str
    ) -> BookRecord:
        entry_url = self._official_url(self._text(entry.find("atom:id", _NSMAP)))
        path = urlsplit(entry_url).path
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "ebooks":
            raise ValueError("Feed entry ID is not a Standard Ebooks URL.")
        external_id = "/".join(parts[1:])
        if not _EXTERNAL_ID.fullmatch(external_id):
            raise ValueError("Feed entry ID has an invalid ebook slug.")
        title = self._text(entry.find("atom:title", _NSMAP))
        if not title:
            raise ValueError("Feed entry has no title.")
        contributors = tuple(
            Contributor(name=name)
            for author in entry.findall("atom:author", _NSMAP)
            if (name := self._text(author.find("atom:name", _NSMAP)))
        )
        subjects = tuple(
            category.get("term", "").strip()
            for category in entry.findall("atom:category", _NSMAP)
            if category.get("term", "").strip()
        )
        description = self._text(entry.find("atom:summary", _NSMAP))
        if not description:
            description = self._text(entry.find("atom:content", _NSMAP))
        description = sanitize_description(description)
        rights_statement = self._text(entry.find("atom:rights", _NSMAP)) or None
        rights_status, rights_jurisdiction = self._classify_rights(rights_statement)
        source_url = entry_url
        cover_url: str | None = None
        acquisitions: list[AcquisitionVariant] = []
        for link in entry.findall("atom:link", _NSMAP):
            relation = link.get("rel", "")
            media_type = link.get("type", "")
            href = link.get("href", "")
            if relation == "alternate" and media_type == "application/xhtml+xml":
                source_url = self._official_url(urljoin(_BASE_URL + "/", href))
            if relation == "enclosure" and media_type == _EPUB_MEDIA_TYPE:
                candidate_url = urljoin(_BASE_URL + "/", href)
                if self._is_official_url(candidate_url):
                    acquisitions.append(self._parse_acquisition(link))
        thumbnail = entry.find("media:thumbnail", _NSMAP)
        if thumbnail is not None and thumbnail.get("url"):
            cover_url = self._official_url(thumbnail.get("url", ""))
        published = self._text(entry.find("atom:published", _NSMAP)) or None
        updated = self._parse_datetime(self._text(entry.find("atom:updated", _NSMAP)))
        metadata: dict[str, object] = {"publisher": publisher or self.display_name}
        return BookRecord(
            provider_id=self.provider_id,
            external_id=external_id,
            title=title,
            contributors=contributors,
            subjects=subjects,
            description=description or None,
            edition_date=published,
            source_url=source_url,
            cover_url=cover_url,
            rights_statement=rights_statement,
            rights_jurisdiction=rights_jurisdiction,
            rights_status=rights_status,
            acquisitions=tuple(acquisitions),
            provider_updated_at=updated,
            provider_metadata=metadata,
        )

    def _parse_acquisition(self, link: ElementTree.Element) -> AcquisitionVariant:
        href = self._official_url(urljoin(_BASE_URL + "/", link.get("href", "")))
        variant_id = urlsplit(href).path.rsplit("/", 1)[-1]
        if not variant_id:
            raise ValueError("EPUB enclosure has no file name.")
        size_text = link.get("length", "")
        if size_text and not size_text.isdecimal():
            raise ValueError("EPUB enclosure has an invalid length.")
        return AcquisitionVariant(
            variant_id=variant_id,
            url=href,
            media_type=_EPUB_MEDIA_TYPE,
            format="epub",
            size_bytes=int(size_text) if size_text else None,
            is_free=True,
            drm_free=True,
        )

    @staticmethod
    def _text(element: ElementTree.Element | None) -> str:
        if element is None:
            return ""
        return " ".join("".join(element.itertext()).split())

    @staticmethod
    def _parse_datetime(value: str) -> datetime | None:
        if not value:
            return None
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return result if result.tzinfo is not None else None

    @staticmethod
    def _classify_rights(statement: str | None) -> tuple[RightsStatus, str | None]:
        if not statement:
            return RightsStatus.UNKNOWN, None
        normalized = statement.casefold()
        if "public domain" in normalized and (
            "united states" in normalized or "usa" in normalized
        ):
            return RightsStatus.PUBLIC_DOMAIN, "US"
        if "cc0" in normalized or "creative commons" in normalized:
            return RightsStatus.OPEN_LICENSE, None
        if "copyright" in normalized:
            jurisdiction = (
                "US"
                if "united states" in normalized or "usa" in normalized
                else None
            )
            return RightsStatus.RESTRICTED, jurisdiction
        return RightsStatus.UNKNOWN, None

    @staticmethod
    def _is_official_url(url: str) -> bool:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and parsed.hostname == "standardebooks.org"
            and port in {None, 443}
            and parsed.username is None
            and parsed.password is None
        )

    @classmethod
    def _official_url(cls, url: str) -> str:
        if not cls._is_official_url(url):
            raise ValueError("Feed URL is outside the Standard Ebooks origin.")
        return url

    def _request(
        self, validators: Mapping[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        self._respect_request_interval()
        request_headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/atom+xml",
            "Accept-Encoding": "identity",
            **validators,
        }
        try:
            with self._client.stream(
                "GET",
                _FEED_URL,
                headers=request_headers,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as response:
                try:
                    response_url = self._official_url(str(response.url))
                except ValueError as exc:
                    raise ProviderError(
                        self.provider_id,
                        "unsafe_response_url",
                        "Standard Ebooks returned a response from an unexpected host.",
                    ) from exc
                if response_url != _FEED_URL:
                    raise ProviderError(
                        self.provider_id,
                        "unsafe_response_url",
                        "Standard Ebooks returned a response from an unexpected URL.",
                    )
                response_headers = {
                    key.casefold(): value for key, value in response.headers.items()
                }
                if response.status_code == 304:
                    return response.status_code, response_headers, b""
                if response.status_code != 200:
                    raise ProviderError(
                        self.provider_id,
                        "catalogue_fetch_failed",
                        (
                            "Standard Ebooks request failed with "
                            f"HTTP {response.status_code}."
                        ),
                    )
                content_length = response_headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > self._max_feed_bytes:
                            raise ProviderError(
                                self.provider_id,
                                "response_too_large",
                                (
                                    "Standard Ebooks feed exceeded "
                                    "the configured size limit."
                                ),
                            )
                    except ValueError as exc:
                        raise ProviderError(
                            self.provider_id,
                            "invalid_content_length",
                            "Standard Ebooks returned an invalid response length.",
                        ) from exc
                payload = bytearray()
                for chunk in response.iter_bytes():
                    if len(payload) + len(chunk) > self._max_feed_bytes:
                        raise ProviderError(
                            self.provider_id,
                            "response_too_large",
                            "Standard Ebooks feed exceeded the configured size limit.",
                        )
                    payload.extend(chunk)
                return response.status_code, response_headers, bytes(payload)
        except ProviderError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(
                self.provider_id,
                "catalogue_fetch_failed",
                "Standard Ebooks feed request could not be completed.",
            ) from exc

    def _respect_request_interval(self) -> None:
        now = time.monotonic()
        if self._last_request_at is not None:
            remaining = self._minimum_request_interval_seconds - (
                now - self._last_request_at
            )
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_at = time.monotonic()
