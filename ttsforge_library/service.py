"""UI-independent catalogue, provider, and acquisition services."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from ttsforge_library.config import LibraryConfig, load_config
from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.downloads import DownloadManager, DownloadRecord
from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    Contributor,
    LanguageTag,
    RightsStatus,
)
from ttsforge_library.providers.base import CatalogueProvider, ProviderError
from ttsforge_library.providers.gutenberg import GutenbergProvider
from ttsforge_library.providers.opds import OPDSProvider, OPDSVersion
from ttsforge_library.providers.standardebooks import StandardEbooksProvider
from ttsforge_library.search import CatalogueSearch, SearchPage, SearchRequest
from ttsforge_library.sync import (
    CatalogueSyncError,
    CatalogueSynchronizer,
    ProgressCallback,
    SyncProgress,
    SyncResult,
    SyncSnapshot,
)

_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_BUILTIN_NAMES = {
    "gutenberg": "Project Gutenberg",
    "standardebooks": "Standard Ebooks",
}


@dataclass(frozen=True, slots=True)
class CatalogueStatus:
    initialized: bool
    book_count: int


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    provider_id: str
    display_name: str
    base_url: str | None
    enabled: bool
    kind: str
    sync_status: str
    last_synced_at: str | None
    version: str | None = None
    allow_http: bool = False


class LibraryService:
    """Use providers and the offline catalogue without a CLI dependency."""

    def __init__(
        self,
        config: LibraryConfig,
        *,
        database: CatalogueDatabase | None = None,
        providers: Mapping[str, CatalogueProvider] | None = None,
    ) -> None:
        self.config = config
        self.database = database or CatalogueDatabase(config.storage.catalogue_path)
        self.database.migrate()
        self.searcher = CatalogueSearch(self.database)
        self.synchronizer = CatalogueSynchronizer(self.database)
        self.providers = (
            dict(providers) if providers is not None else self._build_providers()
        )

    @classmethod
    def from_config(
        cls,
        config_path: Path | None = None,
        *,
        ebook_dir: Path | None = None,
    ) -> LibraryService:
        overrides = (
            {"storage": {"ebook_dir": str(ebook_dir)}}
            if ebook_dir is not None
            else None
        )
        return cls(load_config(config_path, overrides=overrides))

    def __enter__(self) -> LibraryService:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        for provider in self.providers.values():
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    def _build_providers(self) -> dict[str, CatalogueProvider]:
        statuses = {status.provider_id: status for status in self.provider_statuses()}
        providers: dict[str, CatalogueProvider] = {}
        for provider_id, provider_config in self.config.providers.items():
            status = statuses.get(provider_id)
            enabled = status.enabled if status is not None else provider_config.enabled
            if not enabled:
                continue
            if provider_id == "gutenberg":
                providers[provider_id] = GutenbergProvider(
                    timeout_seconds=self.config.network.timeout_seconds
                )
            elif provider_id == "standardebooks":
                providers[provider_id] = StandardEbooksProvider(
                    timeout_seconds=self.config.network.timeout_seconds
                )

        for status in statuses.values():
            if status.kind != "opds" or not status.enabled or status.base_url is None:
                continue
            providers[status.provider_id] = OPDSProvider(
                status.base_url,
                provider_id=status.provider_id,
                display_name=status.display_name,
                version=OPDSVersion(status.version or OPDSVersion.V2_0.value),
                allow_local_http=status.allow_http,
                timeout_seconds=self.config.network.timeout_seconds,
            )
        return providers

    def provider_statuses(self) -> tuple[ProviderStatus, ...]:
        statuses: dict[str, ProviderStatus] = {
            provider_id: ProviderStatus(
                provider_id=provider_id,
                display_name=_BUILTIN_NAMES.get(provider_id, provider_id),
                base_url=None,
                enabled=provider_config.enabled,
                kind="builtin",
                sync_status="never",
                last_synced_at=None,
            )
            for provider_id, provider_config in self.config.providers.items()
        }
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT provider_id, display_name, base_url, enabled, sync_status,
                          last_synced_at, metadata_json
                   FROM providers ORDER BY provider_id"""
            ).fetchall()
        for row in rows:
            metadata = _json_object(row["metadata_json"])
            version = metadata.get("opds_version")
            kind = "opds" if version in {"1.2", "2.0"} else "builtin"
            statuses[row["provider_id"]] = ProviderStatus(
                provider_id=row["provider_id"],
                display_name=row["display_name"],
                base_url=row["base_url"],
                enabled=bool(row["enabled"]),
                kind=kind,
                sync_status=row["sync_status"],
                last_synced_at=row["last_synced_at"],
                version=cast(str | None, version),
                allow_http=metadata.get("allow_http") is True,
            )
        return tuple(statuses[key] for key in sorted(statuses))

    def add_opds_provider(
        self,
        url: str,
        *,
        version: OPDSVersion,
        provider_id: str | None = None,
        display_name: str | None = None,
        allow_http: bool = False,
    ) -> ProviderStatus:
        parsed = urlsplit(url)
        if provider_id is None:
            hostname = (parsed.hostname or "catalog").casefold().removeprefix("www.")
            slug = re.sub(r"[^a-z0-9]+", "-", hostname).strip("-")
            provider_id = f"opds-{slug}"[:64].rstrip("-")
        if not _PROVIDER_ID.fullmatch(provider_id):
            raise ValueError(
                "Provider ID must use lowercase letters, digits, dot, _ or -."
            )
        if provider_id in _BUILTIN_NAMES:
            raise ValueError(f"Provider ID {provider_id!r} is reserved.")
        provider = OPDSProvider(
            url,
            provider_id=provider_id,
            display_name=display_name or provider_id,
            version=version,
            allow_local_http=allow_http,
            timeout_seconds=self.config.network.timeout_seconds,
        )
        provider.close()
        metadata = json.dumps(
            {"opds_version": version.value, "allow_http": allow_http},
            sort_keys=True,
            separators=(",", ":"),
        )
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO providers(
                       provider_id, display_name, base_url, enabled, sync_status,
                       metadata_json
                   ) VALUES (?, ?, ?, 1, 'never', ?)
                   ON CONFLICT(provider_id) DO UPDATE SET
                       display_name = excluded.display_name,
                       base_url = excluded.base_url,
                       enabled = 1,
                       metadata_json = excluded.metadata_json""",
                (provider_id, display_name or provider_id, url, metadata),
            )
        return next(
            status
            for status in self.provider_statuses()
            if status.provider_id == provider_id
        )

    def set_provider_enabled(self, provider_id: str, enabled: bool) -> bool:
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean.")
        status = next(
            (
                item
                for item in self.provider_statuses()
                if item.provider_id == provider_id
            ),
            None,
        )
        if status is None:
            return False
        if (
            enabled
            and status.kind == "builtin"
            and provider_id not in _BUILTIN_NAMES
            and provider_id not in self.providers
        ):
            raise ValueError(
                f"Provider {provider_id!r} cannot be managed by this library."
            )
        if enabled and status.kind == "opds" and status.base_url is None:
            raise ValueError(f"Provider {provider_id!r} has no configured OPDS URL.")
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO providers(
                       provider_id, display_name, base_url, enabled, sync_status
                   ) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(provider_id) DO UPDATE SET enabled = excluded.enabled""",
                (
                    status.provider_id,
                    status.display_name,
                    status.base_url,
                    int(enabled),
                    status.sync_status,
                ),
            )
        provider = self.providers.pop(provider_id, None)
        if provider is not None:
            close = getattr(provider, "close", None)
            if callable(close):
                close()
        if enabled:
            if provider_id == "gutenberg":
                self.providers[provider_id] = GutenbergProvider(
                    timeout_seconds=self.config.network.timeout_seconds
                )
            elif provider_id == "standardebooks":
                self.providers[provider_id] = StandardEbooksProvider(
                    timeout_seconds=self.config.network.timeout_seconds
                )
            elif status.kind == "opds" and status.base_url is not None:
                self.providers[provider_id] = OPDSProvider(
                    status.base_url,
                    provider_id=provider_id,
                    display_name=status.display_name,
                    version=OPDSVersion(status.version or OPDSVersion.V2_0.value),
                    allow_local_http=status.allow_http,
                    timeout_seconds=self.config.network.timeout_seconds,
                )
            else:
                raise ValueError(f"Provider {provider_id!r} cannot be enabled.")
        return True

    def remove_provider(self, provider_id: str) -> bool:
        return self.set_provider_enabled(provider_id, False)

    def sync_provider(
        self,
        provider_id: str,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
    ) -> SyncResult:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ValueError(f"Provider {provider_id!r} is not enabled or configured.")
        etag: str | None = None
        last_modified: str | None = None
        if not force:
            with self.database.connection() as connection:
                row = connection.execute(
                    "SELECT etag, last_modified FROM providers WHERE provider_id = ?",
                    (provider_id,),
                ).fetchone()
            if row is not None:
                etag = row["etag"]
                last_modified = row["last_modified"]
        if progress:
            progress(SyncProgress(provider_id, "fetching"))
        try:
            if isinstance(provider, GutenbergProvider):
                snapshot = provider.fetch_catalogue(
                    etag=etag, last_modified=last_modified, progress=progress
                )
            else:
                snapshot = provider.fetch_catalogue(
                    etag=etag, last_modified=last_modified
                )
        except ProviderError as exc:
            if progress:
                progress(SyncProgress(provider_id, "failed"))
            self.synchronizer.record_failure(
                provider.provider_id,
                provider.display_name,
                error_code=exc.error_code,
                safe_diagnostic=exc.safe_diagnostic,
            )
            raise
        try:
            return self.synchronizer.publish(snapshot, progress=progress)
        except CatalogueSyncError:
            if progress:
                progress(SyncProgress(provider_id, "failed"))
            raise

    def sync_providers(
        self,
        provider_id: str | None = None,
        *,
        force: bool = False,
        progress: ProgressCallback | None = None,
    ) -> tuple[SyncResult, ...]:
        selected = (provider_id,) if provider_id is not None else tuple(self.providers)
        if not selected:
            raise ValueError("No enabled providers are configured.")
        results: list[SyncResult] = []
        failures: list[ProviderError] = []
        for current_id in selected:
            try:
                results.append(
                    self.sync_provider(current_id, force=force, progress=progress)
                )
            except ProviderError as exc:
                failures.append(exc)
        if failures:
            raise ProviderSyncFailures(tuple(results), tuple(failures))
        return tuple(results)

    def search(self, request: SearchRequest) -> SearchPage:
        return self.searcher.search(request)

    def catalogue_status(self) -> CatalogueStatus:
        """Report visible books and provider-sync initialization state."""
        with self.database.connection() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS book_count,
                          EXISTS(
                              SELECT 1 FROM sync_runs
                              WHERE status IN ('success', 'partial')
                          ) AS has_successful_sync
                   FROM books WHERE in_catalogue = 1"""
            ).fetchone()
        book_count = int(row["book_count"])
        initialized = book_count > 0 or bool(row["has_successful_sync"])
        return CatalogueStatus(initialized=initialized, book_count=book_count)

    def get_book(self, book_id: str) -> BookRecord:
        provider_id, separator, external_id = book_id.partition(":")
        if not separator or not provider_id or not external_id:
            raise ValueError(
                "Book ID must be provider-qualified, for example gutenberg:42."
            )
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM books WHERE book_id = ?", (book_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Book {book_id!r} is not in the local catalogue.")
            language_rows = connection.execute(
                """SELECT raw_tag, normalized_tag FROM book_languages
                   WHERE book_id = ? ORDER BY position""",
                (book_id,),
            ).fetchall()
            contributor_rows = connection.execute(
                """SELECT c.name, c.role, c.birth_date, c.death_date
                   FROM book_contributors AS bc
                   JOIN contributors AS c ON c.contributor_id = bc.contributor_id
                   WHERE bc.book_id = ? ORDER BY bc.position""",
                (book_id,),
            ).fetchall()
            acquisition_rows = connection.execute(
                """SELECT variant_id, url, media_type, format, size_bytes,
                          checksum_algorithm, checksum, is_free, drm_free
                   FROM acquisitions WHERE book_id = ? ORDER BY variant_id""",
                (book_id,),
            ).fetchall()
        return BookRecord(
            provider_id=row["provider_id"],
            external_id=row["external_id"],
            title=row["title"],
            subtitle=row["subtitle"],
            contributors=tuple(
                Contributor(
                    name=item["name"],
                    role=item["role"],
                    birth_date=item["birth_date"],
                    death_date=item["death_date"],
                )
                for item in contributor_rows
            ),
            languages=tuple(
                LanguageTag(raw=item["raw_tag"], normalized=item["normalized_tag"])
                for item in language_rows
            ),
            subjects=tuple(_json_strings(row["subjects_json"])),
            description=row["description"],
            publication_date=row["publication_date"],
            edition_date=row["edition_date"],
            source_url=row["source_url"],
            cover_url=row["cover_url"],
            rights_statement=row["rights_statement"],
            rights_jurisdiction=row["rights_jurisdiction"],
            rights_status=RightsStatus(row["rights_status"]),
            provider_popularity=row["provider_popularity"],
            acquisitions=tuple(
                AcquisitionVariant(
                    variant_id=item["variant_id"],
                    url=item["url"],
                    media_type=item["media_type"],
                    format=item["format"],
                    size_bytes=item["size_bytes"],
                    checksum_algorithm=item["checksum_algorithm"],
                    checksum=item["checksum"],
                    is_free=_optional_bool(item["is_free"]),
                    drm_free=_optional_bool(item["drm_free"]),
                )
                for item in acquisition_rows
            ),
            provider_updated_at=_parse_timestamp(row["provider_updated_at"]),
            last_seen_at=_parse_timestamp(row["last_seen_at"]),
            provider_metadata=_json_object(row["provider_metadata_json"]),
        )

    def book_for_acquisition(self, book_id: str) -> BookRecord:
        book = self.get_book(book_id)
        if book.acquisitions:
            return book
        provider = self.providers.get(book.provider_id)
        if provider is None:
            raise ValueError(
                f"Provider {book.provider_id!r} is unavailable for acquisition lookup."
            )
        book = provider.get_book(book.external_id)
        self.synchronizer.publish(
            SyncSnapshot(
                provider_id=book.provider_id,
                display_name=provider.display_name,
                records=(book,),
                is_complete=False,
            )
        )
        return book

    def download_book(
        self,
        book_id: str,
        *,
        variant_id: str | None = None,
        acknowledge_unknown_rights: bool = False,
    ) -> DownloadRecord:
        book = self.book_for_acquisition(book_id)
        acquisition: AcquisitionVariant | None
        if variant_id is None:
            eligible = [variant for variant in book.acquisitions if variant.convertible]
            if len(eligible) != 1:
                raise ValueError(
                    "Choose one free, DRM-free EPUB acquisition with --variant."
                )
            acquisition = eligible[0]
        else:
            acquisition = next(
                (item for item in book.acquisitions if item.variant_id == variant_id),
                None,
            )
            if acquisition is None:
                raise ValueError(f"Acquisition variant {variant_id!r} was not found.")
        provider_status = next(
            (
                item
                for item in self.provider_statuses()
                if item.provider_id == book.provider_id
            ),
            None,
        )
        manager = DownloadManager(
            self.database,
            self.config.storage,
            self.config.network,
            allow_local_http=(
                provider_status.allow_http if provider_status is not None else False
            ),
        )
        with manager:
            return manager.download(
                book,
                acquisition,
                acknowledge_unknown_rights=acknowledge_unknown_rights,
            )

    def downloaded_books(self) -> tuple[dict[str, object], ...]:
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT d.acquisition_id, d.source_sha256, d.local_path, d.size_bytes,
                          d.rights_acknowledged_at, d.downloaded_at, d.status,
                          b.book_id, b.title, b.provider_id
                   FROM downloads AS d
                   JOIN acquisitions AS a ON a.variant_key = d.variant_key
                   JOIN books AS b ON b.book_id = a.book_id
                   ORDER BY d.downloaded_at DESC, b.title COLLATE NOCASE"""
            ).fetchall()
        return tuple(dict(row) for row in rows)

    def downloads_for_book(self, book_id: str) -> tuple[dict[str, object], ...]:
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT d.acquisition_id, d.source_sha256, d.local_path, d.size_bytes,
                          d.rights_acknowledged_at, d.downloaded_at, d.status,
                          a.variant_id
                   FROM downloads AS d
                   JOIN acquisitions AS a ON a.variant_key = d.variant_key
                   WHERE a.book_id = ? ORDER BY d.downloaded_at DESC""",
                (book_id,),
            ).fetchall()
        return tuple(dict(row) for row in rows)

    def audiobooks(self, book_id: str | None = None) -> tuple[dict[str, object], ...]:
        query = """SELECT e.provisional_request_id, e.resolved_edition_id, e.status,
                          e.project_path, e.output_path, e.output_sha256, e.created_at,
                          e.updated_at, e.language, e.engine_id, e.model_id, e.voice_id,
                          b.book_id, b.title
                   FROM editions AS e
                   JOIN downloads AS d ON d.acquisition_id = e.acquisition_id
                   JOIN acquisitions AS a ON a.variant_key = d.variant_key
                   JOIN books AS b ON b.book_id = a.book_id"""
        parameters: tuple[object, ...] = ()
        if book_id is not None:
            query += " WHERE b.book_id = ?"
            parameters = (book_id,)
        query += " ORDER BY e.created_at DESC, b.title COLLATE NOCASE"
        with self.database.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return tuple(dict(row) for row in rows)

    def convert_download(
        self,
        acquisition_id: str,
        *,
        language: str,
        engine_id: str,
        target_id: str,
        voice_id: str,
        speech_profile: Path | None = None,
        chapters: str | None = None,
        bitrate: str | None = None,
        pause_timing: Literal["fixed", "natural", "engaging"] | None = None,
    ) -> dict[str, object]:
        from ttsforge_library.conversion import (
            AudiobookConversionService,
            ConversionOptions,
        )

        return AudiobookConversionService(self.database, self.config.storage).convert(
            ConversionOptions(
                acquisition_id=acquisition_id,
                language=language,
                engine_id=engine_id,
                target_id=target_id,
                voice_id=voice_id,
                speech_profile=speech_profile,
                chapters=chapters,
                bitrate=bitrate,
                pause_timing=pause_timing,
            )
        )

    def settings(self) -> dict[str, object]:
        return {
            "schema_version": self.config.schema_version,
            "storage": {
                "root_dir": str(self.config.storage.root_dir),
                "ebook_dir": str(self.config.storage.ebook_dir),
                "audiobook_dir": str(self.config.storage.audiobook_dir),
                "project_dir": str(self.config.storage.project_dir),
                "cover_cache_dir": str(self.config.storage.cover_cache_dir),
                "catalogue_path": str(self.config.storage.catalogue_path),
            },
            "network": {
                "timeout_seconds": self.config.network.timeout_seconds,
                "max_download_mib": self.config.network.max_download_mib,
                "max_archive_expansion_mib": (
                    self.config.network.max_archive_expansion_mib
                ),
                "max_retries": self.config.network.max_retries,
            },
            "providers": [
                {
                    "provider_id": status.provider_id,
                    "enabled": status.enabled,
                    "kind": status.kind,
                    "sync_status": status.sync_status,
                }
                for status in self.provider_statuses()
            ],
        }


class ProviderSyncFailures(RuntimeError):
    def __init__(
        self,
        results: tuple[SyncResult, ...],
        failures: tuple[ProviderError, ...],
    ) -> None:
        super().__init__("One or more providers failed to synchronize.")
        self.results = results
        self.failures = failures


def _json_object(value: str) -> dict[str, object]:
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return cast(dict[str, object], parsed)


def _json_strings(value: str) -> list[str]:
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, str)]


def _parse_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _optional_bool(value: int | None) -> bool | None:
    return None if value is None else bool(value)
