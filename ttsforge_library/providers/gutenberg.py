"""Project Gutenberg catalogue and RDF metadata adapter."""

from __future__ import annotations

import csv
import gzip
import io
import re
import time
import zlib
from collections.abc import Mapping
from urllib.parse import urljoin, urlsplit

import httpx
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    Contributor,
    LanguageTag,
    RightsStatus,
    sanitize_description,
)
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.sync import ProgressCallback, SyncProgress, SyncSnapshot

_PROVIDER_ID = "gutenberg"
_BASE_URL = "https://www.gutenberg.org"
_CATALOGUE_URL = f"{_BASE_URL}/cache/epub/feeds/pg_catalog.csv.gz"
_RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_DCTERMS_NS = "http://purl.org/dc/terms/"
_PGTERMS_NS = "http://www.gutenberg.org/2009/pgterms/"
_NSMAP = {"rdf": _RDF_NS, "dcterms": _DCTERMS_NS, "pgterms": _PGTERMS_NS}
_ACQUISITION_MEDIA_TYPE = "application/epub+zip"
_REQUIRED_CATALOGUE_COLUMNS = {
    "Text#",
    "Type",
    "Issued",
    "Title",
    "Language",
    "Authors",
    "Subjects",
    "LoCC",
    "Bookshelves",
}
_AUTHOR_DATES = re.compile(r"(?P<birth>\d{3,4})(?:\s*[-–]\s*(?P<death>\d{3,4}))?\Z")


class GutenbergProvider:
    """Fetch Gutenberg's compressed catalogue and per-book RDF records.

    Bulk sync uses the official compressed CSV metadata feed. Rights statements
    and exact acquisition URLs are loaded from the official per-book RDF record
    only when a caller requests book details.
    """

    provider_id = _PROVIDER_ID
    display_name = "Project Gutenberg"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        user_agent: str = "TTSForge-Library (local catalogue client)",
        timeout_seconds: float = 30.0,
        max_catalogue_bytes: int = 8 * 1024 * 1024,
        max_catalogue_uncompressed_bytes: int = 64 * 1024 * 1024,
        max_detail_bytes: int = 2 * 1024 * 1024,
        max_records: int = 250_000,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("user_agent must not be empty.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        if (
            min(
                max_catalogue_bytes,
                max_catalogue_uncompressed_bytes,
                max_detail_bytes,
                max_records,
            )
            <= 0
        ):
            raise ValueError("Provider response limits must be positive.")
        self._user_agent = user_agent
        self._timeout_seconds = timeout_seconds
        self._max_catalogue_bytes = max_catalogue_bytes
        self._max_catalogue_uncompressed_bytes = max_catalogue_uncompressed_bytes
        self._max_detail_bytes = max_detail_bytes
        self._max_records = max_records
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        self._last_request_at: float | None = None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GutenbergProvider:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def fetch_catalogue(
        self,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> SyncSnapshot:
        """Download and validate the official compressed CSV snapshot."""
        validators: dict[str, str] = {}
        if etag:
            validators["If-None-Match"] = etag
        if last_modified:
            validators["If-Modified-Since"] = last_modified
        status, headers, body = self._request(
            _CATALOGUE_URL,
            headers=validators,
            max_bytes=self._max_catalogue_bytes,
            error_code="catalogue_fetch_failed",
            progress=progress,
        )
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
            if progress:
                progress(SyncProgress(self.provider_id, "parsing"))
            raw_csv = self._decompress_catalogue(body)
            records = self._parse_catalogue(raw_csv, progress=progress)
        except (
            OSError,
            EOFError,
            UnicodeError,
            csv.Error,
            ValueError,
            zlib.error,
        ) as exc:
            raise ProviderError(
                self.provider_id,
                "catalogue_invalid",
                "Project Gutenberg returned an invalid catalogue snapshot.",
            ) from exc
        return SyncSnapshot(
            provider_id=self.provider_id,
            display_name=self.display_name,
            records=records,
            is_complete=True,
            base_url=_BASE_URL,
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
        )

    def get_book(self, external_id: str) -> BookRecord:
        """Fetch one official RDF record, including rights and EPUB links."""
        if not re.fullmatch(r"[1-9][0-9]*", external_id):
            raise ValueError("Gutenberg ebook IDs must be positive decimal integers.")
        self._respect_detail_interval()
        url = f"{_BASE_URL}/ebooks/{external_id}.rdf"
        _, _, body = self._request(
            url,
            headers={"Accept": "application/rdf+xml"},
            max_bytes=self._max_detail_bytes,
            error_code="book_detail_fetch_failed",
        )
        try:
            return self._parse_rdf(external_id, body)
        except (DefusedXmlException, ElementTree.ParseError, ValueError) as exc:
            raise ProviderError(
                self.provider_id,
                "book_detail_invalid",
                "Project Gutenberg returned invalid book metadata.",
            ) from exc

    def _decompress_catalogue(self, body: bytes) -> bytes:
        with gzip.GzipFile(fileobj=io.BytesIO(body), mode="rb") as compressed:
            data = compressed.read(self._max_catalogue_uncompressed_bytes + 1)
        if len(data) > self._max_catalogue_uncompressed_bytes:
            raise ValueError("Catalogue exceeds the decompressed byte limit.")
        return data

    def _parse_catalogue(
        self, raw_csv: bytes, *, progress: ProgressCallback | None = None
    ) -> tuple[BookRecord, ...]:
        text = raw_csv.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        if reader.fieldnames is None or not _REQUIRED_CATALOGUE_COLUMNS.issubset(
            set(reader.fieldnames)
        ):
            raise ValueError("Catalogue columns do not match the supported schema.")
        records: list[BookRecord] = []
        row_count = 0
        for row in reader:
            row_count += 1
            if progress and row_count % 1000 == 0:
                progress(SyncProgress(self.provider_id, "parsing", completed=row_count))
            if None in row:
                raise ValueError("Catalogue row has unexpected extra columns.")
            if (row.get("Type") or "").strip().casefold() != "text":
                continue
            external_id = (row.get("Text#") or "").strip()
            title = (row.get("Title") or "").strip()
            if not re.fullmatch(r"[1-9][0-9]*", external_id) or not title:
                raise ValueError("Catalogue text record has an invalid ID or title.")
            if len(records) >= self._max_records:
                raise ValueError("Catalogue exceeds the record limit.")
            languages = tuple(
                LanguageTag.from_raw(value)
                for value in self._split_values(row.get("Language"))
            )
            contributors = tuple(
                contributor
                for value in self._split_values(row.get("Authors"))
                if (contributor := self._parse_csv_author(value)) is not None
            )
            metadata: dict[str, object] = {"catalogue_type": "Text"}
            locc = (row.get("LoCC") or "").strip()
            if locc:
                metadata["locc"] = locc
            shelves = self._split_values(row.get("Bookshelves"))
            if shelves:
                metadata["bookshelves"] = shelves
            records.append(
                BookRecord(
                    provider_id=self.provider_id,
                    external_id=external_id,
                    title=title,
                    contributors=contributors,
                    languages=languages,
                    subjects=self._split_values(row.get("Subjects")),
                    edition_date=(row.get("Issued") or "").strip() or None,
                    source_url=f"{_BASE_URL}/ebooks/{external_id}",
                    provider_metadata=metadata,
                )
            )
        if progress and row_count % 1000:
            progress(SyncProgress(self.provider_id, "parsing", completed=row_count))
        return tuple(records)

    @staticmethod
    def _split_values(value: str | None) -> tuple[str, ...]:
        if not value:
            return ()
        return tuple(item.strip() for item in value.split(";") if item.strip())

    @classmethod
    def _parse_csv_author(cls, value: str) -> Contributor | None:
        name = value.strip()
        if not name:
            return None
        possible_name, separator, possible_dates = name.rpartition(",")
        dates = _AUTHOR_DATES.fullmatch(possible_dates.strip()) if separator else None
        if dates is None:
            return Contributor(name=name)
        return Contributor(
            name=possible_name.strip(),
            birth_date=dates.group("birth"),
            death_date=dates.group("death"),
        )

    def _parse_rdf(self, external_id: str, body: bytes) -> BookRecord:
        root = ElementTree.fromstring(body)
        ebook = root.find("pgterms:ebook", _NSMAP)
        if ebook is None:
            raise ValueError("RDF document has no Gutenberg ebook record.")
        about = ebook.get(f"{{{_RDF_NS}}}about", "")
        book_url = urljoin(_BASE_URL + "/", about)
        if (
            not self._is_official_https_url(book_url)
            or urlsplit(book_url).path != f"/ebooks/{external_id}"
        ):
            raise ValueError("RDF record does not match the requested ebook ID.")

        title = self._text(ebook.find("dcterms:title", _NSMAP))
        if not title:
            raise ValueError("RDF record has no title.")
        rights_statement = self._text(ebook.find("dcterms:rights", _NSMAP)) or None
        rights_status, rights_jurisdiction = self._classify_rights(rights_statement)
        contributors = self._parse_rdf_contributors(ebook)
        languages = self._parse_rdf_languages(ebook)
        subjects = self._parse_rdf_subjects(ebook)
        descriptions = [
            self._text(element)
            for element in ebook.findall("dcterms:description", _NSMAP)
        ]
        summary = self._text(ebook.find("pgterms:marc520", _NSMAP))
        if summary:
            descriptions.append(summary)
        description = sanitize_description(
            " ".join(item for item in descriptions if item)
        )
        issued = self._text(ebook.find("dcterms:issued", _NSMAP)) or None
        downloads_text = self._text(ebook.find("pgterms:downloads", _NSMAP))
        popularity = float(downloads_text) if downloads_text.isdecimal() else None
        acquisitions, cover_url = self._parse_rdf_formats(ebook)
        metadata: dict[str, object] = {}
        shelves = tuple(
            value
            for value in (
                self._text(element.find("rdf:Description/rdf:value", _NSMAP))
                for element in ebook.findall("pgterms:bookshelf", _NSMAP)
            )
            if value
        )
        if shelves:
            metadata["bookshelves"] = shelves

        return BookRecord(
            provider_id=self.provider_id,
            external_id=external_id,
            title=title,
            contributors=contributors,
            languages=languages,
            subjects=subjects,
            description=description or None,
            edition_date=issued,
            source_url=f"{_BASE_URL}/ebooks/{external_id}",
            cover_url=cover_url,
            rights_statement=rights_statement,
            rights_jurisdiction=rights_jurisdiction,
            rights_status=rights_status,
            provider_popularity=popularity,
            acquisitions=acquisitions,
            provider_metadata=metadata,
        )

    @staticmethod
    def _text(element: ElementTree.Element | None) -> str:
        if element is None:
            return ""
        return " ".join("".join(element.itertext()).split())

    @classmethod
    def _parse_rdf_contributors(
        cls, ebook: ElementTree.Element
    ) -> tuple[Contributor, ...]:
        contributors: list[Contributor] = []
        for tag, role in (("creator", "author"), ("contributor", "contributor")):
            for relation in ebook.findall(f"dcterms:{tag}", _NSMAP):
                agent = relation.find("pgterms:agent", _NSMAP)
                if agent is None:
                    continue
                name = cls._text(agent.find("pgterms:name", _NSMAP))
                if not name:
                    continue
                birth_date = cls._text(agent.find("pgterms:birthdate", _NSMAP)) or None
                death_date = cls._text(agent.find("pgterms:deathdate", _NSMAP)) or None
                contributors.append(
                    Contributor(
                        name=name,
                        role=role,
                        birth_date=birth_date,
                        death_date=death_date,
                    )
                )
        return tuple(contributors)

    @classmethod
    def _parse_rdf_languages(
        cls, ebook: ElementTree.Element
    ) -> tuple[LanguageTag, ...]:
        languages: list[LanguageTag] = []
        for language in ebook.findall("dcterms:language", _NSMAP):
            value = cls._text(language.find("rdf:Description/rdf:value", _NSMAP))
            if value:
                languages.append(LanguageTag.from_raw(value))
        return tuple(languages)

    @classmethod
    def _parse_rdf_subjects(cls, ebook: ElementTree.Element) -> tuple[str, ...]:
        values: list[str] = []
        for subject in ebook.findall("dcterms:subject", _NSMAP):
            value = cls._text(subject.find("rdf:Description/rdf:value", _NSMAP))
            if value:
                values.append(value)
        return tuple(values)

    @classmethod
    def _parse_rdf_formats(
        cls, ebook: ElementTree.Element
    ) -> tuple[tuple[AcquisitionVariant, ...], str | None]:
        acquisitions: list[AcquisitionVariant] = []
        cover_url: str | None = None
        for has_format in ebook.findall("dcterms:hasFormat", _NSMAP):
            file_record = has_format.find("pgterms:file", _NSMAP)
            if file_record is None:
                continue
            about = file_record.get(f"{{{_RDF_NS}}}about", "")
            url = urljoin(_BASE_URL + "/", about)
            if not cls._is_official_https_url(url):
                continue
            media_types = tuple(
                value
                for item in file_record.findall("dcterms:format", _NSMAP)
                if (value := cls._text(item.find("rdf:Description/rdf:value", _NSMAP)))
            )
            if "image/jpeg" in media_types and "cover.medium.jpg" in url:
                cover_url = url
            if _ACQUISITION_MEDIA_TYPE not in media_types:
                continue
            extent_text = cls._text(file_record.find("dcterms:extent", _NSMAP))
            size_bytes = int(extent_text) if extent_text.isdecimal() else None
            path_name = urlsplit(url).path.rsplit("/", 1)[-1]
            if not path_name:
                continue
            acquisitions.append(
                AcquisitionVariant(
                    variant_id=path_name,
                    url=url,
                    media_type=_ACQUISITION_MEDIA_TYPE,
                    format="epub",
                    size_bytes=size_bytes,
                    is_free=True,
                    drm_free=True,
                )
            )
        return tuple(acquisitions), cover_url

    @staticmethod
    def _is_official_https_url(url: str) -> bool:
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and host is not None
            and (host == "gutenberg.org" or host.endswith(".gutenberg.org"))
            and port in {None, 443}
            and parsed.username is None
            and parsed.password is None
        )

    @staticmethod
    def _classify_rights(statement: str | None) -> tuple[RightsStatus, str | None]:
        if not statement:
            return RightsStatus.UNKNOWN, None
        normalized = statement.casefold()
        if "public domain" in normalized and (
            "usa" in normalized or "united states" in normalized
        ):
            return RightsStatus.PUBLIC_DOMAIN, "US"
        if "copyright" in normalized:
            jurisdiction = (
                "US" if "usa" in normalized or "united states" in normalized else None
            )
            return RightsStatus.RESTRICTED, jurisdiction
        return RightsStatus.UNKNOWN, None

    def _request(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        max_bytes: int,
        error_code: str,
        progress: ProgressCallback | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        request_headers = {
            "User-Agent": self._user_agent,
            "Accept-Encoding": "identity",
            **headers,
        }
        try:
            with self._client.stream(
                "GET",
                url,
                headers=request_headers,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as response:
                if not self._is_official_https_url(str(response.url)):
                    raise ProviderError(
                        self.provider_id,
                        "unsafe_response_url",
                        "Project Gutenberg returned a response "
                        "from an unexpected host.",
                    )
                response_headers = {
                    key.casefold(): value for key, value in response.headers.items()
                }
                if response.status_code == 304:
                    return response.status_code, response_headers, b""
                if response.status_code != 200:
                    raise ProviderError(
                        self.provider_id,
                        error_code,
                        (
                            "Project Gutenberg request failed with "
                            f"HTTP {response.status_code}."
                        ),
                    )
                content_length = response_headers.get("content-length")
                total_bytes: int | None = None
                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                        if declared_length > max_bytes:
                            raise ProviderError(
                                self.provider_id,
                                "response_too_large",
                                (
                                    "Project Gutenberg response exceeded "
                                    "the configured size limit."
                                ),
                            )
                        total_bytes = declared_length if declared_length > 0 else None
                    except ValueError as exc:
                        raise ProviderError(
                            self.provider_id,
                            "invalid_content_length",
                            "Project Gutenberg returned an invalid response length.",
                        ) from exc
                if progress:
                    progress(
                        SyncProgress(
                            self.provider_id,
                            "downloading",
                            completed=0,
                            total=total_bytes,
                        )
                    )
                payload = bytearray()
                for chunk in response.iter_bytes():
                    if len(payload) + len(chunk) > max_bytes:
                        raise ProviderError(
                            self.provider_id,
                            "response_too_large",
                            (
                                "Project Gutenberg response exceeded "
                                "the configured size limit."
                            ),
                        )
                    payload.extend(chunk)
                    if progress:
                        progress(
                            SyncProgress(
                                self.provider_id,
                                "downloading",
                                completed=len(payload),
                                total=total_bytes,
                            )
                        )
                return response.status_code, response_headers, bytes(payload)
        except ProviderError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(
                self.provider_id,
                error_code,
                "Project Gutenberg request could not be completed.",
            ) from exc

    def _respect_detail_interval(self) -> None:
        now = time.monotonic()
        if self._last_request_at is not None:
            remaining = 2.0 - (now - self._last_request_at)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_at = time.monotonic()
