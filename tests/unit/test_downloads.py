from __future__ import annotations

import hashlib
import io
import json
import stat
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from ttsforge_library.config import NetworkConfig, StorageConfig
from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.downloads import (
    DownloadError,
    DownloadManager,
    RightsAcknowledgementRequired,
)
from ttsforge_library.models import AcquisitionVariant, BookRecord, RightsStatus
from ttsforge_library.sync import CatalogueSynchronizer, SyncSnapshot

_MIMETYPE = b"application/epub+zip"
_CONTAINER = b"""<?xml version="1.0" encoding="UTF-8"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
  <rootfiles><rootfile full-path="OEBPS/content.opf"
    media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def _epub_bytes(
    *,
    opf_content: bytes = b'<package xmlns="http://www.idpf.org/2007/opf"/>',
    mimetype: bytes = _MIMETYPE,
    extra_files: dict[str, bytes] | None = None,
    extra_info: zipfile.ZipInfo | None = None,
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", mimetype, compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", _CONTAINER)
        archive.writestr("OEBPS/content.opf", opf_content)
        for name, content in (extra_files or {}).items():
            archive.writestr(name, content)
        if extra_info is not None:
            archive.writestr(extra_info, b"link target")
    return buffer.getvalue()


def _fixture(
    tmp_path: Path,
    *,
    rights_status: RightsStatus = RightsStatus.OPEN_LICENSE,
    rights_statement: str | None = "CC BY 4.0",
    source_url: str | None = "https://catalog.example/book/42",
    acquisition_url: str = "https://catalog.example/book/42.epub?token=private",
    size_bytes: int | None = None,
    checksum_algorithm: str | None = None,
    checksum: str | None = None,
    network: NetworkConfig | None = None,
) -> tuple[
    CatalogueDatabase,
    StorageConfig,
    NetworkConfig,
    BookRecord,
    AcquisitionVariant,
]:
    database = CatalogueDatabase(tmp_path / "catalogue.sqlite3")
    database.migrate()
    storage_root = tmp_path / "library"
    storage = StorageConfig(
        root_dir=storage_root,
        ebook_dir=storage_root / "ebooks",
        audiobook_dir=storage_root / "audiobooks",
        project_dir=storage_root / "projects",
        cover_cache_dir=storage_root / "cache" / "covers",
        catalogue_path=database.path,
    )
    network_config = network or NetworkConfig(
        timeout_seconds=2.0,
        max_download_mib=2,
        max_archive_expansion_mib=2,
        max_retries=2,
    )
    acquisition = AcquisitionVariant(
        variant_id="epub-main",
        url=acquisition_url,
        media_type="application/epub+zip",
        format="epub",
        size_bytes=size_bytes,
        checksum_algorithm=checksum_algorithm,
        checksum=checksum,
        is_free=True,
        drm_free=True,
    )
    book = BookRecord(
        provider_id="fixture-provider",
        external_id="book/42",
        title="A Test Book",
        source_url=source_url,
        rights_statement=rights_statement,
        rights_jurisdiction=(
            "US" if rights_status is RightsStatus.PUBLIC_DOMAIN else None
        ),
        rights_status=rights_status,
        acquisitions=(acquisition,),
    )
    CatalogueSynchronizer(database).publish(
        SyncSnapshot(
            provider_id=book.provider_id,
            display_name="Fixture provider",
            records=(book,),
            is_complete=False,
        )
    )
    return database, storage, network_config, book, acquisition


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _manager(
    database: CatalogueDatabase,
    storage: StorageConfig,
    network: NetworkConfig,
    client: httpx.Client,
    *,
    allow_local_http: bool = False,
    sleeper=time.sleep,
) -> DownloadManager:
    return DownloadManager(
        database,
        storage,
        network,
        client=client,
        allow_local_http=allow_local_http,
        sleeper=sleeper,
    )


def test_unknown_rights_require_explicit_acknowledgement_before_request(
    tmp_path: Path,
) -> None:
    epub = _epub_bytes()
    requests: list[httpx.Request] = []
    client = _client(
        lambda request: (requests.append(request), httpx.Response(200, content=epub))[1]
    )
    database, storage, network, book, acquisition = _fixture(
        tmp_path,
        rights_status=RightsStatus.UNKNOWN,
        rights_statement=None,
    )
    with _manager(database, storage, network, client) as manager:
        with pytest.raises(RightsAcknowledgementRequired):
            manager.download(book, acquisition)
        assert requests == []
        downloaded = manager.download(
            book, acquisition, acknowledge_unknown_rights=True
        )
    client.close()

    assert downloaded.rights_acknowledged_at is not None
    assert downloaded.source_path.read_bytes() == epub
    manifest = json.loads(downloaded.provenance_path.read_text(encoding="utf-8"))
    assert manifest["rights_status"] == "unknown"
    assert manifest["rights_acknowledged_at"] == (
        downloaded.rights_acknowledged_at.isoformat(timespec="microseconds")
    )
    assert manifest["acquisition_url"] == "https://catalog.example/book/42.epub"
    assert "private" not in downloaded.provenance_path.read_text(encoding="utf-8")


def test_download_is_content_addressed_and_reuses_checksum_valid_cache(
    tmp_path: Path,
) -> None:
    epub = _epub_bytes()
    digest = hashlib.sha256(epub).hexdigest()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=epub)

    client = _client(handler)
    database, storage, network, book, acquisition = _fixture(
        tmp_path,
        source_url="https://catalog.example/book?id=42&token=private",
        size_bytes=len(epub),
        checksum_algorithm="sha-256",
        checksum=digest,
    )
    with _manager(database, storage, network, client) as manager:
        first = manager.download(book, acquisition)
        second = manager.download(book, acquisition)
    client.close()

    assert first.source_sha256 == digest
    assert first.source_path.parent.name == digest
    assert first.source_path.name == "source.epub"
    assert first.reused is False
    assert second.reused is True
    assert second.book_id == book.book_id
    assert second.variant_id == acquisition.variant_id
    assert second.source_path == first.source_path
    assert len(requests) == 1
    assert "private" not in first.provenance_path.read_text(encoding="utf-8")
    assert not list(storage.ebook_dir.glob(".ttsforge-download-*"))


def test_corrupt_cached_content_is_marked_and_downloaded_again(tmp_path: Path) -> None:
    epub = _epub_bytes()
    requests: list[httpx.Request] = []
    client = _client(
        lambda request: (requests.append(request), httpx.Response(200, content=epub))[1]
    )
    database, storage, network, book, acquisition = _fixture(tmp_path)
    with _manager(database, storage, network, client) as manager:
        first = manager.download(book, acquisition)
        first.source_path.write_bytes(b"corrupt")
        second = manager.download(book, acquisition)
    client.close()

    assert second.reused is False
    assert second.source_path.read_bytes() == epub
    assert len(requests) == 2
    with database.connection() as connection:
        row = connection.execute(
            "SELECT status, source_sha256 FROM downloads WHERE acquisition_id = ?",
            (second.acquisition_id,),
        ).fetchone()
    assert row["status"] == "downloaded"
    assert row["source_sha256"] == hashlib.sha256(epub).hexdigest()


def test_restricted_and_drm_protected_rights_are_never_downloaded(
    tmp_path: Path,
) -> None:
    for status in (RightsStatus.RESTRICTED, RightsStatus.DRM_PROTECTED):
        isolated = tmp_path / status.value
        isolated.mkdir()
        database, storage, network, book, acquisition = _fixture(
            isolated, rights_status=status
        )
        requests: list[httpx.Request] = []

        def handler(
            request: httpx.Request, captured_requests=requests
        ) -> httpx.Response:
            captured_requests.append(request)
            return httpx.Response(200, content=_epub_bytes())

        client = _client(handler)
        with _manager(database, storage, network, client) as manager:
            with pytest.raises(DownloadError) as error:
                manager.download(book, acquisition, acknowledge_unknown_rights=True)
        client.close()
        assert error.value.error_code == "rights_not_supported"
        assert requests == []


def test_same_origin_redirect_is_followed_and_external_redirect_is_rejected(
    tmp_path: Path,
) -> None:
    epub = _epub_bytes()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/book/42.epub":
            return httpx.Response(302, headers={"Location": "/files/42.epub"})
        return httpx.Response(200, content=epub)

    client = _client(handler)
    database, storage, network, book, acquisition = _fixture(tmp_path)
    with _manager(database, storage, network, client) as manager:
        downloaded = manager.download(book, acquisition)
    client.close()
    assert downloaded.source_path.read_bytes() == epub
    assert [request.url.path for request in requests] == [
        "/book/42.epub",
        "/files/42.epub",
    ]

    external_requests: list[httpx.Request] = []
    external_client = _client(
        lambda request: (
            external_requests.append(request),
            httpx.Response(
                302,
                headers={"Location": "https://other.example/book.epub"},
            ),
        )[1]
    )
    (
        external_database,
        external_storage,
        external_network,
        external_book,
        external_acq,
    ) = _fixture(tmp_path / "external")
    with (
        _manager(
            external_database, external_storage, external_network, external_client
        ) as manager,
        pytest.raises(DownloadError) as error,
    ):
        manager.download(external_book, external_acq)
    external_client.close()

    assert error.value.error_code == "redirect_origin_changed"
    assert len(external_requests) == 1


def test_interrupted_transfer_retries_and_discards_partial_bytes(
    tmp_path: Path,
) -> None:
    epub = _epub_bytes()
    requests: list[httpx.Request] = []

    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial transfer"
            raise httpx.ReadError("connection interrupted")

        def close(self) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, stream=InterruptedStream())
        return httpx.Response(200, content=epub)

    client = _client(handler)
    database, storage, network, book, acquisition = _fixture(
        tmp_path,
        network=NetworkConfig(
            timeout_seconds=2.0,
            max_download_mib=2,
            max_archive_expansion_mib=2,
            max_retries=1,
        ),
    )
    with _manager(
        database, storage, network, client, sleeper=lambda delay: None
    ) as manager:
        downloaded = manager.download(book, acquisition)
    client.close()

    assert len(requests) == 2
    assert downloaded.source_path.read_bytes() == epub


def test_retry_after_is_honored_for_rate_limited_response(tmp_path: Path) -> None:
    epub = _epub_bytes()
    requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, content=epub)

    client = _client(handler)
    database, storage, network, book, acquisition = _fixture(
        tmp_path,
        network=NetworkConfig(
            timeout_seconds=2.0,
            max_download_mib=2,
            max_archive_expansion_mib=2,
            max_retries=1,
        ),
    )
    with _manager(database, storage, network, client, sleeper=sleeps.append) as manager:
        downloaded = manager.download(book, acquisition)
    client.close()

    assert downloaded.source_path.read_bytes() == epub
    assert len(requests) == 2
    assert sleeps == [2.0]


def test_archive_paths_symlinks_drm_and_expansion_are_rejected(tmp_path: Path) -> None:
    unsafe_link = zipfile.ZipInfo("OEBPS/link")
    unsafe_link.external_attr = (stat.S_IFLNK | 0o777) << 16
    cases = (
        (_epub_bytes(extra_files={"../outside": b"unsafe"}), "epub_path_unsafe"),
        (_epub_bytes(extra_info=unsafe_link), "epub_symlink_unsupported"),
        (
            _epub_bytes(extra_files={"META-INF/rights.xml": b"<rights/>"}),
            "drm_protected",
        ),
        (_epub_bytes(mimetype=b"text/html"), "epub_mimetype_invalid"),
    )
    for index, (content, expected_code) in enumerate(cases):
        isolated = tmp_path / f"archive-{index}"
        isolated.mkdir()

        def handler(request: httpx.Request, body=content) -> httpx.Response:
            return httpx.Response(200, content=body)

        client = _client(handler)
        database, storage, network, book, acquisition = _fixture(isolated)
        with _manager(database, storage, network, client) as manager:
            with pytest.raises(DownloadError) as error:
                manager.download(book, acquisition)
        client.close()
        assert error.value.error_code == expected_code
        assert not list(storage.ebook_dir.glob("**/source.epub"))

    expanded = _epub_bytes(opf_content=b"x" * (1024 * 1024))
    expanded_root = tmp_path / "expanded"
    expanded_root.mkdir()
    expanded_network = NetworkConfig(
        timeout_seconds=2.0,
        max_download_mib=2,
        max_archive_expansion_mib=1,
        max_retries=0,
    )
    client = _client(lambda request: httpx.Response(200, content=expanded))
    database, storage, network, book, acquisition = _fixture(
        expanded_root, network=expanded_network
    )
    with _manager(database, storage, network, client) as manager:
        with pytest.raises(DownloadError) as error:
            manager.download(book, acquisition)
    client.close()
    assert error.value.error_code == "archive_expansion_too_large"


def test_cache_uses_content_hash_not_only_file_presence(tmp_path: Path) -> None:
    epub = _epub_bytes()
    client = _client(lambda request: httpx.Response(200, content=epub))
    database, storage, network, book, acquisition = _fixture(tmp_path)
    with _manager(database, storage, network, client) as manager:
        first = manager.download(book, acquisition)
        first.source_path.write_bytes(epub + b"tampering")
        second = manager.download(book, acquisition)
    client.close()

    assert first.source_path == second.source_path
    assert second.reused is False
    assert second.source_path.read_bytes() == epub


def test_concurrent_requests_publish_one_download(tmp_path: Path) -> None:
    epub = _epub_bytes()
    request_lock = threading.Lock()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        with request_lock:
            requests.append(request)
        time.sleep(0.05)
        return httpx.Response(200, content=epub)

    client = _client(handler)
    database, storage, network, book, acquisition = _fixture(tmp_path)
    with _manager(database, storage, network, client) as manager:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(manager.download, book, acquisition)
            second = executor.submit(manager.download, book, acquisition)
            results = (first.result(), second.result())
    client.close()

    assert len(requests) == 1
    assert sorted(result.reused for result in results) == [False, True]


def test_local_http_requires_explicit_loopback_opt_in(tmp_path: Path) -> None:
    epub = _epub_bytes()
    client = _client(lambda request: httpx.Response(200, content=epub))
    database, storage, network, book, _ = _fixture(
        tmp_path, acquisition_url="http://127.0.0.1:8000/book.epub"
    )
    acquisition = book.acquisitions[0]
    with _manager(database, storage, network, client) as manager:
        with pytest.raises(DownloadError, match="HTTPS"):
            manager.download(book, acquisition)
    client.close()

    allowed_client = _client(lambda request: httpx.Response(200, content=epub))
    with _manager(
        database,
        storage,
        network,
        allowed_client,
        allow_local_http=True,
    ) as manager:
        result = manager.download(book, acquisition)
    allowed_client.close()
    assert result.source_path.read_bytes() == epub


def test_managed_path_symlink_is_rejected_before_fetch(tmp_path: Path) -> None:
    database, storage, network, book, acquisition = _fixture(tmp_path)
    storage.ebook_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (storage.ebook_dir / book.provider_id).symlink_to(outside, target_is_directory=True)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=_epub_bytes())

    client = _client(handler)
    with _manager(database, storage, network, client) as manager:
        with pytest.raises(DownloadError) as error:
            manager.download(book, acquisition)
    client.close()

    assert error.value.error_code == "managed_path_unsafe"
    assert requests == []
    assert list(outside.iterdir()) == []
