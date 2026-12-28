from __future__ import annotations

import sqlite3

import pytest

from ttsforge_library.database import (
    CatalogueDatabase,
    DatabaseMigrationError,
    Migration,
)


def _database(tmp_path) -> CatalogueDatabase:
    database = CatalogueDatabase(tmp_path / "catalogue.sqlite3")
    assert database.migrate() == 1
    return database


def test_migration_creates_versioned_schema_and_is_idempotent(tmp_path) -> None:
    database = CatalogueDatabase(tmp_path / "catalogue.sqlite3")

    assert database.migrate() == 1
    assert database.migrate() == 1

    with database.connection() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        versions = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert {
        "providers",
        "books",
        "book_languages",
        "contributors",
        "book_contributors",
        "acquisitions",
        "sync_runs",
        "downloads",
        "editions",
        "schema_migrations",
    } <= tables
    assert [row["version"] for row in versions] == [1]


def test_foreign_keys_are_enabled_on_each_connection(tmp_path) -> None:
    database = _database(tmp_path)

    with database.connection() as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO books(book_id, provider_id, external_id, title)
                   VALUES ('missing:1', 'missing', '1', 'No provider')"""
            )


def test_database_transaction_rolls_back_on_failure(tmp_path) -> None:
    database = _database(tmp_path)

    with pytest.raises(RuntimeError, match="abort"):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO providers(provider_id, display_name) VALUES (?, ?)",
                ("test", "Test Provider"),
            )
            raise RuntimeError("abort")

    with database.connection() as connection:
        assert (
            connection.execute(
                "SELECT provider_id FROM providers WHERE provider_id = 'test'"
            ).fetchone()
            is None
        )


def test_failed_migration_rolls_back_schema_and_prior_statements(tmp_path) -> None:
    database = CatalogueDatabase(
        tmp_path / "catalogue.sqlite3",
        migrations=(
            Migration(
                1,
                (
                    "CREATE TABLE should_rollback (id INTEGER PRIMARY KEY)",
                    "CREATE TAB invalid_sql (id INTEGER)",
                ),
            ),
        ),
    )

    with pytest.raises(DatabaseMigrationError, match="migration failed"):
        database.migrate()

    with database.connection() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert "schema_migrations" not in tables
    assert "should_rollback" not in tables


def test_future_schema_version_is_not_downgraded(tmp_path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (99, 'future')"
        )

    with pytest.raises(DatabaseMigrationError, match="newer than this addon supports"):
        database.migrate()


def test_unlisted_books_keep_local_download_and_edition_records(tmp_path) -> None:
    database = _database(tmp_path)
    source_hash = "a" * 64
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO providers(provider_id, display_name) VALUES (?, ?)",
            ("gutenberg", "Project Gutenberg"),
        )
        connection.execute(
            """INSERT INTO books(book_id, provider_id, external_id, title)
               VALUES (?, ?, ?, ?)""",
            ("gutenberg:1342", "gutenberg", "1342", "A Book"),
        )
        connection.execute(
            """INSERT INTO acquisitions(
                   variant_key, book_id, variant_id, url, media_type, format,
                   is_free, drm_free
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "variant-key",
                "gutenberg:1342",
                "epub-no-images",
                "https://example.test/book.epub",
                "application/epub+zip",
                "epub",
                1,
                1,
            ),
        )
        connection.execute(
            """INSERT INTO downloads(
                   acquisition_id, variant_key, source_sha256, local_path,
                   size_bytes, rights_acknowledged_at, downloaded_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "acq-1",
                "variant-key",
                source_hash,
                "/library/book/source.epub",
                4096,
                "2025-01-01T00:00:00+00:00",
                "2025-01-01T00:00:01+00:00",
            ),
        )
        connection.execute(
            """INSERT INTO editions(
                   provisional_request_id, acquisition_id, source_sha256,
                   core_version, language, engine_id, model_id, voice_id,
                   created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "request-1",
                "acq-1",
                source_hash,
                "2.4.0",
                "en-US",
                "engine",
                "model",
                "voice",
                "2025-01-01T00:00:00+00:00",
                "2025-01-01T00:00:00+00:00",
            ),
        )

    with pytest.raises(sqlite3.IntegrityError):
        with database.transaction() as connection:
            connection.execute("DELETE FROM books WHERE book_id = 'gutenberg:1342'")

    with database.transaction() as connection:
        connection.execute(
            "UPDATE books SET in_catalogue = 0 WHERE book_id = 'gutenberg:1342'"
        )

    with database.connection() as connection:
        assert (
            connection.execute(
                "SELECT in_catalogue FROM books WHERE book_id = 'gutenberg:1342'"
            ).fetchone()[0]
            == 0
        )
        assert connection.execute("SELECT COUNT(*) FROM downloads").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 1


def test_fts5_is_optional(tmp_path) -> None:
    database = _database(tmp_path)

    available = database.ensure_fts5()
    assert isinstance(available, bool)
    if available:
        with database.connection() as connection:
            assert (
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE name = 'books_fts'"
                ).fetchone()
                is not None
            )
