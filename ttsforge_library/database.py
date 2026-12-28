"""SQLite catalogue storage and transactional schema migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class DatabaseMigrationError(RuntimeError):
    """Raised when the on-disk catalogue schema cannot be migrated safely."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    statements: tuple[str, ...]


MIGRATIONS = (
    Migration(
        version=1,
        statements=(
            """CREATE TABLE providers (
                provider_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                base_url TEXT,
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                etag TEXT,
                last_modified TEXT,
                last_synced_at TEXT,
                sync_status TEXT NOT NULL DEFAULT 'never'
                    CHECK (sync_status IN (
                        'never', 'running', 'success', 'partial', 'failed'
                    )),
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )""",
            """CREATE TABLE books (
                book_id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL REFERENCES providers(provider_id)
                    ON UPDATE CASCADE ON DELETE RESTRICT,
                external_id TEXT NOT NULL,
                title TEXT NOT NULL,
                subtitle TEXT,
                description TEXT,
                publication_date TEXT,
                edition_date TEXT,
                source_url TEXT,
                cover_url TEXT,
                rights_statement TEXT,
                rights_jurisdiction TEXT,
                rights_status TEXT NOT NULL DEFAULT 'unknown'
                    CHECK (rights_status IN (
                        'unknown', 'public_domain', 'open_license', 'restricted',
                        'drm_protected'
                    )),
                provider_popularity REAL CHECK (
                    provider_popularity IS NULL OR provider_popularity >= 0
                ),
                subjects_json TEXT NOT NULL DEFAULT '[]',
                provider_updated_at TEXT,
                last_seen_at TEXT,
                provider_metadata_json TEXT NOT NULL DEFAULT '{}',
                in_catalogue INTEGER NOT NULL DEFAULT 1 CHECK (in_catalogue IN (0, 1)),
                UNIQUE (provider_id, external_id)
            )""",
            """CREATE TABLE book_languages (
                book_id TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                position INTEGER NOT NULL CHECK (position >= 0),
                raw_tag TEXT NOT NULL,
                normalized_tag TEXT,
                PRIMARY KEY (book_id, position)
            )""",
            """CREATE TABLE contributors (
                contributor_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                role TEXT NOT NULL,
                birth_date TEXT,
                death_date TEXT
            )""",
            """CREATE TABLE book_contributors (
                book_id TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                position INTEGER NOT NULL CHECK (position >= 0),
                contributor_id INTEGER NOT NULL REFERENCES contributors(contributor_id)
                    ON DELETE RESTRICT,
                PRIMARY KEY (book_id, position)
            )""",
            """CREATE TABLE acquisitions (
                variant_key TEXT PRIMARY KEY,
                book_id TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                variant_id TEXT NOT NULL,
                url TEXT NOT NULL,
                media_type TEXT NOT NULL,
                format TEXT NOT NULL,
                size_bytes INTEGER CHECK (size_bytes IS NULL OR size_bytes >= 0),
                checksum_algorithm TEXT,
                checksum TEXT,
                is_free INTEGER CHECK (is_free IS NULL OR is_free IN (0, 1)),
                drm_free INTEGER CHECK (drm_free IS NULL OR drm_free IN (0, 1)),
                in_catalogue INTEGER NOT NULL DEFAULT 1 CHECK (in_catalogue IN (0, 1)),
                UNIQUE (book_id, variant_id)
            )""",
            """CREATE TABLE sync_runs (
                sync_id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL REFERENCES providers(provider_id)
                    ON DELETE RESTRICT,
                status TEXT NOT NULL CHECK (
                    status IN ('running', 'success', 'partial', 'failed')
                ),
                started_at TEXT NOT NULL,
                finished_at TEXT,
                records_seen INTEGER NOT NULL DEFAULT 0 CHECK (records_seen >= 0),
                records_published INTEGER NOT NULL DEFAULT 0
                    CHECK (records_published >= 0),
                etag TEXT,
                last_modified TEXT,
                error_code TEXT,
                safe_diagnostic TEXT
            )""",
            """CREATE TABLE downloads (
                acquisition_id TEXT PRIMARY KEY,
                variant_key TEXT NOT NULL REFERENCES acquisitions(variant_key)
                    ON DELETE RESTRICT,
                source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
                local_path TEXT NOT NULL UNIQUE,
                size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
                rights_acknowledged_at TEXT NOT NULL,
                downloaded_at TEXT NOT NULL,
                provenance_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'downloaded'
                    CHECK (status IN ('downloaded', 'missing', 'corrupt'))
            )""",
            """CREATE TABLE editions (
                provisional_request_id TEXT PRIMARY KEY,
                resolved_edition_id TEXT UNIQUE,
                acquisition_id TEXT NOT NULL REFERENCES downloads(acquisition_id)
                    ON DELETE RESTRICT,
                source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
                core_version TEXT NOT NULL,
                language TEXT NOT NULL,
                engine_id TEXT NOT NULL,
                engine_version TEXT,
                model_id TEXT NOT NULL,
                model_version TEXT,
                voice_id TEXT NOT NULL,
                voice_version TEXT,
                narration_profile_sha256 TEXT,
                speech_replacements_sha256 TEXT,
                chapter_selection_json TEXT NOT NULL DEFAULT '[]',
                pause_configuration_json TEXT NOT NULL DEFAULT '{}',
                render_settings_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'planned'
                    CHECK (status IN (
                        'planned', 'acquiring', 'configuring', 'rendering_exporting',
                        'complete', 'cancelled', 'failed', 'interrupted', 'missing',
                        'uncertain'
                    )),
                project_path TEXT,
                output_path TEXT,
                output_sha256 TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error_code TEXT,
                safe_diagnostic TEXT,
                cleanup_status TEXT
            )""",
            "CREATE INDEX idx_books_provider_title ON books("
            "provider_id, title COLLATE NOCASE, book_id)",
            "CREATE INDEX idx_books_title ON books(title COLLATE NOCASE, book_id)",
            "CREATE INDEX idx_books_catalogue ON books("
            "in_catalogue, provider_id, book_id)",
            "CREATE INDEX idx_book_languages_normalized ON "
            "book_languages(normalized_tag, book_id)",
            "CREATE INDEX idx_contributors_name ON contributors("
            "name COLLATE NOCASE, contributor_id)",
            "CREATE INDEX idx_book_contributors_contributor "
            "ON book_contributors(contributor_id, book_id)",
            "CREATE INDEX idx_acquisitions_book ON acquisitions(book_id, variant_id)",
            "CREATE INDEX idx_sync_runs_provider_started ON "
            "sync_runs(provider_id, started_at DESC)",
            "CREATE INDEX idx_downloads_variant ON "
            "downloads(variant_key, downloaded_at DESC)",
            "CREATE INDEX idx_editions_acquisition_created ON "
            "editions(acquisition_id, created_at DESC)",
        ),
    ),
)


class CatalogueDatabase:
    def __init__(
        self,
        path: str | Path,
        *,
        timeout_seconds: float = 5.0,
        migrations: Sequence[Migration] = MIGRATIONS,
    ) -> None:
        if str(path) == ":memory:":
            raise ValueError("CatalogueDatabase requires a persistent filesystem path.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero.")
        self.path = Path(path)
        self.timeout_seconds = timeout_seconds
        self._migrations = tuple(
            sorted(migrations, key=lambda migration: migration.version)
        )
        if not self._migrations or any(
            migration.version < 1 for migration in self._migrations
        ):
            raise ValueError("Migrations must have positive schema versions.")
        versions = [migration.version for migration in self._migrations]
        if len(versions) != len(set(versions)):
            raise ValueError("Migration versions must be unique.")

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=self.timeout_seconds)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}"
            )
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def migrate(self) -> int:
        current_version = 0
        try:
            with self.connection() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
            with self.transaction(immediate=True) as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at TEXT NOT NULL
                    )"""
                )
                row = connection.execute(
                    "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
                ).fetchone()
                current_version = int(row["version"])
                if current_version > self._migrations[-1].version:
                    raise DatabaseMigrationError(
                        f"Database schema {current_version} is newer than "
                        "this addon supports."
                    )
                for migration in self._migrations:
                    if migration.version <= current_version:
                        continue
                    if migration.version != current_version + 1:
                        raise DatabaseMigrationError(
                            f"Missing database migration {current_version + 1}."
                        )
                    for statement in migration.statements:
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) "
                        "VALUES (?, ?)",
                        (migration.version, _utc_now()),
                    )
                    current_version = migration.version
        except sqlite3.Error as exc:
            raise DatabaseMigrationError(f"Catalogue migration failed: {exc}") from exc
        return current_version

    def ensure_fts5(self) -> bool:
        try:
            with self.transaction(immediate=True) as connection:
                existed = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name = 'books_fts'"
                    ).fetchone()
                    is not None
                )
                connection.execute(
                    """CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
                        book_id UNINDEXED,
                        title,
                        subtitle,
                        description,
                        subjects,
                        authors,
                        tokenize = 'unicode61'
                    )"""
                )
                if not existed:
                    connection.execute(
                        """INSERT INTO books_fts(
                               book_id, title, subtitle, description, subjects, authors
                           )
                           SELECT b.book_id, b.title, COALESCE(b.subtitle, ''),
                                  COALESCE(b.description, ''), b.subjects_json,
                                  COALESCE(group_concat(c.name, ' '), '')
                           FROM books AS b
                           LEFT JOIN book_contributors AS bc ON bc.book_id = b.book_id
                           LEFT JOIN contributors AS c
                               ON c.contributor_id = bc.contributor_id
                           GROUP BY b.book_id"""
                    )
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" in str(exc).lower():
                return False
            raise
        return True


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")
