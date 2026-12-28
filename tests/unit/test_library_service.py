from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from ttsforge_library.config import load_config
from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    Contributor,
    LanguageTag,
    RightsStatus,
)
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.providers.opds import OPDSVersion
from ttsforge_library.search import SearchRequest
from ttsforge_library.service import LibraryService, ProviderSyncFailures
from ttsforge_library.sync import CatalogueSynchronizer, SyncSnapshot


def _config(tmp_path: Path):
    return load_config(
        tmp_path / "missing.toml",
        overrides={"storage": {"root_dir": str(tmp_path / "data")}},
    )


def _book(*, acquisitions: tuple[AcquisitionVariant, ...] = ()) -> BookRecord:
    return BookRecord(
        provider_id="fixture-provider",
        external_id="book-42",
        title="Service Book",
        subtitle="A subtitle",
        contributors=(Contributor("Test Author", role="author", birth_date="1900"),),
        languages=(LanguageTag.from_raw("en-US"),),
        subjects=("fiction", "adventure"),
        description="A local test record.",
        rights_statement="Public domain in the United States",
        rights_jurisdiction="US",
        rights_status=RightsStatus.PUBLIC_DOMAIN,
        acquisitions=acquisitions,
        provider_metadata={"edition": "fixture"},
    )


class FixtureProvider:
    provider_id = "fixture-provider"
    display_name = "Fixture Provider"

    def __init__(self, record: BookRecord) -> None:
        self.record = record
        self.validators: list[tuple[str | None, str | None]] = []
        self.closed = False

    def fetch_catalogue(
        self, *, etag: str | None = None, last_modified: str | None = None
    ) -> SyncSnapshot:
        self.validators.append((etag, last_modified))
        return SyncSnapshot(
            provider_id=self.provider_id,
            display_name=self.display_name,
            records=(self.record,),
            is_complete=False,
            base_url="https://catalog.example/feed",
            etag="fixture-etag",
            last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
        )

    def get_book(self, external_id: str) -> BookRecord:
        if external_id != self.record.external_id:
            raise ValueError("Unknown fixture book.")
        return self.record

    def close(self) -> None:
        self.closed = True


def test_get_book_reconstructs_normalized_related_records(tmp_path: Path) -> None:
    database = CatalogueDatabase(_config(tmp_path).storage.catalogue_path)
    database.migrate()
    record = _book(
        acquisitions=(
            AcquisitionVariant(
                variant_id="epub-main",
                url="https://catalog.example/book.epub",
                media_type="application/epub+zip",
                format="epub",
                size_bytes=123,
                is_free=True,
                drm_free=True,
            ),
        )
    )
    CatalogueSynchronizer(database).publish(
        SyncSnapshot(
            provider_id=record.provider_id,
            display_name="Fixture Provider",
            records=(record,),
            is_complete=False,
        )
    )

    with LibraryService(_config(tmp_path), database=database, providers={}) as service:
        restored = service.get_book(record.book_id)

    assert restored.title == record.title
    assert restored.contributors == record.contributors
    assert restored.languages == record.languages
    assert restored.subjects == record.subjects
    assert restored.provider_metadata == record.provider_metadata
    assert restored.acquisitions == record.acquisitions


def test_sync_uses_cached_validators_unless_forced(tmp_path: Path) -> None:
    database = CatalogueDatabase(_config(tmp_path).storage.catalogue_path)
    database.migrate()
    provider = FixtureProvider(_book())
    with LibraryService(
        _config(tmp_path), database=database, providers={provider.provider_id: provider}
    ) as service:
        first = service.sync_provider(provider.provider_id)
        second = service.sync_provider(provider.provider_id)
        forced = service.sync_provider(provider.provider_id, force=True)

    assert [first.status, second.status, forced.status] == [
        "partial",
        "partial",
        "partial",
    ]
    assert provider.validators == [
        (None, None),
        ("fixture-etag", "Wed, 21 Oct 2015 07:28:00 GMT"),
        (None, None),
    ]
    assert provider.closed


def test_sync_progress_covers_each_provider_and_publication(tmp_path: Path) -> None:
    database = CatalogueDatabase(_config(tmp_path).storage.catalogue_path)
    database.migrate()
    first = FixtureProvider(_book())
    second_record = replace(_book(), provider_id="fixture-second")
    second = FixtureProvider(second_record)
    second.provider_id = "fixture-second"
    second.display_name = "Second Provider"
    events = []

    with LibraryService(
        _config(tmp_path),
        database=database,
        providers={first.provider_id: first, second.provider_id: second},
    ) as service:
        results = service.sync_providers(progress=events.append)

    assert [result.provider_id for result in results] == [
        "fixture-provider",
        "fixture-second",
    ]
    assert [(event.provider_id, event.phase) for event in events] == [
        ("fixture-provider", "fetching"),
        ("fixture-provider", "publishing"),
        ("fixture-provider", "publishing"),
        ("fixture-provider", "complete"),
        ("fixture-second", "fetching"),
        ("fixture-second", "publishing"),
        ("fixture-second", "publishing"),
        ("fixture-second", "complete"),
    ]
    assert [
        (event.completed, event.total)
        for event in events
        if event.phase == "publishing"
    ] == [
        (0, 1),
        (1, 1),
        (0, 1),
        (1, 1),
    ]


def test_sync_progress_reports_provider_failure(tmp_path: Path) -> None:
    database = CatalogueDatabase(_config(tmp_path).storage.catalogue_path)
    database.migrate()
    provider = FixtureProvider(_book())

    def fail_fetch(*, etag=None, last_modified=None):
        del etag, last_modified
        raise ProviderError("fixture-provider", "feed_failed", "Feed unavailable.")

    provider.fetch_catalogue = fail_fetch  # type: ignore[method-assign]
    events = []
    with (
        LibraryService(
            _config(tmp_path),
            database=database,
            providers={provider.provider_id: provider},
        ) as service,
        pytest.raises(ProviderSyncFailures),
    ):
        service.sync_providers(progress=events.append)

    assert [event.phase for event in events] == ["fetching", "failed"]


def test_book_for_acquisition_refreshes_missing_provider_variants(
    tmp_path: Path,
) -> None:
    database = CatalogueDatabase(_config(tmp_path).storage.catalogue_path)
    database.migrate()
    summary = _book()
    acquisition = AcquisitionVariant(
        variant_id="epub-main",
        url="https://catalog.example/book.epub",
        media_type="application/epub+zip",
        format="epub",
        is_free=True,
        drm_free=True,
    )
    detailed = _book(acquisitions=(acquisition,))
    provider = FixtureProvider(detailed)
    CatalogueSynchronizer(database).publish(
        SyncSnapshot(
            provider_id=summary.provider_id,
            display_name="Fixture Provider",
            records=(summary,),
            is_complete=False,
        )
    )

    with LibraryService(
        _config(tmp_path), database=database, providers={provider.provider_id: provider}
    ) as service:
        selected = service.book_for_acquisition(summary.book_id)
        result = service.search(SearchRequest(query="service"))
        restored = service.get_book(summary.book_id)

    assert selected.acquisitions == (acquisition,)
    assert restored.acquisitions == (acquisition,)
    assert result.items[0].book_id == summary.book_id


def test_custom_opds_registration_persists_and_removal_retains_config(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    with LibraryService(config, database=database, providers={}) as service:
        added = service.add_opds_provider(
            "https://catalog.example/opds.json",
            provider_id="example-opds",
            display_name="Example OPDS",
            version=OPDSVersion.V2_0,
        )

    assert added.enabled is True
    assert added.kind == "opds"
    with LibraryService(config, database=database) as service:
        assert "example-opds" in service.providers
        assert service.remove_provider("example-opds") is True
        status = next(
            item
            for item in service.provider_statuses()
            if item.provider_id == "example-opds"
        )
        assert status.enabled is False
        assert "example-opds" not in service.providers


def test_custom_loopback_http_requires_opt_in(tmp_path: Path) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    with LibraryService(config, database=database, providers={}) as service:
        with pytest.raises(ValueError):
            service.add_opds_provider(
                "http://127.0.0.1:8080/opds.json",
                provider_id="local-opds",
                version=OPDSVersion.V2_0,
            )
        added = service.add_opds_provider(
            "http://127.0.0.1:8080/opds.json",
            provider_id="local-opds",
            version=OPDSVersion.V2_0,
            allow_http=True,
        )
    assert added.allow_http is True


def test_catalogue_status_distinguishes_uninitialized_and_successfully_empty(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    with LibraryService(config, database=database, providers={}) as service:
        initial = service.catalogue_status()
    assert initial.initialized is False
    assert initial.book_count == 0

    CatalogueSynchronizer(database).publish(
        SyncSnapshot(
            provider_id="fixture-provider",
            display_name="Fixture Provider",
            records=(),
            is_complete=True,
        )
    )

    with LibraryService(config, database=database, providers={}) as service:
        empty_success = service.catalogue_status()
    assert empty_success.initialized is True
    assert empty_success.book_count == 0


def test_failed_refresh_keeps_cached_catalogue_ready_and_searchable(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    provider = FixtureProvider(_book())
    with LibraryService(
        config, database=database, providers={provider.provider_id: provider}
    ) as service:
        service.sync_provider(provider.provider_id)
        service.synchronizer.record_failure(
            provider.provider_id,
            provider.display_name,
            error_code="network_failed",
            safe_diagnostic="Feed unavailable.",
        )
        status = service.catalogue_status()
        page = service.search(SearchRequest(query="service"))

    assert status.initialized is True
    assert status.book_count == 1
    assert [item.book_id for item in page.items] == ["fixture-provider:book-42"]


def test_builtin_provider_enablement_persists_and_rebuilds_provider(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    with LibraryService(config, database=database, providers={}) as service:
        assert service.set_provider_enabled("gutenberg", False) is True
        disabled = next(
            status
            for status in service.provider_statuses()
            if status.provider_id == "gutenberg"
        )
        assert disabled.enabled is False
        assert "gutenberg" not in service.providers

        assert service.set_provider_enabled("gutenberg", True) is True
        enabled = next(
            status
            for status in service.provider_statuses()
            if status.provider_id == "gutenberg"
        )
        assert enabled.enabled is True
        assert "gutenberg" in service.providers


def test_opds_provider_can_be_disabled_and_enabled_without_removing_metadata(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    with LibraryService(config, database=database, providers={}) as service:
        added = service.add_opds_provider(
            "https://catalog.example/opds.json",
            provider_id="example-opds",
            version=OPDSVersion.V2_0,
        )
        assert service.set_provider_enabled(added.provider_id, False) is True
        assert "example-opds" not in service.providers

        assert service.set_provider_enabled(added.provider_id, True) is True
        enabled = next(
            status
            for status in service.provider_statuses()
            if status.provider_id == "example-opds"
        )
        assert enabled.enabled is True
        assert "example-opds" in service.providers
        assert service.remove_provider(added.provider_id) is True
        assert service.set_provider_enabled(added.provider_id, True) is True


def test_provider_enablement_returns_false_for_unknown_provider(tmp_path: Path) -> None:
    config = _config(tmp_path)
    with LibraryService(config, providers={}) as service:
        assert service.set_provider_enabled("missing-provider", True) is False


def test_removing_provider_retains_cached_catalogue_metadata(tmp_path: Path) -> None:
    config = _config(tmp_path)
    database = CatalogueDatabase(config.storage.catalogue_path)
    provider = FixtureProvider(_book())
    with LibraryService(
        config, database=database, providers={provider.provider_id: provider}
    ) as service:
        service.sync_provider(provider.provider_id)
        assert service.remove_provider(provider.provider_id) is True
        restored = service.get_book("fixture-provider:book-42")
        page = service.search(SearchRequest(query="service"))
        statuses = service.provider_statuses()

    assert restored.title == "Service Book"
    assert [item.book_id for item in page.items] == ["fixture-provider:book-42"]
    provider_status = next(
        item for item in statuses if item.provider_id == provider.provider_id
    )
    assert provider_status.enabled is False
