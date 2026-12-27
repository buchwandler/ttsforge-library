"""Rights-aware, content-addressed EPUB acquisition."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from ttsforge_library.config import NetworkConfig, StorageConfig
from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.editions import AcquisitionIdentity
from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    RightsStatus,
    sanitize_description,
)
from ttsforge_library.sync import acquisition_variant_key

_MIMETYPE = b"application/epub+zip"
_FONT_OBFUSCATION_ALGORITHMS = {
    "http://www.idpf.org/2008/embedding",
    "http://ns.adobe.com/pdf/enc#RC",
}
_RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
_MAX_EPUB_ENTRIES = 100_000
_MAX_CONTAINER_XML_BYTES = 1024 * 1024


class DownloadError(RuntimeError):
    """A safe, non-sensitive acquisition failure."""

    def __init__(self, error_code: str, safe_diagnostic: str) -> None:
        super().__init__(safe_diagnostic)
        self.error_code = error_code
        self.safe_diagnostic = safe_diagnostic


class RightsAcknowledgementRequired(DownloadError):
    def __init__(self) -> None:
        super().__init__(
            "rights_acknowledgement_required",
            "Rights are unknown. Explicit acknowledgement is required before download.",
        )


@dataclass(frozen=True, slots=True)
class DownloadRecord:
    provider_id: str
    book_id: str
    variant_id: str
    acquisition_id: str
    source_path: Path
    provenance_path: Path
    source_sha256: str
    size_bytes: int
    rights_acknowledged_at: datetime | None
    downloaded_at: datetime
    reused: bool


class DownloadManager:
    """Stream and verify EPUBs before publishing them into managed storage."""

    def __init__(
        self,
        database: CatalogueDatabase,
        storage: StorageConfig,
        network: NetworkConfig,
        *,
        client: httpx.Client | None = None,
        user_agent: str = "TTSForge-Library (local catalogue client)",
        allow_local_http: bool = False,
        max_redirects: int = 5,
        lock_timeout_seconds: float = 120.0,
        sleeper=time.sleep,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("user_agent must not be empty.")
        if max_redirects < 0 or lock_timeout_seconds <= 0:
            raise ValueError("Download redirect and lock limits are invalid.")
        self.database = database
        self.storage = storage
        self.network = network
        self._user_agent = user_agent
        self._allow_local_http = allow_local_http
        self._max_redirects = max_redirects
        self._lock_timeout_seconds = lock_timeout_seconds
        self._sleep = sleeper
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=network.timeout_seconds,
            follow_redirects=False,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> DownloadManager:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def download(
        self,
        book: BookRecord,
        acquisition: AcquisitionVariant,
        *,
        acknowledge_unknown_rights: bool = False,
    ) -> DownloadRecord:
        self._validate_selection(book, acquisition)
        variant_key = acquisition_variant_key(book.book_id, acquisition.variant_id)
        self._ensure_catalogued(book.book_id, variant_key)
        ebook_root = self.storage.ebook_dir.resolve()
        try:
            ebook_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadError(
                "managed_path_unavailable",
                "The configured ebook directory is not writable.",
            ) from exc
        lock_key = "\0".join((book.book_id, acquisition.variant_id)).encode()
        lock_name = hashlib.sha256(lock_key).hexdigest() + ".lock"
        lock_root = ebook_root / ".locks"
        if lock_root.is_symlink():
            raise DownloadError(
                "managed_path_unsafe",
                "The acquisition lock directory must not be a symbolic link.",
            )
        try:
            lock_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadError(
                "managed_path_unavailable",
                "The acquisition lock directory is not writable.",
            ) from exc
        lock_root = lock_root.resolve()
        if not lock_root.is_relative_to(ebook_root):
            raise DownloadError(
                "managed_path_unsafe",
                "The acquisition lock directory resolves outside managed storage.",
            )
        lock_path = lock_root / lock_name

        with _file_lock(lock_path, self._lock_timeout_seconds):
            cached = self._cached_download(
                book.book_id,
                book.provider_id,
                acquisition.variant_id,
                variant_key,
                require_acknowledgement=book.rights_status is RightsStatus.UNKNOWN,
            )
            if cached is not None:
                return cached
            if (
                book.rights_status is RightsStatus.UNKNOWN
                and not acknowledge_unknown_rights
            ):
                raise RightsAcknowledgementRequired()

            book_key = hashlib.sha256(
                book.book_id.encode("utf-8")
            ).hexdigest()[:24]
            self._ensure_managed_directory(
                ebook_root, (book.provider_id, book_key)
            )

            temporary_path = self._create_temporary_file(ebook_root)
            try:
                source_sha256, size_bytes = self._stream_download(
                    acquisition, temporary_path
                )
                self._validate_epub(temporary_path)
                acquisition_id = AcquisitionIdentity(
                    provider_id=book.provider_id,
                    external_id=book.external_id,
                    variant_id=acquisition.variant_id,
                    source_sha256=source_sha256,
                ).acquisition_id
                destination = self._destination_path(
                    ebook_root, book, source_sha256
                )
                now = datetime.now(timezone.utc)
                acknowledged_at = (
                    now
                    if book.rights_status is RightsStatus.UNKNOWN
                    and acknowledge_unknown_rights
                    else None
                )
                manifest = self._provenance(
                    book,
                    acquisition,
                    acquisition_id,
                    source_sha256,
                    size_bytes,
                    acknowledged_at,
                    now,
                )
                os.replace(temporary_path, destination)
                provenance_path = destination.parent / "provenance.json"
                self._write_json_atomically(provenance_path, manifest)
                self._publish_download(
                    acquisition_id=acquisition_id,
                    variant_key=variant_key,
                    source_sha256=source_sha256,
                    local_path=destination,
                    size_bytes=size_bytes,
                    rights_acknowledged_at=acknowledged_at,
                    downloaded_at=now,
                    provenance=manifest,
                )
                return DownloadRecord(
                    provider_id=book.provider_id,
                    book_id=book.book_id,
                    variant_id=acquisition.variant_id,
                    acquisition_id=acquisition_id,
                    source_path=destination,
                    provenance_path=provenance_path,
                    source_sha256=source_sha256,
                    size_bytes=size_bytes,
                    rights_acknowledged_at=acknowledged_at,
                    downloaded_at=now,
                    reused=False,
                )
            except BaseException:
                temporary_path.unlink(missing_ok=True)
                raise

    def _validate_selection(
        self, book: BookRecord, acquisition: AcquisitionVariant
    ) -> None:
        if acquisition not in book.acquisitions:
            raise DownloadError(
                "acquisition_not_in_book",
                "The selected acquisition does not belong to this catalogue record.",
            )
        if book.rights_status in {RightsStatus.RESTRICTED, RightsStatus.DRM_PROTECTED}:
            raise DownloadError(
                "rights_not_supported",
                "Restricted or DRM-protected works are not supported.",
            )
        if not acquisition.convertible:
            raise DownloadError(
                "acquisition_not_convertible",
                "Only provider-confirmed free, DRM-free acquisitions are supported.",
            )
        if (
            acquisition.format.casefold() != "epub"
            or acquisition.media_type.split(";", 1)[0].strip().casefold()
            != "application/epub+zip"
        ):
            raise DownloadError(
                "format_not_supported",
                "Only EPUB acquisitions are supported.",
            )
        if (
            acquisition.size_bytes is not None
            and acquisition.size_bytes > self._max_download_bytes
        ):
            raise DownloadError(
                "download_too_large",
                "The advertised EPUB size exceeds the configured download limit.",
            )
        self._checksum_name(acquisition)

    @property
    def _max_download_bytes(self) -> int:
        return self.network.max_download_mib * 1024 * 1024

    @property
    def _max_archive_expansion_bytes(self) -> int:
        return self.network.max_archive_expansion_mib * 1024 * 1024

    def _ensure_catalogued(self, book_id: str, variant_key: str) -> None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM acquisitions WHERE variant_key = ? AND book_id = ?",
                (variant_key, book_id),
            ).fetchone()
        if row is None:
            raise DownloadError(
                "acquisition_not_catalogued",
                "The selected acquisition is not present in the local catalogue.",
            )

    def _cached_download(
        self,
        book_id: str,
        provider_id: str,
        variant_id: str,
        variant_key: str,
        *,
        require_acknowledgement: bool,
    ) -> DownloadRecord | None:
        with self.database.connection() as connection:
            row = connection.execute(
                """SELECT acquisition_id, source_sha256, local_path, size_bytes,
                          rights_acknowledged_at, downloaded_at, status
                   FROM downloads WHERE variant_key = ?
                   ORDER BY downloaded_at DESC LIMIT 1""",
                (variant_key,),
            ).fetchone()
        if row is None or row["status"] != "downloaded":
            return None
        acknowledged_text = str(row["rights_acknowledged_at"] or "")
        acknowledged_at = self._parse_timestamp(acknowledged_text)
        if require_acknowledgement and acknowledged_at is None:
            return None
        source_path = Path(str(row["local_path"]))
        ebook_root = self.storage.ebook_dir.resolve()
        try:
            resolved_path = source_path.resolve(strict=False)
            if not resolved_path.is_relative_to(ebook_root):
                self._mark_download_status(str(row["acquisition_id"]), "corrupt")
                return None
        except (OSError, RuntimeError):
            self._mark_download_status(str(row["acquisition_id"]), "corrupt")
            return None
        if source_path.is_symlink() or not source_path.is_file():
            self._mark_download_status(str(row["acquisition_id"]), "missing")
            return None
        expected_sha256 = str(row["source_sha256"]).casefold()
        try:
            actual_sha256, actual_size = self._hash_file(source_path)
        except OSError:
            self._mark_download_status(str(row["acquisition_id"]), "missing")
            return None
        provenance_path = source_path.parent / "provenance.json"
        if (
            actual_sha256 != expected_sha256
            or actual_size != int(row["size_bytes"])
            or not provenance_path.is_file()
        ):
            self._mark_download_status(str(row["acquisition_id"]), "corrupt")
            return None
        downloaded_at = self._parse_timestamp(str(row["downloaded_at"]))
        if downloaded_at is None:
            self._mark_download_status(str(row["acquisition_id"]), "corrupt")
            return None
        return DownloadRecord(
            provider_id=provider_id,
            book_id=book_id,
            variant_id=variant_id,
            acquisition_id=str(row["acquisition_id"]),
            source_path=source_path,
            provenance_path=provenance_path,
            source_sha256=actual_sha256,
            size_bytes=actual_size,
            rights_acknowledged_at=acknowledged_at,
            downloaded_at=downloaded_at,
            reused=True,
        )

    def _mark_download_status(self, acquisition_id: str, status: str) -> None:
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE downloads SET status = ? WHERE acquisition_id = ?",
                (status, acquisition_id),
            )

    def _stream_download(
        self, acquisition: AcquisitionVariant, temporary_path: Path
    ) -> tuple[str, int]:
        target = self._validate_download_url(acquisition.url)
        initial_origin = self._url_origin(target)
        redirects = 0
        retries = 0
        checksum_name = self._checksum_name(acquisition)
        while True:
            retry_delay: float | None = None
            try:
                with self._client.stream(
                    "GET",
                    target,
                    headers={
                        "User-Agent": self._user_agent,
                        "Accept": "application/epub+zip",
                        "Accept-Encoding": "identity",
                    },
                    timeout=self.network.timeout_seconds,
                    follow_redirects=False,
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location or redirects >= self._max_redirects:
                            raise DownloadError(
                                "redirect_limit_exceeded",
                                "The EPUB server exceeded the safe redirect limit.",
                            )
                        redirected = self._validate_download_url(
                            urljoin(target, location)
                        )
                        if self._url_origin(redirected) != initial_origin:
                            raise DownloadError(
                                "redirect_origin_changed",
                                "The EPUB server redirected outside "
                                "its original origin.",
                            )
                        target = redirected
                        redirects += 1
                        continue
                    if response.status_code in _RETRYABLE_STATUS_CODES:
                        if retries >= self.network.max_retries:
                            raise DownloadError(
                                "download_http_error",
                                f"EPUB request failed with HTTP "
                                f"{response.status_code}.",
                            )
                        retry_delay = self._retry_delay(
                            response.headers.get("retry-after"), retries
                        )
                    elif response.status_code != 200:
                        raise DownloadError(
                            "download_http_error",
                            f"EPUB request failed with HTTP "
                            f"{response.status_code}.",
                        )
                    else:
                        result = self._write_response(
                            response,
                            temporary_path,
                            acquisition,
                            checksum_name,
                        )
                        return result
            except DownloadError:
                raise
            except httpx.HTTPError as exc:
                if retries >= self.network.max_retries:
                    raise DownloadError(
                        "download_network_error",
                        "The EPUB transfer failed after the configured retries.",
                    ) from exc
                retry_delay = self._retry_delay(None, retries)
            if retry_delay is not None:
                retries += 1
                self._sleep(retry_delay)

    def _write_response(
        self,
        response: httpx.Response,
        temporary_path: Path,
        acquisition: AcquisitionVariant,
        checksum_name: str | None,
    ) -> tuple[str, int]:
        content_length = self._content_length(response.headers.get("content-length"))
        if content_length is not None and content_length > self._max_download_bytes:
            raise DownloadError(
                "download_too_large",
                "The EPUB response exceeds the configured download limit.",
            )
        content_encoding = response.headers.get(
            "content-encoding", "identity"
        ).casefold()
        body_length = content_length if content_encoding == "identity" else None
        if (
            body_length is not None
            and acquisition.size_bytes is not None
            and body_length != acquisition.size_bytes
        ):
            raise DownloadError(
                "advertised_size_mismatch",
                "The EPUB response size does not match provider metadata.",
            )
        sha256 = hashlib.sha256()
        secondary_hash = hashlib.new(checksum_name) if checksum_name else None
        size_bytes = 0
        try:
            with temporary_path.open("wb") as output:
                for chunk in response.iter_bytes():
                    size_bytes += len(chunk)
                    if size_bytes > self._max_download_bytes:
                        raise DownloadError(
                            "download_too_large",
                            "The EPUB response exceeds the configured download limit.",
                        )
                    output.write(chunk)
                    sha256.update(chunk)
                    if secondary_hash is not None:
                        secondary_hash.update(chunk)
                output.flush()
                os.fsync(output.fileno())
        except OSError as exc:
            raise DownloadError(
                "local_write_failed",
                "The EPUB could not be written to managed storage.",
            ) from exc
        if body_length is not None and size_bytes != body_length:
            raise DownloadError(
                "transfer_size_mismatch",
                "The EPUB transfer ended at an unexpected size.",
            )
        if acquisition.size_bytes is not None and size_bytes != acquisition.size_bytes:
            raise DownloadError(
                "advertised_size_mismatch",
                "The EPUB size does not match provider metadata.",
            )
        if (
            acquisition.checksum is not None
            and secondary_hash is not None
            and secondary_hash.hexdigest().casefold()
            != acquisition.checksum.casefold()
        ):
            raise DownloadError(
                "checksum_mismatch",
                "The EPUB checksum does not match provider metadata.",
            )
        return sha256.hexdigest(), size_bytes

    def _validate_epub(self, path: Path) -> None:
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                if not entries or len(entries) > _MAX_EPUB_ENTRIES:
                    raise DownloadError(
                        "epub_structure_invalid",
                        "The archive has no EPUB entries or exceeds the entry limit.",
                    )
                if entries[0].filename != "mimetype":
                    raise DownloadError(
                        "epub_mimetype_invalid",
                        "The EPUB mimetype entry must be first in the archive.",
                    )
                if entries[0].compress_type != zipfile.ZIP_STORED:
                    raise DownloadError(
                        "epub_mimetype_invalid",
                        "The EPUB mimetype entry must be uncompressed.",
                    )
                names: set[str] = set()
                total_expansion = 0
                for entry in entries:
                    self._validate_zip_entry(entry)
                    normalized_name = entry.filename.casefold()
                    if normalized_name in names:
                        raise DownloadError(
                            "epub_structure_invalid",
                            "The EPUB archive contains duplicate member paths.",
                        )
                    names.add(normalized_name)
                    if entry.flag_bits & 0x1:
                        raise DownloadError(
                            "drm_protected",
                            "Encrypted ZIP members are not supported.",
                        )
                    if entry.compress_type not in {
                        zipfile.ZIP_STORED,
                        zipfile.ZIP_DEFLATED,
                    }:
                        raise DownloadError(
                            "epub_compression_unsupported",
                            "The EPUB uses an unsupported ZIP compression method.",
                        )
                    total_expansion += entry.file_size
                    if total_expansion > self._max_archive_expansion_bytes:
                        raise DownloadError(
                            "archive_expansion_too_large",
                            "The EPUB exceeds the configured archive expansion limit.",
                        )
                if archive.read(entries[0]) != _MIMETYPE:
                    raise DownloadError(
                        "epub_mimetype_invalid",
                        "The EPUB mimetype value is invalid.",
                    )
                by_name = {entry.filename.casefold(): entry for entry in entries}
                container_info = by_name.get("meta-inf/container.xml")
                if container_info is None:
                    raise DownloadError(
                        "epub_container_missing",
                        "The EPUB container document is missing.",
                    )
                if container_info.file_size > _MAX_CONTAINER_XML_BYTES:
                    raise DownloadError(
                        "epub_container_too_large",
                        "The EPUB container document exceeds its size limit.",
                    )
                container = ElementTree.fromstring(archive.read(container_info))
                rootfile_path = self._rootfile_path(container)
                if rootfile_path.casefold() not in by_name:
                    raise DownloadError(
                        "epub_package_missing",
                        "The EPUB package document is missing.",
                    )
                if "meta-inf/rights.xml" in by_name:
                    raise DownloadError(
                        "drm_protected",
                        "EPUB rights-management files are not supported.",
                    )
                encryption_info = by_name.get("meta-inf/encryption.xml")
                if encryption_info is not None:
                    self._validate_encryption_document(archive, encryption_info)
                if archive.testzip() is not None:
                    raise DownloadError(
                        "epub_corrupt",
                        "The EPUB archive failed its CRC integrity check.",
                    )
        except DownloadError:
            raise
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            OSError,
            RuntimeError,
            zlib.error,
        ) as exc:
            raise DownloadError(
                "epub_invalid",
                "The downloaded file is not a valid, readable EPUB archive.",
            ) from exc
        except (DefusedXmlException, ElementTree.ParseError, ValueError) as exc:
            raise DownloadError(
                "epub_container_invalid",
                "The EPUB container document is invalid or unsafe.",
            ) from exc

    @staticmethod
    def _validate_zip_entry(entry: zipfile.ZipInfo) -> None:
        name = entry.filename
        clean_name = name[:-1] if name.endswith("/") else name
        path = PurePosixPath(clean_name)
        if (
            not clean_name
            or "\\" in name
            or "\x00" in name
            or path.is_absolute()
            or re.match(r"^[A-Za-z]:", clean_name)
            or any(part in {"", ".", ".."} for part in clean_name.split("/"))
        ):
            raise DownloadError(
                "epub_path_unsafe",
                "The EPUB archive contains an unsafe member path.",
            )
        mode = entry.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise DownloadError(
                "epub_symlink_unsupported",
                "The EPUB archive contains a symbolic link.",
            )

    @staticmethod
    def _rootfile_path(container: ElementTree.Element) -> str:
        for element in container.iter():
            if element.tag.rsplit("}", 1)[-1] == "rootfile":
                path_value: object = element.get("full-path", "")
                if not isinstance(path_value, str) or not path_value:
                    raise ValueError("EPUB container has an invalid rootfile path.")
                DownloadManager._validate_zip_entry(zipfile.ZipInfo(path_value))
                return path_value
        raise ValueError("EPUB container has no rootfile.")

    @staticmethod
    def _validate_encryption_document(
        archive: zipfile.ZipFile, entry: zipfile.ZipInfo
    ) -> None:
        if entry.file_size > _MAX_CONTAINER_XML_BYTES:
            raise DownloadError(
                "epub_encryption_document_too_large",
                "The EPUB encryption document exceeds its size limit.",
            )
        root = ElementTree.fromstring(archive.read(entry))
        algorithms = [
            element.get("Algorithm", "")
            for element in root.iter()
            if element.tag.rsplit("}", 1)[-1] == "EncryptionMethod"
        ]
        if not algorithms or any(
            algorithm not in _FONT_OBFUSCATION_ALGORITHMS for algorithm in algorithms
        ):
            raise DownloadError(
                "drm_protected",
                "The EPUB contains unsupported encryption or DRM metadata.",
            )

    @staticmethod
    def _ensure_managed_directory(
        ebook_root: Path, components: tuple[str, ...]
    ) -> Path:
        parent = ebook_root
        for component in components:
            parent = parent / component
            if parent.is_symlink():
                raise DownloadError(
                    "managed_path_unsafe",
                    "The managed ebook path must not contain symbolic links.",
                )
            try:
                parent.mkdir(exist_ok=True)
            except OSError as exc:
                raise DownloadError(
                    "managed_path_unavailable",
                    "The managed ebook directory cannot be created.",
                ) from exc
            parent = parent.resolve()
            if not parent.is_relative_to(ebook_root):
                raise DownloadError(
                    "managed_path_unsafe",
                    "The managed ebook path resolves outside "
                    "the configured ebook root.",
                )
        return parent

    def _destination_path(
        self, ebook_root: Path, book: BookRecord, source_sha256: str
    ) -> Path:
        book_key = hashlib.sha256(
            book.book_id.encode("utf-8")
        ).hexdigest()[:24]
        parent = self._ensure_managed_directory(
            ebook_root, (book.provider_id, book_key, source_sha256)
        )
        return parent / "source.epub"

    def _create_temporary_file(self, ebook_root: Path) -> Path:
        try:
            descriptor, name = tempfile.mkstemp(
                prefix=".ttsforge-download-", dir=ebook_root
            )
            os.close(descriptor)
        except OSError as exc:
            raise DownloadError(
                "local_write_failed",
                "A temporary EPUB file could not be created in managed storage.",
            ) from exc
        return Path(name)

    def _provenance(
        self,
        book: BookRecord,
        acquisition: AcquisitionVariant,
        acquisition_id: str,
        source_sha256: str,
        size_bytes: int,
        acknowledged_at: datetime | None,
        downloaded_at: datetime,
    ) -> dict[str, object]:
        return {
            "schema_version": 1,
            "provider_id": book.provider_id,
            "external_id": book.external_id,
            "title": sanitize_description(book.title),
            "source_record_url": self._redact_url(book.source_url),
            "acquisition_url": self._redact_url(acquisition.url),
            "variant_id": acquisition.variant_id,
            "acquisition_id": acquisition_id,
            "media_type": acquisition.media_type,
            "rights_status": book.rights_status.value,
            "rights_statement": (
                sanitize_description(book.rights_statement or "") or None
            ),
            "rights_jurisdiction": book.rights_jurisdiction,
            "rights_acknowledged_at": (
                acknowledged_at.isoformat(timespec="microseconds")
                if acknowledged_at is not None
                else None
            ),
            "source_sha256": source_sha256,
            "size_bytes": size_bytes,
            "downloaded_at": downloaded_at.isoformat(timespec="microseconds"),
        }

    @staticmethod
    def _redact_url(url: str | None) -> str | None:
        if url is None:
            return None
        parsed = urlsplit(url)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    @staticmethod
    def _write_json_atomically(path: Path, value: dict[str, object]) -> None:
        temporary_path: Path | None = None
        try:
            descriptor, name = tempfile.mkstemp(
                prefix=".provenance-", dir=path.parent
            )
            temporary_path = Path(name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(value, output, ensure_ascii=False, sort_keys=True, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary_path, path)
        except OSError as exc:
            raise DownloadError(
                "provenance_write_failed",
                "The local download provenance manifest could not be written.",
            ) from exc
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _publish_download(
        self,
        *,
        acquisition_id: str,
        variant_key: str,
        source_sha256: str,
        local_path: Path,
        size_bytes: int,
        rights_acknowledged_at: datetime | None,
        downloaded_at: datetime,
        provenance: dict[str, object],
    ) -> None:
        acknowledgement = (
            rights_acknowledged_at.isoformat(timespec="microseconds")
            if rights_acknowledged_at is not None
            else ""
        )
        provenance_json = json.dumps(
            provenance,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO downloads (
                       acquisition_id, variant_key, source_sha256, local_path,
                       size_bytes, rights_acknowledged_at, downloaded_at,
                       provenance_json, status
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'downloaded')
                   ON CONFLICT(acquisition_id) DO UPDATE SET
                       variant_key = excluded.variant_key,
                       source_sha256 = excluded.source_sha256,
                       local_path = excluded.local_path,
                       size_bytes = excluded.size_bytes,
                       rights_acknowledged_at = excluded.rights_acknowledged_at,
                       downloaded_at = excluded.downloaded_at,
                       provenance_json = excluded.provenance_json,
                       status = 'downloaded'""",
                (
                    acquisition_id,
                    variant_key,
                    source_sha256,
                    str(local_path),
                    size_bytes,
                    acknowledgement,
                    downloaded_at.isoformat(timespec="microseconds"),
                    provenance_json,
                ),
            )

    def _validate_download_url(self, url: str) -> str:
        try:
            parsed = urlsplit(url)
            origin = self._url_origin(url)
        except ValueError as exc:
            raise DownloadError(
                "download_url_invalid", "The EPUB URL is invalid."
            ) from exc
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise DownloadError(
                "download_url_invalid", "The EPUB URL is invalid."
            )
        if origin[0] == "https":
            return url
        if origin[0] == "http" and self._allow_local_http:
            hostname = parsed.hostname.casefold()
            try:
                local = hostname == "localhost" or ipaddress.ip_address(
                    hostname
                ).is_loopback
            except ValueError:
                local = hostname == "localhost"
            if local:
                return url
        raise DownloadError(
            "download_url_unsafe",
            "EPUB downloads require HTTPS, or explicitly enabled localhost HTTP.",
        )

    @staticmethod
    def _url_origin(url: str) -> tuple[str, str, int]:
        parsed = urlsplit(url)
        return (
            parsed.scheme,
            parsed.hostname or "",
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )

    @staticmethod
    def _content_length(value: str | None) -> int | None:
        if value is None:
            return None
        try:
            length = int(value)
        except ValueError as exc:
            raise DownloadError(
                "content_length_invalid", "The EPUB server returned an invalid size."
            ) from exc
        if length < 0:
            raise DownloadError(
                "content_length_invalid", "The EPUB server returned an invalid size."
            )
        return length

    @staticmethod
    def _checksum_name(acquisition: AcquisitionVariant) -> str | None:
        if acquisition.checksum_algorithm is None:
            return None
        normalized = acquisition.checksum_algorithm.casefold().replace("-", "")
        if normalized not in {"sha256", "sha1", "md5"}:
            raise DownloadError(
                "checksum_algorithm_unsupported",
                "The provider checksum algorithm is not supported.",
            )
        try:
            hashlib.new(normalized)
        except ValueError as exc:
            raise DownloadError(
                "checksum_algorithm_unsupported",
                "The provider checksum algorithm is not supported.",
            ) from exc
        return normalized

    @staticmethod
    def _parse_timestamp(value: str) -> datetime | None:
        if not value:
            return None
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            return None
        return timestamp

    @staticmethod
    def _hash_file(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
        return digest.hexdigest(), size

    def _retry_delay(self, retry_after: str | None, retries: int) -> float:
        if retry_after:
            try:
                delay = float(retry_after)
                return float(min(60.0, max(0.0, delay)))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
                    return float(min(60.0, max(0.0, delay)))
                except (TypeError, ValueError, OverflowError):
                    pass
        return float(min(8.0, 0.25 * (2**retries)))


@contextmanager
def _file_lock(path: Path, timeout_seconds: float) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise DownloadError(
            "managed_path_unsafe", "The acquisition lock path is unsafe."
        )
    deadline = time.monotonic() + timeout_seconds
    with path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            locking_name = "locking"
            locking = getattr(msvcrt, locking_name)
            nonblocking_mode_name = "LK_NBLCK"
            nonblocking_mode = getattr(msvcrt, nonblocking_mode_name)
            unlock_mode_name = "LK_UNLCK"
            unlock_mode = getattr(msvcrt, unlock_mode_name)
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            while True:
                try:
                    lock_file.seek(0)
                    locking(lock_file.fileno(), nonblocking_mode, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise DownloadError(
                            "acquisition_lock_timeout",
                            "Timed out waiting for another download "
                            "of this acquisition.",
                        ) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                lock_file.seek(0)
                locking(lock_file.fileno(), unlock_mode, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise DownloadError(
                            "acquisition_lock_timeout",
                            "Timed out waiting for another download "
                            "of this acquisition.",
                        ) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
