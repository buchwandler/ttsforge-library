from __future__ import annotations

import gzip

import httpx
import pytest

from ttsforge_library.models import RightsStatus
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.providers.gutenberg import GutenbergProvider

CATALOGUE_CSV = (
    "Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves\n"
    '1342,Text,1998-06-01,"Pride and Prejudice",en,'
    '"Austen, Jane, 1775-1817;Smith, John","England -- Fiction;Love stories",'
    'PR,"Novels;Romance"\n'
    '7,Sound,1971-12-01,"Audio record",en,,,,'
)


RDF_RECORD = b"""<?xml version="1.0" encoding="utf-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns:dcterms="http://purl.org/dc/terms/"
 xmlns:pgterms="http://www.gutenberg.org/2009/pgterms/"
 xml:base="http://www.gutenberg.org/">
 <pgterms:ebook rdf:about="ebooks/1342">
  <dcterms:issued>1998-06-01</dcterms:issued>
  <dcterms:rights>Public domain in the USA.</dcterms:rights>
  <pgterms:downloads>12345</pgterms:downloads>
  <dcterms:creator><pgterms:agent rdf:about="2009/agents/68">
   <pgterms:name>Austen, Jane</pgterms:name>
   <pgterms:birthdate>1775</pgterms:birthdate>
   <pgterms:deathdate>1817</pgterms:deathdate>
  </pgterms:agent></dcterms:creator>
  <dcterms:title>Pride and Prejudice</dcterms:title>
  <dcterms:description>A short description.</dcterms:description>
  <pgterms:marc520>A summary of the book.</pgterms:marc520>
  <dcterms:language><rdf:Description><rdf:value>en</rdf:value></rdf:Description></dcterms:language>
  <dcterms:subject><rdf:Description>
   <rdf:value>Love stories</rdf:value>
  </rdf:Description></dcterms:subject>
  <pgterms:bookshelf><rdf:Description><rdf:value>Novels</rdf:value></rdf:Description></pgterms:bookshelf>
  <dcterms:hasFormat><pgterms:file rdf:about="https://www.gutenberg.org/ebooks/1342.epub.noimages">
   <dcterms:extent>1000</dcterms:extent>
   <dcterms:format><rdf:Description><rdf:value>application/epub+zip</rdf:value></rdf:Description></dcterms:format>
  </pgterms:file></dcterms:hasFormat>
  <dcterms:hasFormat><pgterms:file rdf:about="https://www.gutenberg.org/ebooks/1342.epub.images">
   <dcterms:extent>2000</dcterms:extent>
   <dcterms:format><rdf:Description><rdf:value>application/epub+zip</rdf:value></rdf:Description></dcterms:format>
  </pgterms:file></dcterms:hasFormat>
  <dcterms:hasFormat><pgterms:file rdf:about="https://evil.example/ebooks/1342.epub">
   <dcterms:format><rdf:Description><rdf:value>application/epub+zip</rdf:value></rdf:Description></dcterms:format>
  </pgterms:file></dcterms:hasFormat>
  <dcterms:hasFormat><pgterms:file rdf:about="https://www.gutenberg.org/ebooks/1342.kindle.noimages">
   <dcterms:format><rdf:Description><rdf:value>application/x-mobipocket-ebook</rdf:value></rdf:Description></dcterms:format>
  </pgterms:file></dcterms:hasFormat>
  <dcterms:hasFormat><pgterms:file rdf:about="https://www.gutenberg.org/cache/epub/1342/pg1342.cover.medium.jpg">
   <dcterms:format><rdf:Description><rdf:value>image/jpeg</rdf:value></rdf:Description></dcterms:format>
  </pgterms:file></dcterms:hasFormat>
 </pgterms:ebook>
</rdf:RDF>"""


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_catalogue_uses_compressed_feed_and_preserves_metadata() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={
                "ETag": '"catalogue-v1"',
                "Last-Modified": "Sat, 20 Dec 2025 12:00:00 GMT",
            },
            content=gzip.compress(CATALOGUE_CSV.encode()),
        )

    client = _client(handler)
    with GutenbergProvider(client) as provider:
        snapshot = provider.fetch_catalogue()

    client.close()
    assert seen[0].url == httpx.URL(
        "https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz"
    )
    assert seen[0].headers["user-agent"] == "TTSForge-Library (local catalogue client)"
    assert seen[0].headers["accept-encoding"] == "identity"
    assert snapshot.is_complete
    assert snapshot.etag == '"catalogue-v1"'
    assert len(snapshot.records) == 1
    record = snapshot.records[0]
    assert record.book_id == "gutenberg:1342"
    assert record.title == "Pride and Prejudice"
    assert record.edition_date == "1998-06-01"
    assert record.normalized_languages == ("en",)
    assert record.contributors[0].name == "Austen, Jane"
    assert record.contributors[0].birth_date == "1775"
    assert record.contributors[0].death_date == "1817"
    assert record.subjects == ("England -- Fiction", "Love stories")
    assert record.provider_metadata["bookshelves"] == ("Novels", "Romance")
    assert record.acquisitions == ()
    assert record.rights_status is RightsStatus.UNKNOWN


def test_catalogue_uses_conditional_validators_for_not_modified() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"old"'
        assert request.headers["if-modified-since"] == "Sat, 20 Dec 2025 12:00:00 GMT"
        return httpx.Response(304, headers={"ETag": '"old"'})

    client = _client(handler)
    with GutenbergProvider(client) as provider:
        snapshot = provider.fetch_catalogue(
            etag='"old"', last_modified="Sat, 20 Dec 2025 12:00:00 GMT"
        )
    client.close()

    assert snapshot.not_modified
    assert not snapshot.records
    assert snapshot.etag == '"old"'


def test_catalogue_rejects_invalid_schema_and_size_overflow() -> None:
    invalid_client = _client(
        lambda request: httpx.Response(
            200, content=gzip.compress(b"id,title\n1,Book\n")
        )
    )
    with GutenbergProvider(invalid_client) as provider:
        with pytest.raises(ProviderError, match="invalid catalogue"):
            provider.fetch_catalogue()
    invalid_client.close()

    large_client = _client(
        lambda request: httpx.Response(
            200, content=gzip.compress(CATALOGUE_CSV.encode())
        )
    )
    with (
        GutenbergProvider(
            large_client, max_catalogue_uncompressed_bytes=32
        ) as provider,
        pytest.raises(ProviderError, match="invalid catalogue"),
    ):
        provider.fetch_catalogue()
    large_client.close()


def test_catalogue_rejects_truncated_gzip_and_record_overflow() -> None:
    truncated_client = _client(
        lambda request: httpx.Response(
            200,
            content=gzip.compress(CATALOGUE_CSV.encode())[:-4],
        )
    )
    with GutenbergProvider(truncated_client) as provider:
        with pytest.raises(ProviderError, match="invalid catalogue"):
            provider.fetch_catalogue()
    truncated_client.close()

    two_records = (
        CATALOGUE_CSV
        + '\n1343,Text,2000-01-01,"Another Book",en,"Doe, Jane",Fiction,PZ,Novels'
    )
    overflow_client = _client(
        lambda request: httpx.Response(
            200,
            content=gzip.compress(two_records.encode()),
        )
    )
    with GutenbergProvider(overflow_client, max_records=1) as provider:
        with pytest.raises(ProviderError, match="invalid catalogue"):
            provider.fetch_catalogue()
    overflow_client.close()


def test_catalogue_rejects_oversized_compressed_response() -> None:
    client = _client(
        lambda request: httpx.Response(
            200, content=gzip.compress(CATALOGUE_CSV.encode())
        )
    )
    with GutenbergProvider(client, max_catalogue_bytes=8) as provider:
        with pytest.raises(ProviderError) as error:
            provider.fetch_catalogue()
    client.close()
    assert error.value.error_code == "response_too_large"


def test_detail_parses_rights_exact_epub_links_and_rdf_metadata() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=RDF_RECORD)

    client = _client(handler)
    with GutenbergProvider(client) as provider:
        record = provider.get_book("1342")
    client.close()

    assert seen[0].url == httpx.URL("https://www.gutenberg.org/ebooks/1342.rdf")
    assert seen[0].headers["accept"] == "application/rdf+xml"
    assert record.title == "Pride and Prejudice"
    assert record.rights_statement == "Public domain in the USA."
    assert record.rights_status is RightsStatus.PUBLIC_DOMAIN
    assert record.rights_jurisdiction == "US"
    assert record.provider_popularity == 12345.0
    assert record.contributors[0].name == "Austen, Jane"
    assert record.contributors[0].birth_date == "1775"
    assert record.normalized_languages == ("en",)
    assert record.subjects == ("Love stories",)
    assert record.description == "A short description. A summary of the book."
    assert record.cover_url.endswith("pg1342.cover.medium.jpg")
    assert [item.variant_id for item in record.acquisitions] == [
        "1342.epub.noimages",
        "1342.epub.images",
    ]
    assert all(item.convertible for item in record.acquisitions)
    assert record.acquisitions[0].size_bytes == 1000


def test_detail_rejects_non_numeric_id_and_invalid_xml() -> None:
    client = _client(lambda request: httpx.Response(200, content=b"not xml"))
    with GutenbergProvider(client) as provider:
        with pytest.raises(ValueError, match="positive decimal"):
            provider.get_book("../1342")
        with pytest.raises(ProviderError) as error:
            provider.get_book("1342")
    client.close()
    assert error.value.error_code == "book_detail_invalid"


def test_detail_enforces_response_limit_and_rejects_xml_entities() -> None:
    oversized_client = _client(lambda request: httpx.Response(200, content=RDF_RECORD))
    with GutenbergProvider(oversized_client, max_detail_bytes=64) as provider:
        with pytest.raises(ProviderError) as size_error:
            provider.get_book("1342")
    oversized_client.close()
    assert size_error.value.error_code == "response_too_large"

    entity_xml = (
        b'<!DOCTYPE rdf:RDF [<!ENTITY title "Unsafe">]>'
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        b'xmlns:dcterms="http://purl.org/dc/terms/" '
        b'xmlns:pgterms="http://www.gutenberg.org/2009/pgterms/">'
        b'<pgterms:ebook rdf:about="https://www.gutenberg.org/ebooks/1342">'
        b"<dcterms:title>&title;</dcterms:title></pgterms:ebook></rdf:RDF>"
    )
    entity_client = _client(lambda request: httpx.Response(200, content=entity_xml))
    with GutenbergProvider(entity_client) as provider:
        with pytest.raises(ProviderError) as xml_error:
            provider.get_book("1342")
    entity_client.close()
    assert xml_error.value.error_code == "book_detail_invalid"


def test_provider_does_not_follow_external_redirects() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://evil.example/ebooks/1342.rdf"},
        )

    client = _client(handler)
    with GutenbergProvider(client) as provider:
        with pytest.raises(ProviderError) as error:
            provider.fetch_catalogue()
    client.close()

    assert len(seen) == 1
    assert error.value.error_code == "catalogue_fetch_failed"


def test_catalogue_progress_reports_download_bytes_and_parse_activity() -> None:
    body = gzip.compress(CATALOGUE_CSV.encode())
    client = _client(
        lambda request: httpx.Response(
            200,
            headers={"Content-Length": str(len(body))},
            content=body,
        )
    )
    events = []
    with GutenbergProvider(client) as provider:
        snapshot = provider.fetch_catalogue(progress=events.append)
    client.close()

    download_events = [event for event in events if event.phase == "downloading"]
    assert download_events[0].completed == 0
    assert download_events[0].total == len(body)
    assert download_events[-1].completed == len(body)
    assert download_events[-1].total == len(body)
    parse_events = [event for event in events if event.phase == "parsing"]
    assert parse_events[0].completed is None
    assert parse_events[-1].completed == 2
    assert parse_events[-1].total is None
    assert len(snapshot.records) == 1

    def without_length(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(200, content=body)
        del response.headers["content-length"]
        return response

    unknown_client = _client(without_length)
    unknown_events = []
    with GutenbergProvider(unknown_client) as provider:
        provider.fetch_catalogue(progress=unknown_events.append)
    unknown_client.close()
    unknown_downloads = [
        event for event in unknown_events if event.phase == "downloading"
    ]
    assert unknown_downloads[0].total is None
    assert unknown_downloads[-1].completed == len(body)
