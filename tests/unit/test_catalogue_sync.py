from __future__ import annotations

import pytest

from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.models import AcquisitionVariant, BookRecord
from ttsforge_library.sync import (
    CatalogueSyncError,
    CatalogueSynchronizer,
    SyncSnapshot,
    acquisition_variant_key,
)


def _database(tmp_path) -> CatalogueDatabase:
    database = CatalogueDatabase(tmp_path / "catalogue.sqlite3")
    database.migrate()
    return database


def _book(
    external_id: str,
    title: str,
    *,
    with_acquisition: bool = False,
) -> BookRecord:
    acquisitions = ()
    if with_acquisition:
        acquisitions = (
            AcquisitionVariant(
                variant_id="epub-no-images",
                url="https://example.test/book.epub",
                media_type="application/epub+zip",
                format="epub",
                is_free=True,
                drm_free=True,
            ),
        )
    return BookRecord(
        provider_id="gutenberg",
        external_id=external_id,
        title=title,
        acquisitions=acquisitions,
    )


def _snapshot(
    records: tuple[BookRecord, ...], *, complete: bool, sync_id: str
) -> SyncSnapshot:
    return SyncSnapshot(
        provider_id="gutenberg",
        display_name="Project Gutenberg",
        base_url="https://www.gutenberg.org/",
        records=records,
        is_complete=complete,
        etag='"catalogue-v1"',
        last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
        sync_id=sync_id,
    )


def test_partial_snapshot_updates_seen_books_without_unlisting_others(tmp_path) -> None:
    database = _database(tmp_path)
    synchronizer = CatalogueSynchronizer(database)
    synchronizer.publish(
        _snapshot(
            (_book("1", "First"), _book("2", "Second")),
            complete=True,
            sync_id="sync-1",
        )
    )

    result = synchronizer.publish(
        _snapshot((_book("2", "Second updated"),), complete=False, sync_id="sync-2")
    )

    assert result.status == "partial"
    with database.connection() as connection:
        rows = connection.execute(
            "SELECT external_id, title, in_catalogue FROM books ORDER BY external_id"
        ).fetchall()
        runs = connection.execute(
            "SELECT status FROM sync_runs ORDER BY sync_id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("1", "First", 1),
        ("2", "Second updated", 1),
    ]
    assert [row["status"] for row in runs] == ["success", "partial"]


def test_complete_snapshot_unlists_removed_book_but_preserves_local_download(
    tmp_path,
) -> None:
    database = _database(tmp_path)
    synchronizer = CatalogueSynchronizer(database)
    synchronizer.publish(
        _snapshot(
            (_book("1342", "A Book", with_acquisition=True),),
            complete=True,
            sync_id="sync-initial",
        )
    )
    variant_key = acquisition_variant_key("gutenberg:1342", "epub-no-images")
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO downloads(
                   acquisition_id, variant_key, source_sha256, local_path,
                   size_bytes, rights_acknowledged_at, downloaded_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "acq-source-1",
                variant_key,
                "a" * 64,
                "/library/gutenberg/1342/source.epub",
                8192,
                "2025-01-01T00:00:00+00:00",
                "2025-01-01T00:00:01+00:00",
            ),
        )

    result = synchronizer.publish(_snapshot((), complete=True, sync_id="sync-removal"))

    assert result.books_unlisted == 1
    with database.connection() as connection:
        book = connection.execute(
            "SELECT in_catalogue FROM books WHERE book_id = 'gutenberg:1342'"
        ).fetchone()
        acquisition = connection.execute(
            "SELECT in_catalogue FROM acquisitions WHERE variant_key = ?",
            (variant_key,),
        ).fetchone()
        download_count = connection.execute(
            "SELECT COUNT(*) FROM downloads"
        ).fetchone()[0]
    assert book["in_catalogue"] == 0
    assert acquisition["in_catalogue"] == 0
    assert download_count == 1


def test_failed_publication_rolls_back_snapshot_and_records_failure(tmp_path) -> None:
    database = _database(tmp_path)
    synchronizer = CatalogueSynchronizer(database)
    synchronizer.publish(
        _snapshot((_book("1", "Existing"),), complete=True, sync_id="sync-ok")
    )
    with database.connection() as connection:
        initial_provider = connection.execute(
            "SELECT last_synced_at, etag FROM providers WHERE provider_id = 'gutenberg'"
        ).fetchone()
    with database.transaction() as connection:
        connection.execute(
            """CREATE TRIGGER reject_bad_book BEFORE INSERT ON books
               WHEN NEW.external_id = 'bad'
               BEGIN SELECT RAISE(ABORT, 'fixture publication failure'); END"""
        )

    with pytest.raises(CatalogueSyncError, match="prior snapshot was retained"):
        synchronizer.publish(
            _snapshot(
                (_book("2", "Would publish"), _book("bad", "Rejected")),
                complete=True,
                sync_id="sync-failed",
            )
        )

    with database.connection() as connection:
        books = connection.execute(
            "SELECT external_id, in_catalogue FROM books ORDER BY external_id"
        ).fetchall()
        provider = connection.execute(
            "SELECT sync_status, last_synced_at, etag "
            "FROM providers WHERE provider_id = ?",
            ("gutenberg",),
        ).fetchone()
        failures = connection.execute(
            "SELECT status, error_code, safe_diagnostic FROM sync_runs "
            "WHERE sync_id = 'sync-failed'"
        ).fetchone()
    assert [tuple(row) for row in books] == [("1", 1)]
    assert provider["sync_status"] == "failed"
    assert provider["last_synced_at"] == initial_provider["last_synced_at"]
    assert provider["etag"] == initial_provider["etag"]
    assert failures["status"] == "failed"
    assert failures["error_code"] == "publication_failed"
    assert "prior snapshot was retained" in failures["safe_diagnostic"]


def test_not_modified_response_does_not_replace_catalogue(tmp_path) -> None:
    database = _database(tmp_path)
    synchronizer = CatalogueSynchronizer(database)
    synchronizer.publish(
        _snapshot((_book("1", "Existing"),), complete=True, sync_id="sync-ok")
    )
    not_modified = SyncSnapshot(
        provider_id="gutenberg",
        display_name="Project Gutenberg",
        records=(),
        is_complete=False,
        not_modified=True,
        sync_id="sync-304",
    )

    events = []
    result = synchronizer.publish(not_modified, progress=events.append)

    assert result.status == "success"
    assert events[0].phase == "publishing"
    assert events[-1].phase == "unchanged"
    with database.connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT status FROM sync_runs WHERE sync_id = 'sync-304'"
            ).fetchone()[0]
            == "success"
        )
        provider = connection.execute(
            "SELECT etag, last_modified FROM providers WHERE provider_id = 'gutenberg'"
        ).fetchone()
    assert provider["etag"] == '"catalogue-v1"'
    assert provider["last_modified"] == "Wed, 01 Jan 2025 00:00:00 GMT"


def test_snapshot_validation_rejects_mixed_provider_ids() -> None:
    other_provider_record = BookRecord(
        provider_id="standardebooks", external_id="example", title="A Book"
    )

    with pytest.raises(ValueError, match="belong to its provider"):
        SyncSnapshot(
            provider_id="gutenberg",
            display_name="Project Gutenberg",
            records=(other_provider_record,),
            is_complete=True,
        )


def test_variant_key_is_provider_qualified_and_deterministic() -> None:
    first = acquisition_variant_key("gutenberg:1342", "epub-no-images")
    same = acquisition_variant_key("gutenberg:1342", "epub-no-images")
    other = acquisition_variant_key("standardebooks:example", "epub-no-images")

    assert first == same
    assert first != other
    assert first.startswith("variant-")


def test_publication_progress_finishes_only_after_commit(tmp_path) -> None:
    database = _database(tmp_path)
    events = []
    visible_book_counts = []

    def report(event) -> None:
        events.append((event.phase, event.completed, event.total))
        if event.phase == "complete":
            with database.connection() as connection:
                visible_book_counts.append(
                    connection.execute("SELECT COUNT(*) FROM books").fetchone()[0]
                )

    result = CatalogueSynchronizer(database).publish(
        _snapshot(
            (_book("1", "One"), _book("2", "Two")),
            complete=True,
            sync_id="sync-progress",
        ),
        progress=report,
    )

    assert result.records_published == 2
    assert events == [
        ("publishing", 0, 2),
        ("publishing", 1, 2),
        ("publishing", 2, 2),
        ("complete", None, None),
    ]
    assert visible_book_counts == [2]


def test_cancelled_publication_rolls_back_without_completion(tmp_path) -> None:
    database = _database(tmp_path)
    events = []

    def cancel_after_first_record(event) -> None:
        events.append(event.phase)
        if event.phase == "publishing" and event.completed == 1:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        CatalogueSynchronizer(database).publish(
            _snapshot(
                (_book("1", "One"), _book("2", "Two")),
                complete=True,
                sync_id="sync-cancelled",
            ),
            progress=cancel_after_first_record,
        )

    with database.connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 0
    assert "complete" not in events
