"""Bounded public OPDS 1.2 Atom and OPDS 2.0 JSON adapters."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from urllib.parse import quote, urljoin, urlsplit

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
from ttsforge_library.sync import SyncSnapshot

_ATOM_NS = "http://www.w3.org/2005/Atom"
_DCTERMS_NS = "http://purl.org/dc/terms/"
_DC11_NS = "http://purl.org/dc/elements/1.1/"
_OPDS_NS = "http://opds-spec.org/2010/catalog"
_OPEN_SEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"
_ATOM_NAMESPACES = {
    "atom": _ATOM_NS,
    "dc": _DCTERMS_NS,
    "dc11": _DC11_NS,
    "dcterms": _DCTERMS_NS,
    "opds": _OPDS_NS,
    "opensearch": _OPEN_SEARCH_NS,
}
_OPEN_ACCESS_REL = "http://opds-spec.org/acquisition/open-access"
_EPUB_MEDIA_TYPE = "application/epub+zip"
_OPDS20_MEDIA_TYPE = "application/opds+json"
_PROVIDER_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")


class OPDSVersion(str, Enum):
    V1_2 = "1.2"
    V2_0 = "2.0"


@dataclass(frozen=True, slots=True)
class OPDSNavigationLink:
    title: str
    url: str
    media_type: str | None = None
    relation: str | None = None


@dataclass(frozen=True, slots=True)
class OPDSPage:
    title: str
    records: tuple[BookRecord, ...]
    navigation: tuple[OPDSNavigationLink, ...] = ()
    next_url: str | None = None
    previous_url: str | None = None
    search_url: str | None = None
    search_template: str | None = None
    pages_fetched: int = 1
    truncated: bool = False


class OPDSProvider:
    """Browse and search one configured, same-origin public OPDS catalog."""

    def __init__(
        self,
        feed_url: str,
        *,
        provider_id: str,
        display_name: str,
        version: OPDSVersion,
        allow_local_http: bool = False,
        client: httpx.Client | None = None,
        user_agent: str = "TTSForge-Library (local catalogue client)",
        timeout_seconds: float = 30.0,
        minimum_request_interval_seconds: float = 0.5,
        max_response_bytes: int = 4 * 1024 * 1024,
        max_pages: int = 20,
        max_entries: int = 1000,
    ) -> None:
        if not isinstance(version, OPDSVersion):
            raise ValueError("version must be OPDS 1.2 or OPDS 2.0.")
        if not _PROVIDER_ID_PATTERN.fullmatch(provider_id):
            raise ValueError("provider_id is invalid.")
        if not display_name.strip():
            raise ValueError("display_name must not be empty.")
        if not user_agent.strip():
            raise ValueError("user_agent must not be empty.")
        if timeout_seconds <= 0 or minimum_request_interval_seconds < 0:
            raise ValueError("Provider request timing values are invalid.")
        if min(max_response_bytes, max_pages, max_entries) <= 0:
            raise ValueError("Provider response limits must be positive.")
        self.feed_url = self._validate_root_url(
            feed_url, allow_local_http=allow_local_http
        )
        self.provider_id = provider_id
        self.display_name = display_name
        self.version = version
        self._user_agent = user_agent
        self._timeout_seconds = timeout_seconds
        self._minimum_request_interval_seconds = minimum_request_interval_seconds
        self._max_response_bytes = max_response_bytes
        self._max_pages = max_pages
        self._max_entries = max_entries
        parsed_root = urlsplit(self.feed_url)
        self._origin = (
            parsed_root.scheme,
            parsed_root.hostname,
            parsed_root.port or (443 if parsed_root.scheme == "https" else 80),
        )
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
        )
        self._last_request_at: float | None = None
        self._records: dict[str, BookRecord] = {}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> OPDSProvider:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def browse(self, url: str | None = None) -> OPDSPage:
        target = self.feed_url if url is None else self._resolve_url(url, self.feed_url)
        _, _, body = self._request(target)
        page = self._parse_page(body, target)
        self._records = {record.external_id: record for record in page.records}
        return page

    def search(self, query: str) -> OPDSPage:
        if not query.strip():
            raise ValueError("Search query must not be empty.")
        root_page = self.browse()
        if self.version is OPDSVersion.V1_2:
            if root_page.search_url is None:
                raise ProviderError(
                    self.provider_id,
                    "search_not_advertised",
                    "The OPDS 1.2 catalog does not advertise an "
                    "OpenSearch description.",
                )
            _, _, description = self._request(
                root_page.search_url,
                accept="application/opensearchdescription+xml",
            )
            template = self._parse_opensearch_template(description)
            search_url = self._expand_search_template(
                template, query, root_page.search_url
            )
        else:
            if root_page.search_template is None:
                raise ProviderError(
                    self.provider_id,
                    "search_not_advertised",
                    "The OPDS 2.0 catalog does not advertise a search template.",
                )
            search_url = self._expand_search_template(
                root_page.search_template, query, self.feed_url
            )
        first_page = self.browse(search_url)
        return self._follow_pages(search_url, first_page)

    def fetch_catalogue(
        self, *, etag: str | None = None, last_modified: str | None = None
    ) -> SyncSnapshot:
        validators: dict[str, str] = {}
        if etag:
            validators["If-None-Match"] = etag
        if last_modified:
            validators["If-Modified-Since"] = last_modified
        status, headers, body = self._request(self.feed_url, validators=validators)
        if status == 304:
            return SyncSnapshot(
                provider_id=self.provider_id,
                display_name=self.display_name,
                records=(),
                is_complete=False,
                base_url=self._origin_url,
                etag=headers.get("etag") or etag,
                last_modified=headers.get("last-modified") or last_modified,
                not_modified=True,
            )
        first_page = self._parse_page(body, self.feed_url)
        page = self._follow_pages(self.feed_url, first_page)
        return SyncSnapshot(
            provider_id=self.provider_id,
            display_name=self.display_name,
            records=page.records,
            is_complete=False,
            base_url=self._origin_url,
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
        )

    def get_book(self, external_id: str) -> BookRecord:
        cached = self._records.get(external_id)
        if cached is not None:
            return cached
        snapshot = self.fetch_catalogue()
        for record in snapshot.records:
            if record.external_id == external_id:
                return record
        raise ProviderError(
            self.provider_id,
            "book_not_in_current_feed",
            "The ebook is not present in the current OPDS feed pages.",
        )

    @property
    def _origin_url(self) -> str:
        scheme, raw_host, port = self._origin
        host = raw_host or ""
        host = f"[{host}]" if ":" in host else host
        default_port = 443 if scheme == "https" else 80
        port_suffix = "" if port == default_port else f":{port}"
        return f"{scheme}://{host}{port_suffix}"

    def _follow_pages(self, start_url: str, first_page: OPDSPage) -> OPDSPage:
        records: dict[str, BookRecord] = {}
        navigation: dict[str, OPDSNavigationLink] = {}
        visited: set[str] = set()
        page_url = start_url
        page: OPDSPage | None = first_page
        next_url: str | None = None
        pages_fetched = 0
        for _ in range(self._max_pages):
            if page_url in visited:
                raise ProviderError(
                    self.provider_id,
                    "pagination_loop",
                    "The OPDS catalog returned a pagination loop.",
                )
            visited.add(page_url)
            if page is None:
                page = self.browse(page_url)
            pages_fetched += 1
            for record in page.records:
                records.setdefault(record.external_id, record)
                if len(records) > self._max_entries:
                    raise ProviderError(
                        self.provider_id,
                        "entry_limit_exceeded",
                        "The OPDS catalog exceeded the configured entry limit.",
                    )
            for item in page.navigation:
                navigation.setdefault(item.url, item)
                if len(navigation) > self._max_entries:
                    raise ProviderError(
                        self.provider_id,
                        "entry_limit_exceeded",
                        "The OPDS catalog exceeded the configured navigation limit.",
                    )
            next_url = page.next_url
            if next_url is None:
                break
            if next_url in visited:
                raise ProviderError(
                    self.provider_id,
                    "pagination_loop",
                    "The OPDS catalog returned a pagination loop.",
                )
            page_url = next_url
            page = None
        self._records = dict(records)
        truncated = next_url is not None
        return OPDSPage(
            title=first_page.title,
            records=tuple(records.values()),
            navigation=tuple(navigation.values()),
            next_url=next_url if truncated else None,
            previous_url=first_page.previous_url,
            search_url=first_page.search_url,
            search_template=first_page.search_template,
            pages_fetched=pages_fetched,
            truncated=truncated,
        )

    def _parse_page(self, body: bytes, page_url: str) -> OPDSPage:
        try:
            if self.version is OPDSVersion.V1_2:
                return self._parse_atom_page(body, page_url)
            return self._parse_json_page(body, page_url)
        except (
            DefusedXmlException,
            ElementTree.ParseError,
            json.JSONDecodeError,
            ValueError,
            RecursionError,
        ) as exc:
            raise ProviderError(
                self.provider_id,
                "catalogue_invalid",
                "The OPDS server returned an invalid catalog page.",
            ) from exc

    def _parse_atom_page(self, body: bytes, page_url: str) -> OPDSPage:
        root = ElementTree.fromstring(body)
        if root.tag != f"{{{_ATOM_NS}}}feed":
            raise ValueError("OPDS 1.2 response root is not Atom feed.")
        title = self._text(root.find("atom:title", _ATOM_NAMESPACES))
        if not title:
            raise ValueError("OPDS 1.2 feed has no title.")
        feed_links = root.findall("atom:link", _ATOM_NAMESPACES)
        next_url: str | None = None
        previous_url: str | None = None
        search_url: str | None = None
        for link in feed_links:
            relation = link.get("rel", "")
            href = link.get("href", "")
            if relation == "next" and href:
                next_url = self._resolve_url(href, page_url)
            elif relation in {"prev", "previous"} and href:
                previous_url = self._resolve_url(href, page_url)
            elif (
                relation == "search"
                and link.get("type", "").split(";", 1)[0]
                == "application/opensearchdescription+xml"
                and href
            ):
                search_url = self._resolve_url(href, page_url)

        entries = root.findall("atom:entry", _ATOM_NAMESPACES)
        if len(entries) > self._max_entries:
            raise ValueError("OPDS 1.2 page exceeds the entry limit.")
        records: list[BookRecord] = []
        navigation: list[OPDSNavigationLink] = []
        for entry in entries:
            record, nav = self._parse_atom_entry(entry, page_url)
            if record is not None:
                records.append(record)
            if nav is not None:
                navigation.append(nav)
        return OPDSPage(
            title=title,
            records=tuple(records),
            navigation=tuple(navigation),
            next_url=next_url,
            previous_url=previous_url,
            search_url=search_url,
        )

    def _parse_atom_entry(
        self, entry: ElementTree.Element, page_url: str
    ) -> tuple[BookRecord | None, OPDSNavigationLink | None]:
        title = self._text(entry.find("atom:title", _ATOM_NAMESPACES))
        external_id = self._text(entry.find("atom:id", _ATOM_NAMESPACES))
        if not title or not external_id:
            raise ValueError("OPDS 1.2 entry has no title or ID.")
        links = entry.findall("atom:link", _ATOM_NAMESPACES)
        nav: OPDSNavigationLink | None = None
        for link in links:
            relation = link.get("rel", "")
            media_type = link.get("type")
            href = link.get("href", "")
            if relation == "subsection" and href:
                nav_url = self._try_resolve_url(href, page_url)
                if nav_url is not None:
                    nav = OPDSNavigationLink(
                        title=title,
                        url=nav_url,
                        media_type=media_type,
                        relation=relation,
                    )
                    break

        contributors = tuple(
            Contributor(name=name)
            for author in entry.findall("atom:author", _ATOM_NAMESPACES)
            if (name := self._text(author.find("atom:name", _ATOM_NAMESPACES)))
        )
        languages: list[LanguageTag] = []
        for tag in ("dc:language", "dc11:language"):
            for element in entry.findall(tag, _ATOM_NAMESPACES):
                value = self._text(element)
                if value:
                    languages.append(LanguageTag.from_raw(value))
        category_subjects = tuple(
            term
            for category in entry.findall("atom:category", _ATOM_NAMESPACES)
            if (term := category.get("term", "").strip())
        )
        dc_subjects = tuple(
            value
            for tag in ("dc:subject", "dc11:subject")
            for element in entry.findall(tag, _ATOM_NAMESPACES)
            if (value := self._text(element))
        )
        subjects = category_subjects + dc_subjects
        description = self._text(entry.find("atom:summary", _ATOM_NAMESPACES))
        if not description:
            description = self._text(entry.find("atom:content", _ATOM_NAMESPACES))
        rights_statement = (
            self._text(entry.find("atom:rights", _ATOM_NAMESPACES)) or None
        )
        rights_status, jurisdiction = self._classify_rights(rights_statement)
        acquisitions: list[AcquisitionVariant] = []
        cover_url: str | None = None
        source_url: str | None = None
        for link in links:
            relation = link.get("rel", "")
            media_type = self._media_type(link.get("type", ""))
            href = link.get("href", "")
            if (
                relation == "alternate"
                and href
                and media_type
                in {
                    "text/html",
                    "application/xhtml+xml",
                    "application/atom+xml",
                }
            ):
                alternate = self._try_resolve_url(href, page_url)
                if alternate:
                    source_url = alternate
            if (
                relation
                in {
                    "http://opds-spec.org/image",
                    "http://opds-spec.org/image/thumbnail",
                }
                and href
                and cover_url is None
            ):
                cover_url = self._try_resolve_url(href, page_url)
            if (
                relation == _OPEN_ACCESS_REL
                and media_type == _EPUB_MEDIA_TYPE
                and href
                and link.find("opds:price", _ATOM_NAMESPACES) is None
            ):
                candidate = self._try_resolve_url(href, page_url)
                if candidate is not None:
                    acquisitions.append(
                        self._make_acquisition(candidate, link.get("length"))
                    )
        issued_element = entry.find("dc:issued", _ATOM_NAMESPACES)
        if issued_element is None:
            issued_element = entry.find("dc11:issued", _ATOM_NAMESPACES)
        issued = self._text(issued_element) or None
        updated = self._parse_datetime(
            self._text(entry.find("atom:updated", _ATOM_NAMESPACES))
        )
        if not acquisitions and nav is not None:
            return None, nav
        return (
            BookRecord(
                provider_id=self.provider_id,
                external_id=external_id,
                title=title,
                contributors=contributors,
                languages=tuple(languages),
                subjects=subjects,
                description=sanitize_description(description) or None,
                publication_date=issued,
                source_url=source_url,
                cover_url=cover_url,
                rights_statement=rights_statement,
                rights_jurisdiction=jurisdiction,
                rights_status=rights_status,
                acquisitions=tuple(acquisitions),
                provider_updated_at=updated,
                provider_metadata={"opds_version": self.version.value},
            ),
            nav,
        )

    def _parse_json_page(self, body: bytes, page_url: str) -> OPDSPage:
        document = json.loads(body)
        if not isinstance(document, dict):
            raise ValueError("OPDS 2.0 response is not a JSON object.")
        metadata = self._mapping(document.get("metadata"))
        title = self._string(metadata.get("title"))
        if not title:
            raise ValueError("OPDS 2.0 feed has no title.")
        records: list[BookRecord] = []
        navigation: list[OPDSNavigationLink] = []
        self._collect_json_collections(document, page_url, records, navigation, 0)
        if len(records) + len(navigation) > self._max_entries:
            raise ValueError("OPDS 2.0 page exceeds the entry limit.")
        next_url: str | None = None
        previous_url: str | None = None
        search_template: str | None = None
        for link in self._json_links(document.get("links")):
            relations = self._relations(link.get("rel"))
            href = self._string(link.get("href"))
            if not href:
                continue
            if "next" in relations:
                next_url = self._resolve_url(href, page_url)
            elif "previous" in relations or "prev" in relations:
                previous_url = self._resolve_url(href, page_url)
            if (
                "search" in relations
                and self._media_type(self._string(link.get("type")))
                == _OPDS20_MEDIA_TYPE
            ):
                if link.get("templated") is True or "{" in href:
                    search_template = href
        return OPDSPage(
            title=title,
            records=tuple(records),
            navigation=tuple(navigation),
            next_url=next_url,
            previous_url=previous_url,
            search_template=search_template,
        )

    def _collect_json_collections(
        self,
        collection: Mapping[str, object],
        page_url: str,
        records: list[BookRecord],
        navigation: list[OPDSNavigationLink],
        depth: int,
    ) -> None:
        if depth > 8:
            raise ValueError("OPDS 2.0 groups are nested too deeply.")
        raw_navigation = collection.get("navigation")
        if isinstance(raw_navigation, list):
            for item in raw_navigation:
                if not isinstance(item, dict):
                    continue
                title = self._string(item.get("title"))
                href = self._string(item.get("href"))
                if title and href:
                    target = self._try_resolve_url(href, page_url)
                    if target is not None:
                        navigation.append(
                            OPDSNavigationLink(
                                title=title,
                                url=target,
                                media_type=self._optional_string(item.get("type")),
                                relation=self._relation_text(item.get("rel")),
                            )
                        )
        raw_publications = collection.get("publications")
        if isinstance(raw_publications, list):
            for publication in raw_publications:
                if not isinstance(publication, dict):
                    continue
                records.append(self._parse_json_publication(publication, page_url))
        raw_groups = collection.get("groups")
        if isinstance(raw_groups, list):
            for group in raw_groups:
                if isinstance(group, dict):
                    self._collect_json_collections(
                        group, page_url, records, navigation, depth + 1
                    )

    def _parse_json_publication(
        self, publication: Mapping[str, object], page_url: str
    ) -> BookRecord:
        metadata = self._mapping(publication.get("metadata"))
        title = self._string(metadata.get("title"))
        if not title:
            raise ValueError("OPDS 2.0 publication has no title.")
        links = self._json_links(publication.get("links"))
        self_url: str | None = None
        acquisitions: list[AcquisitionVariant] = []
        for link in links:
            href = self._string(link.get("href"))
            if not href or link.get("templated") is True:
                continue
            relations = self._relations(link.get("rel"))
            media_type = self._media_type(self._string(link.get("type")))
            if "self" in relations:
                self_url = self._try_resolve_url(href, page_url)
            properties = self._mapping(link.get("properties"))
            if (
                _OPEN_ACCESS_REL in relations
                and media_type == _EPUB_MEDIA_TYPE
                and not properties.get("price")
                and not properties.get("indirectAcquisition")
            ):
                candidate = self._try_resolve_url(href, page_url)
                if candidate is not None:
                    acquisitions.append(self._make_acquisition(candidate, None))

        external_id = self._string(metadata.get("identifier")) or self_url
        if not external_id:
            raise ValueError("OPDS 2.0 publication has no stable identifier.")
        contributors = (
            self._json_contributors(metadata.get("author"), "author")
            + self._json_contributors(metadata.get("translator"), "translator")
            + self._json_contributors(metadata.get("editor"), "editor")
            + self._json_contributors(metadata.get("contributor"), "contributor")
        )
        languages = self._json_languages(metadata.get("language"))
        subjects = self._json_subjects(metadata.get("subject"))
        description = self._string(metadata.get("description"))
        rights_statement = self._string(metadata.get("rights")) or None
        rights_status, jurisdiction = self._classify_rights(rights_statement)
        images = publication.get("images")
        cover_url = None
        if isinstance(images, list):
            for image in images:
                if not isinstance(image, dict):
                    continue
                href = self._string(image.get("href"))
                if href:
                    cover_url = self._try_resolve_url(href, page_url)
                    if cover_url:
                        break
        modified = self._parse_datetime(self._string(metadata.get("modified")))
        return BookRecord(
            provider_id=self.provider_id,
            external_id=external_id,
            title=title,
            contributors=contributors,
            languages=languages,
            subjects=subjects,
            description=sanitize_description(description) or None,
            publication_date=self._optional_string(metadata.get("published")),
            source_url=self_url,
            cover_url=cover_url,
            rights_statement=rights_statement,
            rights_jurisdiction=jurisdiction,
            rights_status=rights_status,
            acquisitions=tuple(acquisitions),
            provider_updated_at=modified,
            provider_metadata={"opds_version": self.version.value},
        )

    def _parse_opensearch_template(self, body: bytes) -> str:
        try:
            root = ElementTree.fromstring(body)
        except (DefusedXmlException, ElementTree.ParseError) as exc:
            raise ProviderError(
                self.provider_id,
                "search_description_invalid",
                "The OPDS catalog returned an invalid OpenSearch description.",
            ) from exc
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] != "Url":
                continue
            template_value: object = element.get("template", "")
            media_type_value: object = element.get("type", "")
            if (
                isinstance(template_value, str)
                and isinstance(media_type_value, str)
                and template_value
                and media_type_value.startswith("application/atom+xml")
            ):
                return template_value
        raise ProviderError(
            self.provider_id,
            "search_not_supported",
            "The OPDS 1.2 search description has no Atom URL template.",
        )

    def _expand_search_template(self, template: str, query: str, base_url: str) -> str:
        encoded_query = quote(query.strip(), safe="")
        expanded = template.replace("{searchTerms}", encoded_query)
        expanded = expanded.replace("{query}", encoded_query)
        expression = re.compile(r"\{([?&])([^{}]+)\}")

        def expand(match: re.Match[str]) -> str:
            marker, variables = match.groups()
            names = variables.split(",")
            if "query" not in names:
                return ""
            return f"{marker}query={encoded_query}"

        expanded = expression.sub(expand, expanded)
        if "{" in expanded or "}" in expanded:
            raise ProviderError(
                self.provider_id,
                "search_template_unsupported",
                "The OPDS search template contains unsupported URI variables.",
            )
        try:
            return self._resolve_url(expanded, base_url)
        except ValueError as exc:
            raise ProviderError(
                self.provider_id,
                "search_url_unsafe",
                "The OPDS search template resolves outside the configured origin.",
            ) from exc

    def _make_acquisition(self, url: str, size_text: str | None) -> AcquisitionVariant:
        if size_text and not size_text.isdecimal():
            raise ValueError("OPDS EPUB link has an invalid length.")
        file_name = urlsplit(url).path.rsplit("/", 1)[-1] or "epub"
        digest = hashlib.sha256(url.encode()).hexdigest()[:12]
        return AcquisitionVariant(
            variant_id=f"{file_name}-{digest}",
            url=url,
            media_type=_EPUB_MEDIA_TYPE,
            format="epub",
            size_bytes=int(size_text) if size_text else None,
            is_free=True,
            drm_free=True,
        )

    def _request(
        self,
        url: str,
        *,
        accept: str | None = None,
        validators: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        target = self._resolve_url(url, self.feed_url)
        self._respect_request_interval()
        request_headers = {
            "User-Agent": self._user_agent,
            "Accept": accept or self._accept_header,
            "Accept-Encoding": "identity",
            **(validators or {}),
        }
        try:
            with self._client.stream(
                "GET",
                target,
                headers=request_headers,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as response:
                self._resolve_url(str(response.url), self.feed_url)
                response_headers = {
                    key.casefold(): value for key, value in response.headers.items()
                }
                if response.status_code == 304:
                    return response.status_code, response_headers, b""
                if response.status_code != 200:
                    raise ProviderError(
                        self.provider_id,
                        "catalogue_fetch_failed",
                        f"OPDS request failed with HTTP {response.status_code}.",
                    )
                content_length = response_headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > self._max_response_bytes:
                            raise ProviderError(
                                self.provider_id,
                                "response_too_large",
                                "OPDS response exceeded the configured size limit.",
                            )
                    except ValueError as exc:
                        raise ProviderError(
                            self.provider_id,
                            "invalid_content_length",
                            "OPDS server returned an invalid response length.",
                        ) from exc
                payload = bytearray()
                for chunk in response.iter_bytes():
                    if len(payload) + len(chunk) > self._max_response_bytes:
                        raise ProviderError(
                            self.provider_id,
                            "response_too_large",
                            "OPDS response exceeded the configured size limit.",
                        )
                    payload.extend(chunk)
                return response.status_code, response_headers, bytes(payload)
        except ProviderError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(
                self.provider_id,
                "catalogue_fetch_failed",
                "OPDS request could not be completed safely.",
            ) from exc

    @property
    def _accept_header(self) -> str:
        if self.version is OPDSVersion.V1_2:
            return "application/atom+xml;profile=opds-catalog"
        return _OPDS20_MEDIA_TYPE

    def _validate_root_url(self, url: str, *, allow_local_http: bool) -> str:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("OPDS feed URL is invalid.") from exc
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("OPDS feed URL is invalid.")
        if parsed.scheme == "https" and port in {None, 443}:
            return url
        is_local_http = parsed.scheme == "http" and allow_local_http
        if is_local_http:
            hostname = parsed.hostname.casefold()
            try:
                is_local_http = (
                    hostname == "localhost"
                    or ipaddress.ip_address(hostname).is_loopback
                )
            except ValueError:
                is_local_http = hostname == "localhost"
        if is_local_http:
            return url
        raise ValueError(
            "OPDS feed URL must use HTTPS, or explicitly enable HTTP for localhost."
        )

    def _resolve_url(self, url: str, base_url: str) -> str:
        resolved = urljoin(base_url, url)
        try:
            parsed = urlsplit(resolved)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("OPDS link URL is invalid.") from exc
        origin = (
            parsed.scheme,
            parsed.hostname,
            port or (443 if parsed.scheme == "https" else 80),
        )
        if (
            origin != self._origin
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("OPDS link is outside the configured origin.")
        return resolved

    def _try_resolve_url(self, url: str, base_url: str) -> str | None:
        try:
            return self._resolve_url(url, base_url)
        except ValueError:
            return None

    @staticmethod
    def _media_type(value: str) -> str:
        return value.split(";", 1)[0].strip().casefold()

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
                "US" if "united states" in normalized or "usa" in normalized else None
            )
            return RightsStatus.RESTRICTED, jurisdiction
        return RightsStatus.UNKNOWN, None

    @staticmethod
    def _mapping(value: object) -> Mapping[str, object]:
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _string(value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    @classmethod
    def _optional_string(cls, value: object) -> str | None:
        result = cls._string(value)
        return result or None

    @classmethod
    def _relations(cls, value: object) -> set[str]:
        if isinstance(value, str):
            return {value}
        if isinstance(value, list):
            return {item for item in value if isinstance(item, str)}
        return set()

    @classmethod
    def _relation_text(cls, value: object) -> str | None:
        return next(iter(cls._relations(value)), None)

    @classmethod
    def _json_links(cls, value: object) -> list[Mapping[str, object]]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict)]

    @classmethod
    def _json_contributors(cls, value: object, role: str) -> tuple[Contributor, ...]:
        values = value if isinstance(value, list) else [value]
        contributors: list[Contributor] = []
        for item in values:
            contributor_role = role
            name = cls._string(item)
            if isinstance(item, dict):
                name = cls._string(item.get("name"))
                contributor_role = cls._string(item.get("role")) or role
            if name:
                contributors.append(Contributor(name=name, role=contributor_role))
        return tuple(contributors)

    @classmethod
    def _json_languages(cls, value: object) -> tuple[LanguageTag, ...]:
        values = value if isinstance(value, list) else [value]
        return tuple(
            LanguageTag.from_raw(item)
            for item in values
            if isinstance(item, str) and item.strip()
        )

    @classmethod
    def _json_subjects(cls, value: object) -> tuple[str, ...]:
        values = value if isinstance(value, list) else [value]
        result: list[str] = []
        for item in values:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
            elif isinstance(item, dict):
                name = cls._string(item.get("name")) or cls._string(item.get("term"))
                if name:
                    result.append(name)
        return tuple(result)

    def _respect_request_interval(self) -> None:
        now = time.monotonic()
        if self._last_request_at is not None:
            remaining = self._minimum_request_interval_seconds - (
                now - self._last_request_at
            )
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_at = time.monotonic()
