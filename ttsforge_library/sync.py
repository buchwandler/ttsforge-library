"""Transactional publication of validated provider catalogue snapshots."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.models import BookRecord

_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_ERROR_CODE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def acquisition_variant_key(book_id: str, variant_id: str) -> str:
    if not book_id.strip() or not variant_id.strip():
        raise ValueError("Book and acquisition variant IDs must not be empty.")
    value = f"{book_id}\0{variant_id}".encode()
    return "variant-" + hashlib.sha256(value).hexdigest()


@dataclass(frozen=True, slots=True)
class SyncSnapshot:
    provider_id: str
    display_name: str
    records: tuple[BookRecord, ...]
    is_complete: bool
    base_url: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    started_at: datetime = field(default_factory=_now)
    finished_at: datetime = field(default_factory=_now)
    sync_id: str = field(default_factory=lambda: f"sync-{uuid.uuid4().hex}")

    def __post_init__(self) -> None:
        if not _PROVIDER_ID.fullmatch(self.provider_id):
            raise ValueError(f"Invalid provider ID: {self.provider_id!r}.")
        if not self.display_name.strip():
            raise ValueError("Provider display name must not be empty.")
        if type(self.is_complete) is not bool or type(self.not_modified) is not bool:
            raise ValueError("Sync snapshot completion flags must be boolean.")
        if self.not_modified and self.records:
            raise ValueError("A not-modified snapshot must not include records.")
        if self.not_modified and self.is_complete:
            raise ValueError("A not-modified response is not a full snapshot.")
        if any(
            timestamp.tzinfo is None or timestamp.utcoffset() is None
            for timestamp in (self.started_at, self.finished_at)
        ):
            raise ValueError("Sync timestamps must be timezone-aware.")
        if not self.sync_id.strip():
            raise ValueError("Sync ID must not be empty.")
        records = tuple(self.records)
        seen: set[str] = set()
        for record in records:
            if record.provider_id != self.provider_id:
                raise ValueError("All snapshot records must belong to its provider.")
            if record.book_id in seen:
                raise ValueError(
                    f"Duplicate book ID in provider snapshot: {record.book_id}."
                )
            seen.add(record.book_id)
            variant_ids = [
                acquisition.variant_id for acquisition in record.acquisitions
            ]
            if len(variant_ids) != len(set(variant_ids)):
                raise ValueError(f"Duplicate acquisition variant in {record.book_id}.")
        object.__setattr__(self, "records", records)

    @property
    def status(self) -> str:
        if self.not_modified or self.is_complete:
            return "success"
        return "partial"


@dataclass(frozen=True, slots=True)
class SyncResult:
    sync_id: str
    provider_id: str
    status: str
    records_seen: int
    records_published: int
    books_unlisted: int


@dataclass(frozen=True, slots=True)
class SyncProgress:
    provider_id: str
    phase: str
    completed: int | None = None
    total: int | None = None


ProgressCallback = Callable[[SyncProgress], None]


class CatalogueSyncError(RuntimeError):
    """Raised when a validated provider snapshot cannot be published."""


class CatalogueSynchronizer:
    def __init__(self, database: CatalogueDatabase) -> None:
        self.database = database

    def publish(
        self,
        snapshot: SyncSnapshot,
        *,
        progress: ProgressCallback | None = None,
    ) -> SyncResult:
        fts_available = self.database.ensure_fts5()
        record_count = len(snapshot.records)
        if progress:
            progress(
                SyncProgress(
                    snapshot.provider_id,
                    "publishing",
                    completed=0 if record_count else None,
                    total=record_count if record_count else None,
                )
            )
        try:
            with self.database.transaction(immediate=True) as connection:
                finished_at = _timestamp(snapshot.finished_at)
                self._upsert_provider(connection, snapshot, finished_at)
                connection.execute(
                    """INSERT INTO sync_runs(
                           sync_id, provider_id, status, started_at, finished_at,
                           records_seen, records_published, etag, last_modified
                       ) VALUES (?, ?, 'running', ?, NULL, ?, 0, ?, ?)""",
                    (
                        snapshot.sync_id,
                        snapshot.provider_id,
                        _timestamp(snapshot.started_at),
                        record_count,
                        snapshot.etag,
                        snapshot.last_modified,
                    ),
                )
                books_unlisted = 0
                if snapshot.is_complete:
                    books_unlisted = connection.execute(
                        "UPDATE books SET in_catalogue = 0 "
                        "WHERE provider_id = ? AND in_catalogue = 1",
                        (snapshot.provider_id,),
                    ).rowcount
                    connection.execute(
                        """UPDATE acquisitions SET in_catalogue = 0
                           WHERE book_id IN (
                               SELECT book_id FROM books WHERE provider_id = ?
                           )""",
                        (snapshot.provider_id,),
                    )
                for position, record in enumerate(snapshot.records, start=1):
                    self._upsert_book(
                        connection, record, snapshot.finished_at, fts_available
                    )
                    if progress:
                        progress(
                            SyncProgress(
                                snapshot.provider_id,
                                "publishing",
                                completed=position,
                                total=record_count,
                            )
                        )
                connection.execute(
                    """UPDATE sync_runs
                       SET status = ?, finished_at = ?, records_published = ?
                       WHERE sync_id = ?""",
                    (
                        snapshot.status,
                        finished_at,
                        record_count,
                        snapshot.sync_id,
                    ),
                )
                result = SyncResult(
                    sync_id=snapshot.sync_id,
                    provider_id=snapshot.provider_id,
                    status=snapshot.status,
                    records_seen=record_count,
                    records_published=record_count,
                    books_unlisted=books_unlisted,
                )
        except sqlite3.Error as exc:
            self.record_failure(
                snapshot.provider_id,
                snapshot.display_name,
                error_code="publication_failed",
                safe_diagnostic=(
                    "Catalogue publication failed; the prior snapshot was retained."
                ),
                sync_id=snapshot.sync_id,
                started_at=snapshot.started_at,
            )
            raise CatalogueSyncError(
                "Catalogue publication failed; the prior snapshot was retained."
            ) from exc
        if progress:
            progress(
                SyncProgress(
                    snapshot.provider_id,
                    "unchanged" if snapshot.not_modified else "complete",
                )
            )
        return result

    def record_failure(
        self,
        provider_id: str,
        display_name: str,
        *,
        error_code: str,
        safe_diagnostic: str,
        sync_id: str | None = None,
        started_at: datetime | None = None,
    ) -> str:
        if not _PROVIDER_ID.fullmatch(provider_id):
            raise ValueError(f"Invalid provider ID: {provider_id!r}.")
        if not display_name.strip():
            raise ValueError("Provider display name must not be empty.")
        if not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("Sync error code contains unsupported characters.")
        if not safe_diagnostic.strip():
            raise ValueError("Safe sync diagnostic must not be empty.")
        run_id = sync_id or f"sync-{uuid.uuid4().hex}"
        now = _timestamp(_now())
        started = _timestamp(started_at or _now())
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO providers(provider_id, display_name, sync_status)
                   VALUES (?, ?, 'failed')
                   ON CONFLICT(provider_id) DO UPDATE SET
                       display_name = excluded.display_name,
                       sync_status = 'failed'""",
                (provider_id, display_name),
            )
            connection.execute(
                """INSERT INTO sync_runs(
                       sync_id, provider_id, status, started_at, finished_at,
                       error_code, safe_diagnostic
                   ) VALUES (?, ?, 'failed', ?, ?, ?, ?)""",
                (run_id, provider_id, started, now, error_code, safe_diagnostic[:512]),
            )
        return run_id

    @staticmethod
    def _upsert_provider(
        connection: sqlite3.Connection, snapshot: SyncSnapshot, finished_at: str
    ) -> None:
        connection.execute(
            """INSERT INTO providers(
                   provider_id, display_name, base_url, etag, last_modified,
                   last_synced_at, sync_status
               ) VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(provider_id) DO UPDATE SET
                   display_name = excluded.display_name,
                   base_url = COALESCE(excluded.base_url, providers.base_url),
                   etag = CASE WHEN ?
                       THEN COALESCE(excluded.etag, providers.etag)
                       ELSE excluded.etag END,
                   last_modified = CASE WHEN ?
                       THEN COALESCE(excluded.last_modified, providers.last_modified)
                       ELSE excluded.last_modified END,
                   last_synced_at = excluded.last_synced_at,
                   sync_status = excluded.sync_status""",
            (
                snapshot.provider_id,
                snapshot.display_name,
                snapshot.base_url,
                snapshot.etag,
                snapshot.last_modified,
                finished_at,
                snapshot.status,
                snapshot.not_modified,
                snapshot.not_modified,
            ),
        )

    @staticmethod
    def _upsert_book(
        connection: sqlite3.Connection,
        record: BookRecord,
        seen_at: datetime,
        fts_available: bool,
    ) -> None:
        last_seen = seen_at
        connection.execute(
            """INSERT INTO books(
                   book_id, provider_id, external_id, title, subtitle, description,
                   publication_date, edition_date, source_url, cover_url,
                   rights_statement, rights_jurisdiction, rights_status,
                   provider_popularity, subjects_json,
                   provider_updated_at, last_seen_at,
                   provider_metadata_json, in_catalogue
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
               ON CONFLICT(provider_id, external_id) DO UPDATE SET
                   book_id = excluded.book_id,
                   title = excluded.title,
                   subtitle = excluded.subtitle,
                   description = excluded.description,
                   publication_date = excluded.publication_date,
                   edition_date = excluded.edition_date,
                   source_url = excluded.source_url,
                   cover_url = excluded.cover_url,
                   rights_statement = excluded.rights_statement,
                   rights_jurisdiction = excluded.rights_jurisdiction,
                   rights_status = excluded.rights_status,
                   provider_popularity = excluded.provider_popularity,
                   subjects_json = excluded.subjects_json,
                   provider_updated_at = excluded.provider_updated_at,
                   last_seen_at = excluded.last_seen_at,
                   provider_metadata_json = excluded.provider_metadata_json,
                   in_catalogue = 1""",
            (
                record.book_id,
                record.provider_id,
                record.external_id,
                record.title,
                record.subtitle,
                record.description,
                record.publication_date,
                record.edition_date,
                record.source_url,
                record.cover_url,
                record.rights_statement,
                record.rights_jurisdiction,
                record.rights_status.value,
                record.provider_popularity,
                _json_dump(list(record.subjects)),
                _timestamp(record.provider_updated_at)
                if record.provider_updated_at is not None
                else None,
                _timestamp(last_seen),
                _json_dump(record.provider_metadata),
            ),
        )
        connection.execute(
            "DELETE FROM book_languages WHERE book_id = ?", (record.book_id,)
        )
        for position, language in enumerate(record.languages):
            connection.execute(
                """INSERT INTO book_languages(
                       book_id, position, raw_tag, normalized_tag
                   ) VALUES (?, ?, ?, ?)""",
                (record.book_id, position, language.raw, language.normalized),
            )
        old_contributor_ids = connection.execute(
            "SELECT contributor_id FROM book_contributors WHERE book_id = ?",
            (record.book_id,),
        ).fetchall()
        connection.execute(
            "DELETE FROM book_contributors WHERE book_id = ?", (record.book_id,)
        )
        for position, contributor in enumerate(record.contributors):
            cursor = connection.execute(
                """INSERT INTO contributors(name, role, birth_date, death_date)
                   VALUES (?, ?, ?, ?)""",
                (
                    contributor.name,
                    contributor.role,
                    contributor.birth_date,
                    contributor.death_date,
                ),
            )
            connection.execute(
                """INSERT INTO book_contributors(book_id, position, contributor_id)
                   VALUES (?, ?, ?)""",
                (record.book_id, position, cursor.lastrowid),
            )
        for old_contributor in old_contributor_ids:
            connection.execute(
                """DELETE FROM contributors WHERE contributor_id = ?
                   AND NOT EXISTS (
                       SELECT 1 FROM book_contributors
                       WHERE contributor_id = ?
                   )""",
                (old_contributor["contributor_id"], old_contributor["contributor_id"]),
            )
        for acquisition in record.acquisitions:
            key = acquisition_variant_key(record.book_id, acquisition.variant_id)
            connection.execute(
                """INSERT INTO acquisitions(
                       variant_key, book_id, variant_id, url, media_type, format,
                       size_bytes, checksum_algorithm, checksum, is_free, drm_free,
                       in_catalogue
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                   ON CONFLICT(book_id, variant_id) DO UPDATE SET
                       variant_key = excluded.variant_key,
                       url = excluded.url,
                       media_type = excluded.media_type,
                       format = excluded.format,
                       size_bytes = excluded.size_bytes,
                       checksum_algorithm = excluded.checksum_algorithm,
                       checksum = excluded.checksum,
                       is_free = excluded.is_free,
                       drm_free = excluded.drm_free,
                       in_catalogue = 1""",
                (
                    key,
                    record.book_id,
                    acquisition.variant_id,
                    acquisition.url,
                    acquisition.media_type,
                    acquisition.format,
                    acquisition.size_bytes,
                    acquisition.checksum_algorithm,
                    acquisition.checksum,
                    _bool_or_none(acquisition.is_free),
                    _bool_or_none(acquisition.drm_free),
                ),
            )
        if fts_available:
            connection.execute(
                "DELETE FROM books_fts WHERE book_id = ?", (record.book_id,)
            )
            connection.execute(
                """INSERT INTO books_fts(
                       book_id, title, subtitle, description, subjects, authors
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    record.book_id,
                    record.title,
                    record.subtitle or "",
                    record.description or "",
                    " ".join(record.subjects),
                    " ".join(contributor.name for contributor in record.contributors),
                ),
            )


def _bool_or_none(value: bool | None) -> int | None:
    if value is None:
        return None
    return int(value)


def _json_dump(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
