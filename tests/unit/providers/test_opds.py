from __future__ import annotations

import httpx
import pytest

from ttsforge_library.models import RightsStatus
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.providers.opds import OPDSProvider, OPDSVersion

ATOM_FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:dc="http://purl.org/dc/terms/"
      xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>https://catalog.example/root.xml</id>
  <title>Example catalog</title>
  <entry>
    <id>urn:example:book:42</id>
    <title>Example book</title>
    <author><name>Example Author</name></author>
    <dc:language>en</dc:language>
    <dc:issued>1920</dc:issued>
    <rights>Public domain in the United States.</rights>
    <summary type="html">
      &lt;p&gt;A &lt;em&gt;plain&lt;/em&gt; description.&lt;/p&gt;
    </summary>
    <link rel="alternate" type="text/html" href="/books/42.html"/>
    <link rel="http://opds-spec.org/image" type="image/jpeg" href="/covers/42.jpg"/>
    <link rel="http://opds-spec.org/acquisition/open-access"
          type="application/epub+zip" href="../downloads/42.epub" length="420"/>
    <link rel="http://opds-spec.org/acquisition/open-access"
          type="application/pdf" href="/downloads/42.pdf"/>
    <link rel="http://opds-spec.org/acquisition"
          type="application/epub+zip" href="/downloads/paid.epub"/>
    <link rel="http://opds-spec.org/acquisition/open-access"
          type="application/epub+zip" href="https://files.example/42.epub"/>
  </entry>
  <entry>
    <id>urn:example:category:history</id>
    <title>History</title>
    <link rel="subsection"
          type="application/atom+xml;profile=opds-catalog;kind=navigation"
          href="nav/history.xml"/>
  </entry>
</feed>"""


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _provider(
    client: httpx.Client,
    version: OPDSVersion,
    *,
    feed_url: str = "https://catalog.example/root.xml",
    allow_local_http: bool = False,
    max_response_bytes: int = 1024 * 1024,
    max_pages: int = 20,
) -> OPDSProvider:
    return OPDSProvider(
        feed_url,
        provider_id="opds-test",
        display_name="Example OPDS",
        version=version,
        client=client,
        allow_local_http=allow_local_http,
        minimum_request_interval_seconds=0,
        max_response_bytes=max_response_bytes,
        max_pages=max_pages,
    )


def test_opds12_parses_safe_navigation_and_open_access_epub() -> None:
    client = _client(lambda request: httpx.Response(200, content=ATOM_FEED))
    with _provider(client, OPDSVersion.V1_2) as provider:
        page = provider.browse()
    client.close()

    assert page.title == "Example catalog"
    assert len(page.records) == 1
    record = page.records[0]
    assert record.external_id == "urn:example:book:42"
    assert record.contributors[0].name == "Example Author"
    assert record.normalized_languages == ("en",)
    assert record.publication_date == "1920"
    assert record.description == "A plain description."
    assert record.rights_status is RightsStatus.PUBLIC_DOMAIN
    assert record.source_url == "https://catalog.example/books/42.html"
    assert record.cover_url == "https://catalog.example/covers/42.jpg"
    assert len(record.acquisitions) == 1
    acquisition = record.acquisitions[0]
    assert acquisition.url == "https://catalog.example/downloads/42.epub"
    assert acquisition.size_bytes == 420
    assert acquisition.is_free is True
    assert acquisition.drm_free is True
    assert page.navigation[0].title == "History"
    assert page.navigation[0].url == "https://catalog.example/nav/history.xml"


def test_opds12_search_expands_opensearch_template_and_follows_pages() -> None:
    requests: list[httpx.Request] = []
    first_search = ATOM_FEED.replace(b"/books/42.html", b"/books/43.html").replace(
        b"urn:example:book:42", b"urn:example:book:43"
    )
    second_page = ATOM_FEED.replace(b"/books/42.html", b"/books/44.html").replace(
        b"urn:example:book:42", b"urn:example:book:44"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/root.xml":
            return httpx.Response(
                200,
                content=(
                    b'<feed xmlns="http://www.w3.org/2005/Atom">'
                    b"<title>Search catalog</title>"
                    b'<link rel="search" type="application/opensearchdescription+xml" '
                    b'href="/search.xml"/></feed>'
                ),
            )
        if request.url.path == "/search.xml":
            return httpx.Response(
                200,
                content=(
                    b'<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
                    b'<Url type="application/atom+xml;profile=opds-catalog;'
                    b'kind=acquisition" '
                    b'template="/search?q={searchTerms}"/></OpenSearchDescription>'
                ),
            )
        if request.url.path == "/search":
            return httpx.Response(
                200,
                content=first_search.replace(
                    b"<title>Example catalog</title>",
                    b"<title>Search results</title>"
                    b'<link rel="next" href="/page2.xml"/>',
                ),
            )
        if request.url.path == "/page2.xml":
            return httpx.Response(200, content=second_page)
        raise AssertionError(f"Unexpected request: {request.url}")

    client = _client(handler)
    with _provider(client, OPDSVersion.V1_2) as provider:
        result = provider.search("red book")
    client.close()

    assert requests[2].url.params["q"] == "red book"
    assert [record.external_id for record in result.records] == [
        "urn:example:book:43",
        "urn:example:book:44",
    ]
    assert result.pages_fetched == 2
    assert result.truncated is False


def test_opds20_search_and_publication_links_are_bounded_and_same_origin() -> None:
    requests: list[httpx.Request] = []
    root = {
        "metadata": {"title": "JSON catalog"},
        "navigation": [{"title": "Fiction", "href": "categories/fiction.json"}],
        "links": [
            {
                "rel": "search",
                "href": "/search{?query,title}",
                "type": "application/opds+json",
                "templated": True,
            }
        ],
    }
    publication = {
        "metadata": {
            "identifier": "urn:example:json:1",
            "title": "JSON book",
            "author": [{"name": "JSON Author"}],
            "language": ["en"],
            "subject": [{"name": "History"}],
            "rights": "Creative Commons license",
        },
        "links": [
            {
                "rel": "self",
                "href": "/books/1.json",
                "type": "application/opds-publication+json",
            },
            {
                "rel": "http://opds-spec.org/acquisition/open-access",
                "href": "../books/1.epub",
                "type": "application/epub+zip",
            },
            {
                "rel": "download",
                "href": "../books/generic.epub",
                "type": "application/epub+zip",
            },
            {
                "rel": "download",
                "href": "/books/paid.epub",
                "type": "application/epub+zip",
                "properties": {"price": {"currency": "USD", "value": 2}},
            },
            {
                "rel": "download",
                "href": "https://files.example/1.epub",
                "type": "application/epub+zip",
            },
        ],
    }
    result_page = {
        "metadata": {"title": "Search results"},
        "publications": [publication],
        "links": [{"rel": "next", "href": "/page2.json"}],
    }
    second_page = {
        "metadata": {"title": "Search results, page two"},
        "publications": [
            {
                "metadata": {
                    "identifier": "urn:example:json:2",
                    "title": "Second book",
                },
                "links": [],
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/root.json":
            return httpx.Response(200, json=root)
        if request.url.path == "/search":
            return httpx.Response(200, json=result_page)
        if request.url.path == "/page2.json":
            return httpx.Response(200, json=second_page)
        raise AssertionError(f"Unexpected request: {request.url}")

    client = _client(handler)
    with _provider(
        client,
        OPDSVersion.V2_0,
        feed_url="https://catalog.example/root.json",
    ) as provider:
        root_page = provider.browse()
        result = provider.search("fantasy and history")
        cached_record = provider.get_book("urn:example:json:1")
    client.close()

    assert (
        root_page.navigation[0].url == "https://catalog.example/categories/fiction.json"
    )
    assert requests[2].url.params["query"] == "fantasy and history"
    assert [record.external_id for record in result.records] == [
        "urn:example:json:1",
        "urn:example:json:2",
    ]
    record = result.records[0]
    assert record.contributors[0].name == "JSON Author"
    assert record.normalized_languages == ("en",)
    assert record.subjects == ("History",)
    assert record.rights_status is RightsStatus.OPEN_LICENSE
    assert len(record.acquisitions) == 1
    assert record.acquisitions[0].url == "https://catalog.example/books/1.epub"
    assert result.pages_fetched == 2
    assert cached_record == result.records[0]
    assert len(requests) == 4


def test_opds_search_page_limit_is_reported_as_truncated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/root.xml":
            return httpx.Response(
                200,
                content=(
                    b'<feed xmlns="http://www.w3.org/2005/Atom">'
                    b"<title>Search catalog</title>"
                    b'<link rel="search" type="application/opensearchdescription+xml" '
                    b'href="/search.xml"/></feed>'
                ),
            )
        if request.url.path == "/search.xml":
            return httpx.Response(
                200,
                content=(
                    b'<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
                    b'<Url type="application/atom+xml" '
                    b'template="/search?q={searchTerms}"/>'
                    b"</OpenSearchDescription>"
                ),
            )
        if request.url.path == "/search":
            return httpx.Response(
                200,
                content=ATOM_FEED.replace(
                    b"<title>Example catalog</title>",
                    b"<title>Search results</title>"
                    b'<link rel="next" href="/page2.xml"/>',
                ),
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    client = _client(handler)
    with _provider(client, OPDSVersion.V1_2, max_pages=1) as provider:
        result = provider.search("query")
    client.close()

    assert result.pages_fetched == 1
    assert result.truncated is True
    assert result.next_url == "https://catalog.example/page2.xml"


def test_opds_pagination_loop_is_rejected() -> None:
    looping_feed = ATOM_FEED.replace(
        b"<title>Example catalog</title>",
        b'<title>Example catalog</title><link rel="next" href="/root.xml"/>',
    )
    client = _client(lambda request: httpx.Response(200, content=looping_feed))
    with _provider(client, OPDSVersion.V1_2) as provider:
        with pytest.raises(ProviderError, match="pagination loop") as error:
            provider.fetch_catalogue()
    client.close()
    assert error.value.error_code == "pagination_loop"


@pytest.mark.parametrize("version", [OPDSVersion.V1_2, OPDSVersion.V2_0])
def test_opds_response_size_is_limited(version: OPDSVersion) -> None:
    client = _client(lambda request: httpx.Response(200, content=b"x" * 100))
    with (
        _provider(
            client,
            version,
            max_response_bytes=32,
        ) as provider,
        pytest.raises(ProviderError, match="size limit") as error,
    ):
        provider.browse()
    client.close()
    assert error.value.error_code == "response_too_large"


def test_opds_redirects_are_not_followed() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://other.example/catalog.json"},
        )

    client = _client(handler)
    with _provider(client, OPDSVersion.V2_0) as provider:
        with pytest.raises(ProviderError, match="HTTP 302") as error:
            provider.browse()
    client.close()

    assert error.value.error_code == "catalogue_fetch_failed"
    assert len(requests) == 1


def test_local_http_requires_explicit_loopback_opt_in() -> None:
    client = _client(lambda request: httpx.Response(200, content=b""))
    with pytest.raises(ValueError, match="HTTPS"):
        _provider(
            client,
            OPDSVersion.V2_0,
            feed_url="http://127.0.0.1:8080/opds.json",
        )
    with pytest.raises(ValueError, match="HTTPS"):
        _provider(
            client,
            OPDSVersion.V2_0,
            feed_url="http://catalog.example/opds.json",
            allow_local_http=True,
        )
    provider = _provider(
        client,
        OPDSVersion.V2_0,
        feed_url="http://127.0.0.1:8080/opds.json",
        allow_local_http=True,
    )
    assert provider.feed_url == "http://127.0.0.1:8080/opds.json"
    provider.close()
    client.close()


def test_opds12_rejects_entity_expansion() -> None:
    unsafe_xml = b"""<!DOCTYPE feed [<!ENTITY x "expanded">]>
    <feed xmlns="http://www.w3.org/2005/Atom"><title>&x;</title></feed>"""
    client = _client(lambda request: httpx.Response(200, content=unsafe_xml))
    with _provider(client, OPDSVersion.V1_2) as provider:
        with pytest.raises(ProviderError, match="invalid catalog page") as error:
            provider.browse()
    client.close()
    assert error.value.error_code == "catalogue_invalid"
