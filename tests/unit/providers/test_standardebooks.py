from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from ttsforge_library.models import RightsStatus
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.providers.standardebooks import StandardEbooksProvider

FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
 xmlns:media="http://search.yahoo.com/mrss/">
 <id>https://standardebooks.org/feeds/atom/new-releases</id>
 <author><name>Standard Ebooks</name><uri>https://standardebooks.org</uri></author>
 <updated>2025-01-02T03:04:05Z</updated>
 <entry>
  <id>https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva</id>
  <title>Nemesis at Raynham Parva</title>
  <author><name>J. J. Connington</name></author>
  <published>2025-01-01T10:11:12Z</published>
  <updated>2025-01-02T03:04:05Z</updated>
  <rights>Public domain in the United States. Original content released to the public
   domain via the Creative Commons CC0 1.0 Universal Public Domain Dedication.</rights>
  <summary type="text">A mystery novel.</summary>
  <content type="html">&lt;p&gt;An escaped
   &lt;i&gt;HTML&lt;/i&gt; description.&lt;/p&gt;</content>
  <category scheme="https://standardebooks.org/vocab/subjects" term="Mystery"/>
  <category scheme="http://purl.org/dc/terms/LCSH" term="Detective stories"/>
  <media:thumbnail height="525" width="350"
   url="https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva/downloads/cover-thumbnail.jpg"/>
  <link href="https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva"
   rel="alternate" type="application/xhtml+xml"/>
  <link href="https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva/downloads/connington_nemesis.epub?source=feed"
   length="577040" rel="enclosure" title="Recommended compatible epub"
   type="application/epub+zip"/>
  <link href="https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva/downloads/connington_nemesis_advanced.epub?source=feed"
   length="909629" rel="enclosure" title="Advanced epub"
   type="application/epub+zip"/>
  <link href="https://standardebooks.org/downloads/book.kepub.epub"
   rel="enclosure" type="application/kepub+zip"/>
  <link href="https://evil.example/book.epub" rel="enclosure"
   type="application/epub+zip"/>
 </entry>
</feed>"""


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_public_feed_is_partial_and_preserves_rights_and_attribution() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"ETag": '"new-releases-v1"'},
            content=FEED,
        )

    client = _client(handler)
    with StandardEbooksProvider(client, minimum_request_interval_seconds=0) as provider:
        snapshot = provider.fetch_catalogue()
    client.close()

    assert seen[0].url == httpx.URL(
        "https://standardebooks.org/feeds/atom/new-releases"
    )
    assert seen[0].headers["accept"] == "application/atom+xml"
    assert seen[0].headers.get("authorization") is None
    assert snapshot.etag == '"new-releases-v1"'
    assert not snapshot.is_complete
    assert len(snapshot.records) == 1
    record = snapshot.records[0]
    assert record.book_id == "standardebooks:j-j-connington/nemesis-at-raynham-parva"
    assert record.title == "Nemesis at Raynham Parva"
    assert record.contributors[0].name == "J. J. Connington"
    assert record.edition_date == "2025-01-01T10:11:12Z"
    assert record.subjects == ("Mystery", "Detective stories")
    assert record.description == "A mystery novel."
    assert record.source_url == (
        "https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva"
    )
    assert record.cover_url.endswith("cover-thumbnail.jpg")
    assert record.rights_status is RightsStatus.PUBLIC_DOMAIN
    assert record.rights_jurisdiction == "US"
    assert "CC0 1.0" in record.rights_statement
    assert record.provider_metadata["publisher"] == "Standard Ebooks"
    assert record.provider_updated_at is not None
    assert record.provider_updated_at.utcoffset() == timedelta(0)
    assert [item.variant_id for item in record.acquisitions] == [
        "connington_nemesis.epub",
        "connington_nemesis_advanced.epub",
    ]
    assert all(item.convertible for item in record.acquisitions)
    assert record.acquisitions[0].size_bytes == 577040
    assert record.acquisitions[0].url.endswith("?source=feed")


def test_get_book_only_resolves_records_in_the_public_feed() -> None:
    client = _client(lambda request: httpx.Response(200, content=FEED))
    with StandardEbooksProvider(client, minimum_request_interval_seconds=0) as provider:
        record = provider.get_book("j-j-connington/nemesis-at-raynham-parva")
        with pytest.raises(ProviderError) as error:
            provider.get_book("unknown/older-book")
    client.close()

    assert record.external_id == "j-j-connington/nemesis-at-raynham-parva"
    assert error.value.error_code == "book_not_in_public_feed"


def test_conditional_request_preserves_partial_catalogue_on_not_modified() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"old"'
        assert request.headers["if-modified-since"] == "Thu, 02 Jan 2025 03:04:05 GMT"
        return httpx.Response(304, headers={"ETag": '"old"'})

    client = _client(handler)
    with StandardEbooksProvider(client, minimum_request_interval_seconds=0) as provider:
        snapshot = provider.fetch_catalogue(
            etag='"old"', last_modified="Thu, 02 Jan 2025 03:04:05 GMT"
        )
    client.close()

    assert snapshot.not_modified
    assert not snapshot.is_complete
    assert not snapshot.records


def test_public_feed_requests_are_rate_limited(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(
        "ttsforge_library.providers.standardebooks.time.sleep", sleeps.append
    )
    client = _client(lambda request: httpx.Response(200, content=FEED))
    with StandardEbooksProvider(client) as provider:
        provider.fetch_catalogue()
        provider.fetch_catalogue()
    client.close()

    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 2


def test_feed_enforces_response_and_entry_limits() -> None:
    large_client = _client(lambda request: httpx.Response(200, content=FEED))
    with (
        StandardEbooksProvider(
            large_client,
            minimum_request_interval_seconds=0,
            max_feed_bytes=64,
        ) as provider,
        pytest.raises(ProviderError) as error,
    ):
        provider.fetch_catalogue()
    large_client.close()
    assert error.value.error_code == "response_too_large"

    entries_client = _client(lambda request: httpx.Response(200, content=FEED))
    with StandardEbooksProvider(
        entries_client,
        minimum_request_interval_seconds=0,
        max_entries=1,
    ) as provider:
        assert len(provider.fetch_catalogue().records) == 1
    entries_client.close()

    entry = (
        b"<entry>" + FEED.split(b"<entry>", 1)[1].split(b"</entry>", 1)[0] + b"</entry>"
    )
    second_entry = entry.replace(
        b"j-j-connington/nemesis-at-raynham-parva", b"other/another"
    )
    overflow_feed = FEED.replace(b"</feed>", second_entry + b"</feed>")
    overflow_client = _client(
        lambda request: httpx.Response(200, content=overflow_feed)
    )
    with (
        StandardEbooksProvider(
            overflow_client,
            minimum_request_interval_seconds=0,
            max_entries=1,
        ) as provider,
        pytest.raises(ProviderError, match="invalid public feed"),
    ):
        provider.fetch_catalogue()
    overflow_client.close()


def test_provider_does_not_follow_external_redirects_or_accept_xml_entities() -> None:
    requests: list[httpx.Request] = []

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://evil.example/feed"},
        )

    redirect_client = _client(redirect_handler)
    with (
        StandardEbooksProvider(
            redirect_client, minimum_request_interval_seconds=0
        ) as provider,
        pytest.raises(ProviderError) as redirect_error,
    ):
        provider.fetch_catalogue()
    redirect_client.close()
    assert redirect_error.value.error_code == "catalogue_fetch_failed"
    assert len(requests) == 1

    entity_xml = (
        b'<!DOCTYPE feed [<!ENTITY title "Unsafe">]>'
        b'<feed xmlns="http://www.w3.org/2005/Atom">'
        b"<entry><id>https://standardebooks.org/ebooks/author/book</id>"
        b"<title>&title;</title></entry></feed>"
    )
    entity_client = _client(lambda request: httpx.Response(200, content=entity_xml))
    with (
        StandardEbooksProvider(
            entity_client, minimum_request_interval_seconds=0
        ) as provider,
        pytest.raises(ProviderError) as entity_error,
    ):
        provider.fetch_catalogue()
    entity_client.close()
    assert entity_error.value.error_code == "catalogue_invalid"
