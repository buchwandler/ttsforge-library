from __future__ import annotations

import pytest

from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.models import BookRecord, Contributor, LanguageTag
from ttsforge_library.search import (
    CatalogueSearch,
    SearchRequest,
    build_fts_query,
)
from ttsforge_library.sync import CatalogueSynchronizer, SyncSnapshot


def _database(tmp_path) -> CatalogueDatabase:
    database = CatalogueDatabase(tmp_path / "catalogue.sqlite3")
    database.migrate()
    return database


def _publish(
    database: CatalogueDatabase,
    provider_id: str,
    records: tuple[BookRecord, ...],
    *,
    sync_id: str,
) -> None:
    CatalogueSynchronizer(database).publish(
        SyncSnapshot(
            provider_id=provider_id,
            display_name=provider_id.title(),
            records=records,
            is_complete=True,
            sync_id=sync_id,
        )
    )


def _book(
    provider_id: str,
    external_id: str,
    title: str,
    *,
    author: str = "",
    language: str = "en-US",
    subjects: tuple[str, ...] = (),
    provider_popularity: float | None = None,
) -> BookRecord:
    contributors = (Contributor(author),) if author else ()
    return BookRecord(
        provider_id=provider_id,
        external_id=external_id,
        title=title,
        contributors=contributors,
        languages=(LanguageTag.from_raw(language),),
        subjects=subjects,
        provider_popularity=provider_popularity,
    )


def test_fts_searches_title_author_and_subjects(tmp_path) -> None:
    database = _database(tmp_path)
    _publish(
        database,
        "gutenberg",
        (
            _book(
                "gutenberg",
                "1342",
                "Pride and Prejudice",
                author="Jane Austen",
                subjects=("Romance novels",),
            ),
            _book("gutenberg", "2701", "Moby Dick", author="Herman Melville"),
        ),
        sync_id="sync-search",
    )
    search = CatalogueSearch(database)

    author_results = search.search(SearchRequest(query="Jane Austen"))
    subject_results = search.search(SearchRequest(query="romance"))

    assert author_results.engine == "fts5"
    assert [hit.book_id for hit in author_results.items] == ["gutenberg:1342"]
    assert [hit.book_id for hit in subject_results.items] == ["gutenberg:1342"]
    assert author_results.items[0].authors == ("Jane Austen",)
    assert author_results.items[0].languages == ("en-US",)


def test_fts_creation_indexes_existing_catalogue_rows(tmp_path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO providers(provider_id, display_name) VALUES (?, ?)",
            ("gutenberg", "Project Gutenberg"),
        )
        connection.execute(
            """INSERT INTO books(book_id, provider_id, external_id, title)
               VALUES (?, ?, ?, ?)""",
            ("gutenberg:9", "gutenberg", "9", "Legacy Index"),
        )
        contributor_id = connection.execute(
            "INSERT INTO contributors(name, role) VALUES (?, ?)",
            ("Mira Author", "author"),
        ).lastrowid
        connection.execute(
            "INSERT INTO book_contributors(book_id, position, contributor_id) "
            "VALUES (?, ?, ?)",
            ("gutenberg:9", 0, contributor_id),
        )

    page = CatalogueSearch(database).search(SearchRequest(query="Mira"))

    assert page.engine == "fts5"
    assert [hit.book_id for hit in page.items] == ["gutenberg:9"]
    assert page.items[0].authors == ("Mira Author",)


def test_fts_query_quotes_terms_instead_of_accepting_operators() -> None:
    assert build_fts_query('title:book OR * "quoted"') == (
        '"title" AND "book" AND "OR" AND "quoted"'
    )


def test_filtering_and_stable_bounded_pagination(tmp_path) -> None:
    database = _database(tmp_path)
    _publish(
        database,
        "gutenberg",
        (
            _book("gutenberg", "1", "Alpha Book", language="en-US"),
            _book("gutenberg", "2", "Beta Book", language="fr"),
            _book("gutenberg", "3", "Gamma Book", language="en-US"),
        ),
        sync_id="sync-gutenberg",
    )
    _publish(
        database,
        "standardebooks",
        (_book("standardebooks", "alpha", "Another Book", language="en-US"),),
        sync_id="sync-standardebooks",
    )
    search = CatalogueSearch(database)

    first = search.search(
        SearchRequest(
            provider_id="gutenberg", language="EN_us", sort_by="title", limit=2
        )
    )
    second = search.search(
        SearchRequest(
            provider_id="gutenberg",
            language="en-US",
            sort_by="title",
            limit=2,
            offset=2,
        )
    )

    assert first.total == 2
    assert [hit.title for hit in first.items] == ["Alpha Book", "Gamma Book"]
    assert first.has_more is False
    assert second.items == ()
    assert second.total == 2
    assert second.has_more is False

    page = search.search(SearchRequest(sort_by="title", limit=2, offset=1))
    assert page.engine == "browse"
    assert page.total == 4
    assert [hit.title for hit in page.items] == ["Another Book", "Beta Book"]
    assert page.has_more


def test_provider_popularity_sort_keeps_unknown_values_last(tmp_path) -> None:
    database = _database(tmp_path)
    _publish(
        database,
        "gutenberg",
        (
            _book("gutenberg", "1", "Popular", provider_popularity=25),
            _book("gutenberg", "2", "Less popular", provider_popularity=5),
            _book("gutenberg", "3", "Unreported"),
        ),
        sync_id="sync-popularity",
    )

    page = CatalogueSearch(database).search(SearchRequest(sort_by="popularity"))

    assert [hit.title for hit in page.items] == [
        "Popular",
        "Less popular",
        "Unreported",
    ]
    assert [hit.provider_popularity for hit in page.items] == [25.0, 5.0, None]


def test_like_fallback_escapes_wildcards_and_uses_same_filters(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path)
    _publish(
        database,
        "gutenberg",
        (
            _book("gutenberg", "1", "100% Example", language="en-US"),
            _book("gutenberg", "2", "Book_one", language="fr"),
        ),
        sync_id="sync-fallback",
    )
    monkeypatch.setattr(database, "ensure_fts5", lambda: False)
    search = CatalogueSearch(database)

    percent = search.search(SearchRequest(query="%", provider_id="gutenberg"))
    underscore = search.search(SearchRequest(query="_", language="fr"))

    assert percent.engine == "like"
    assert [hit.title for hit in percent.items] == ["100% Example"]
    assert [hit.title for hit in underscore.items] == ["Book_one"]


def test_unlisted_books_are_hidden_from_offline_search(tmp_path) -> None:
    database = _database(tmp_path)
    synchronizer = CatalogueSynchronizer(database)
    synchronizer.publish(
        SyncSnapshot(
            provider_id="gutenberg",
            display_name="Project Gutenberg",
            records=(_book("gutenberg", "1", "Old Book"),),
            is_complete=True,
            sync_id="sync-old",
        )
    )
    synchronizer.publish(
        SyncSnapshot(
            provider_id="gutenberg",
            display_name="Project Gutenberg",
            records=(),
            is_complete=True,
            sync_id="sync-new",
        )
    )

    page = CatalogueSearch(database).search(SearchRequest(query="Old"))

    assert page.total == 0
    assert page.items == ()


@pytest.mark.parametrize(
    "options",
    [
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
        {"offset": 1_000_001},
        {"provider_id": "invalid provider"},
        {"language": "not a language!"},
        {"query": "x" * 257},
        {"sort_by": "unsupported"},
    ],
)
def test_search_request_rejects_unbounded_or_invalid_options(
    options: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        SearchRequest(**options)  # type: ignore[arg-type]
