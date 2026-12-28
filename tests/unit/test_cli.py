from __future__ import annotations

import json
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from io import StringIO
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import pytest
from click.exceptions import Abort
from rich.console import Console
from typer.testing import CliRunner

from ttsforge_library import cli
from ttsforge_library.conversion import ConversionError
from ttsforge_library.downloads import DownloadRecord
from ttsforge_library.models import (
    AcquisitionVariant,
    BookRecord,
    Contributor,
    LanguageTag,
    RightsStatus,
)
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.providers.opds import OPDSVersion
from ttsforge_library.search import SearchHit, SearchPage, SearchRequest
from ttsforge_library.service import (
    CatalogueStatus,
    ProviderStatus,
    ProviderSyncFailures,
)
from ttsforge_library.sync import SyncProgress, SyncResult

ROOT = Path(__file__).resolve().parents[2]
_NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


def _book(*, rights_status: RightsStatus = RightsStatus.OPEN_LICENSE) -> BookRecord:
    return BookRecord(
        provider_id="fixture-provider",
        external_id="book-42",
        title="A Test Book",
        contributors=(Contributor("Test Author"),),
        languages=(LanguageTag.from_raw("en"),),
        source_url="https://catalog.example/book/42?token=hidden",
        rights_statement="CC BY 4.0",
        rights_status=rights_status,
        acquisitions=(
            AcquisitionVariant(
                variant_id="epub-main",
                url="https://catalog.example/book/42.epub?token=hidden",
                media_type="application/epub+zip",
                format="epub",
                is_free=True,
                drm_free=True,
            ),
        ),
    )


def _hit(book: BookRecord | None = None) -> SearchHit:
    record = book or _book()
    return SearchHit(
        book_id=record.book_id,
        provider_id=record.provider_id,
        external_id=record.external_id,
        title=record.title,
        subtitle=record.subtitle,
        description=record.description,
        authors=tuple(item.name for item in record.contributors),
        languages=record.normalized_languages,
        rights_status=record.rights_status,
        provider_popularity=12.0,
        score=0.25,
    )


class FakeService:
    def __init__(self, book: BookRecord | None = None) -> None:
        self.book = book or _book()
        self.catalogue_initialized = True
        self.catalogue_book_count = 1
        self.initialized_after_sync = True
        self.book_count_after_sync = 1
        self.empty_search = False
        self.converted_editions: list[dict[str, object]] = []
        self.search_requests: list[SearchRequest] = []
        self.sync_calls: list[tuple[str | None, bool]] = []
        self.enable_calls: list[tuple[str, bool]] = []
        self.remove_calls: list[str] = []
        self.provider_enabled = True
        self.download_calls: list[tuple[str, str | None, bool]] = []
        self.add_calls: list[tuple[str, str | None, OPDSVersion, bool]] = []
        self.convert_calls: list[dict[str, object]] = []
        self.output_dirs: list[Path | None] = []
        self.result = DownloadRecord(
            provider_id=self.book.provider_id,
            book_id=self.book.book_id,
            variant_id="epub-main",
            acquisition_id="acquisition-123",
            source_path=Path("/tmp/ebooks/source.epub"),
            provenance_path=Path("/tmp/ebooks/provenance.json"),
            source_sha256="a" * 64,
            size_bytes=123,
            rights_acknowledged_at=None,
            downloaded_at=_NOW,
            reused=False,
        )

    def __enter__(self) -> FakeService:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def catalogue_status(self) -> CatalogueStatus:
        return CatalogueStatus(
            initialized=self.catalogue_initialized,
            book_count=self.catalogue_book_count,
        )

    def search(self, request: SearchRequest) -> SearchPage:
        self.search_requests.append(request)
        items = (
            ()
            if self.empty_search or self.catalogue_book_count == 0
            else (_hit(self.book),)
        )
        total = 0 if not items else 3
        return SearchPage(
            items=items,
            total=total,
            limit=request.limit,
            offset=request.offset,
            has_more=request.offset + len(items) < total,
            engine="browse" if not request.query else "fts5",
        )

    def sync_providers(
        self, provider_id: str | None = None, *, force: bool = False
    ) -> tuple[SyncResult, ...]:
        self.sync_calls.append((provider_id, force))

        self.catalogue_initialized = self.initialized_after_sync
        self.catalogue_book_count = self.book_count_after_sync
        return (
            SyncResult(
                sync_id="sync-1",
                provider_id=provider_id or "gutenberg",
                status="success",
                records_seen=2,
                records_published=2,
                books_unlisted=0,
            ),
        )

    def get_book(self, book_id: str) -> BookRecord:
        if book_id != self.book.book_id:
            raise ValueError(f"Book {book_id!r} is not in the local catalogue.")
        return self.book

    def book_for_acquisition(self, book_id: str) -> BookRecord:
        return self.get_book(book_id)

    def downloads_for_book(self, book_id: str) -> tuple[dict[str, object], ...]:
        return ({"book_id": book_id, "status": "downloaded"},)

    def downloaded_books(self) -> tuple[dict[str, object], ...]:
        return (
            {
                "book_id": self.book.book_id,
                "title": self.book.title,
                "acquisition_id": "acquisition-123",
                "local_path": str(self.result.source_path),
            },
        )

    def audiobooks(self, book_id: str | None = None) -> tuple[dict[str, object], ...]:
        if book_id is not None and book_id != self.book.book_id:
            return ()
        if book_id is not None and book_id != self.book.book_id:
            return ()
        return (
            {"book_id": self.book.book_id, "status": "complete"},
            *self.converted_editions,
        )

    def convert_download(
        self, acquisition_id: str, **options: object
    ) -> dict[str, object]:
        self.convert_calls.append({"acquisition_id": acquisition_id, **options})
        record = {
            "provisional_request_id": "request-fixture",
            "status": "complete",
            "output_path": "/tmp/audiobooks/request-fixture.m4b",
        }
        self.converted_editions.append(
            {
                **record,
                "book_id": self.book.book_id,
                "acquisition_id": acquisition_id,
            }
        )
        return record

    def download_book(
        self,
        book_id: str,
        *,
        variant_id: str | None = None,
        acknowledge_unknown_rights: bool = False,
    ) -> DownloadRecord:
        self.download_calls.append((book_id, variant_id, acknowledge_unknown_rights))
        return self.result

    def provider_statuses(self) -> tuple[ProviderStatus, ...]:
        return (
            ProviderStatus(
                provider_id="fixture-provider",
                display_name="Fixture provider",
                base_url="https://catalog.example/feed?token=hidden",
                enabled=self.provider_enabled,
                kind="opds",
                sync_status="success",
                last_synced_at="2026-01-02T00:00:00+00:00",
                version="2.0",
            ),
        )

    def add_opds_provider(
        self,
        url: str,
        *,
        version: OPDSVersion,
        provider_id: str | None = None,
        display_name: str | None = None,
        allow_http: bool = False,
    ) -> ProviderStatus:
        self.add_calls.append((url, provider_id, version, allow_http))
        return ProviderStatus(
            provider_id=provider_id or "opds-catalog-example",
            display_name=display_name or "OPDS Catalog",
            base_url=url,
            enabled=True,
            kind="opds",
            sync_status="never",
            last_synced_at=None,
            version=version.value,
            allow_http=allow_http,
        )

    def set_provider_enabled(self, provider_id: str, enabled: bool) -> bool:
        self.enable_calls.append((provider_id, enabled))
        if provider_id != "fixture-provider":
            return False
        self.provider_enabled = enabled
        return True

    def remove_provider(self, provider_id: str) -> bool:
        self.remove_calls.append(provider_id)
        if provider_id != "fixture-provider":
            return False
        self.provider_enabled = False
        return True

    def settings(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "storage": {
                "ebook_dir": "/tmp/ebooks",
                "audiobook_dir": "/tmp/audiobooks",
            },
            "network": {"max_download_mib": 100},
            "providers": [{"provider_id": "fixture-provider", "enabled": True}],
        }


def _install_service(monkeypatch: pytest.MonkeyPatch, service: FakeService) -> None:
    def factory(
        config_path: Path | None, output_dir: Path | None = None
    ) -> FakeService:
        service.output_dirs.append(output_dir)
        return service

    monkeypatch.setattr(cli, "_new_service", factory)


def test_standalone_cli_displays_help() -> None:
    result = CliRunner().invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "Discover free ebooks" in result.output
    assert "search" in result.output
    assert "providers" in result.output


def test_standalone_cli_reports_source_checkout_version_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_package(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(cli, "version", missing_package)

    result = CliRunner().invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert "uninstalled source checkout" in result.output
    assert "0.0.0" not in result.output


def test_packaging_declares_standalone_and_core_addon_entry_points() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert (
        config["project"]["scripts"]["ttsforge-library"] == "ttsforge_library.cli:main"
    )
    assert (
        config["project"]["entry-points"]["ttsforge.addons"]["library"]
        == "ttsforge_library.plugin:register"
    )
    assert config["project"]["optional-dependencies"]["conversion"] == [
        "ttsforge>=0.5.4,<0.6"
    ]


def test_non_tty_root_shows_help_without_prompting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: False)

    def unexpected_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError("non-TTY commands must not prompt")

    monkeypatch.setattr(cli.typer, "prompt", unexpected_prompt)
    result = CliRunner().invoke(cli.app, [], prog_name="ttsforge-library")

    assert result.exit_code == 0
    assert "Usage: ttsforge-library" in result.output
    assert "Choose an option" not in result.output


def test_root_menu_can_exit_and_can_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    result = CliRunner().invoke(cli.app, [], input="8\n")
    assert result.exit_code == 0
    assert "2 Search" in result.output
    assert "8 Exit" in result.output

    def cancel_prompt(*args: object, **kwargs: object) -> str:
        raise Abort()

    monkeypatch.setattr(cli.typer, "prompt", cancel_prompt)
    cancelled = CliRunner().invoke(cli.app, [])
    assert cancelled.exit_code == 0
    assert "Cancelled." in cancelled.output


def test_sync_json_records_provider_and_force_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        ["sync", "--provider", "fixture-provider", "--force", "--json"],
    )

    assert result.exit_code == 0
    assert service.sync_calls == [("fixture-provider", True)]
    payload = json.loads(result.stdout)
    assert payload["results"][0]["records_published"] == 2


def test_sync_json_keeps_provider_diagnostics_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()

    def fail_sync(provider_id: str | None = None, *, force: bool = False):
        raise ProviderSyncFailures(
            (),
            (ProviderError("fixture-provider", "network_failed", "Feed unavailable."),),
        )

    service.sync_providers = fail_sync  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, ["sync", "--json"])

    assert result.exit_code == 2
    assert json.loads(result.stdout)["errors"][0]["code"] == "network_failed"
    assert "Feed unavailable." in result.stderr


def test_search_and_browse_emit_bounded_json_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    _install_service(monkeypatch, service)

    search_result = CliRunner().invoke(
        cli.app, ["search", "river", "--language", "en", "--limit", "1", "--json"]
    )
    assert search_result.exit_code == 0
    search_payload = json.loads(search_result.stdout)
    assert search_payload["items"][0]["book_id"] == "fixture-provider:book-42"
    assert search_payload["has_more"] is True
    assert service.search_requests[-1].query == "river"
    assert service.search_requests[-1].language == "en"

    browse_result = CliRunner().invoke(
        cli.app, ["browse", "--limit", "1", "--offset", "2", "--json"]
    )
    assert browse_result.exit_code == 0
    browse_payload = json.loads(browse_result.stdout)
    assert browse_payload["offset"] == 2
    assert service.search_requests[-1].query == ""
    assert service.search_requests[-1].sort_by == "title"


def test_show_json_includes_downloads_editions_and_redacts_url_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, ["show", "fixture-provider:book-42", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["book"]["rights_status"] == "open_license"
    assert payload["downloads"][0]["status"] == "downloaded"
    assert payload["audiobooks"][0]["status"] == "complete"
    assert payload["book"]["source_url"] == "https://catalog.example/book/42"
    assert "token" not in result.stdout


def test_download_requires_acknowledgement_without_prompting_on_non_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService(_book(rights_status=RightsStatus.UNKNOWN))
    _install_service(monkeypatch, service)
    monkeypatch.setattr(cli, "_is_interactive", lambda: False)

    def unexpected_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError("non-TTY download must not prompt")

    monkeypatch.setattr(cli.typer, "prompt", unexpected_prompt)
    result = CliRunner().invoke(
        cli.app,
        ["download", "fixture-provider:book-42", "--json"],
    )

    assert result.exit_code == 3
    assert result.stdout == ""
    assert (
        json.loads(result.stderr)["error"]["code"] == "rights_acknowledgement_required"
    )
    assert service.download_calls == []


def test_download_json_accepts_explicit_acknowledgement_and_output_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService(_book(rights_status=RightsStatus.UNKNOWN))
    _install_service(monkeypatch, service)
    output_dir = Path("/tmp/custom-ebooks")

    result = CliRunner().invoke(
        cli.app,
        [
            "download",
            "fixture-provider:book-42",
            "--acknowledge-unknown-rights",
            "--output-dir",
            str(output_dir),
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["source_sha256"] == "a" * 64
    assert payload["downloaded_at"] == _NOW.isoformat()
    assert service.output_dirs == [output_dir]
    assert service.download_calls == [("fixture-provider:book-42", "epub-main", True)]


def test_download_requires_variant_when_multiple_choices_are_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    book = _book()
    second = AcquisitionVariant(
        variant_id="epub-alt",
        url="https://catalog.example/alternate.epub",
        media_type="application/epub+zip",
        format="epub",
        is_free=True,
        drm_free=True,
    )
    service = FakeService(
        BookRecord(
            provider_id=book.provider_id,
            external_id=book.external_id,
            title=book.title,
            acquisitions=(*book.acquisitions, second),
        )
    )
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, ["download", service.book.book_id, "--json"])

    assert result.exit_code == 2
    assert json.loads(result.stderr)["error"]["code"] == "invalid_request"
    assert service.download_calls == []


def test_books_audiobooks_providers_and_settings_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    _install_service(monkeypatch, service)
    runner = CliRunner()

    books_result = runner.invoke(cli.app, ["books", "--json"])
    audio_result = runner.invoke(cli.app, ["audiobooks", "--json"])
    providers_result = runner.invoke(cli.app, ["providers", "list", "--json"])
    settings_result = runner.invoke(cli.app, ["settings", "--json"])

    assert books_result.exit_code == audio_result.exit_code == 0
    assert providers_result.exit_code == settings_result.exit_code == 0
    assert json.loads(books_result.stdout)["total"] == 1
    assert json.loads(audio_result.stdout)["total"] == 1
    assert json.loads(providers_result.stdout)["items"][0]["base_url"] == (
        "https://catalog.example/feed"
    )
    assert "token" not in providers_result.stdout
    assert json.loads(settings_result.stdout)["schema_version"] == 1


def test_convert_command_passes_options_and_emits_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    _install_service(monkeypatch, service)
    speech_profile = Path("/tmp/speech-profile.toml")

    result = CliRunner().invoke(
        cli.app,
        [
            "convert",
            "acq-fixture",
            "--language",
            "en-US",
            "--engine",
            "kokoro",
            "--target",
            "en-us-model",
            "--voice",
            "voice-a",
            "--speech-profile",
            str(speech_profile),
            "--bitrate",
            "96k",
            "--pause-timing",
            "engaging",
            "--json",
        ],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["status"] == "complete"
    assert service.convert_calls == [
        {
            "acquisition_id": "acq-fixture",
            "language": "en-US",
            "engine_id": "kokoro",
            "target_id": "en-us-model",
            "voice_id": "voice-a",
            "speech_profile": speech_profile,
            "chapters": None,
            "bitrate": "96k",
            "pause_timing": "engaging",
        }
    ]


def test_provider_add_and_remove_are_prompt_free_and_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    _install_service(monkeypatch, service)
    runner = CliRunner()

    added = runner.invoke(
        cli.app,
        [
            "providers",
            "add",
            "https://catalog.example/opds.json",
            "--id",
            "example-opds",
            "--version",
            "2.0",
            "--json",
        ],
    )
    removed = runner.invoke(
        cli.app, ["providers", "remove", "fixture-provider", "--json"]
    )

    assert added.exit_code == removed.exit_code == 0
    assert json.loads(added.stdout)["provider_id"] == "example-opds"
    assert service.add_calls == [
        ("https://catalog.example/opds.json", "example-opds", OPDSVersion.V2_0, False)
    ]
    assert json.loads(removed.stdout)["enabled"] is False


def test_text_output_strips_terminal_controls_from_provider_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unsafe_book = BookRecord(
        provider_id="fixture-provider",
        external_id="book-42",
        title="\x1b[31mUnsafe title\x1b[0m",
        contributors=(Contributor("\x1b[2JAuthor"),),
        rights_status=RightsStatus.UNKNOWN,
    )
    service = FakeService(unsafe_book)
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, ["show", unsafe_book.book_id])

    assert result.exit_code == 0
    assert "Unsafe title" in result.stdout
    assert "\x1b" not in result.stdout


def test_first_run_search_and_browse_sync_once_then_retry_original_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.catalogue_initialized = False
    service.catalogue_book_count = 0
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="2\nriver\nfixture-provider\ny\nb\n8\n",
    )

    assert result.exit_code == 0
    assert service.sync_calls == [(None, False)]
    assert len(service.search_requests) == 2
    assert all(request.query == "river" for request in service.search_requests)
    assert all(
        request.provider_id == "fixture-provider" for request in service.search_requests
    )


def test_first_run_browse_retries_with_provider_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.catalogue_initialized = False
    service.catalogue_book_count = 0
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="3\nfixture-provider\ny\nb\n8\n",
    )

    assert result.exit_code == 0
    assert service.sync_calls == [(None, False)]
    assert len(service.search_requests) == 2
    assert all(request.query == "" for request in service.search_requests)
    assert all(
        request.provider_id == "fixture-provider" for request in service.search_requests
    )
    assert all(request.sort_by == "title" for request in service.search_requests)


def test_first_run_decline_does_not_sync_or_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.catalogue_initialized = False
    service.catalogue_book_count = 0
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="2\nriver\n\nn\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == []
    assert len(service.search_requests) == 1
    assert "Synchronization was not started." in result.output


def test_populated_catalogue_zero_results_does_not_offer_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.empty_search = True
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="2\nmissing\n\n8\n")

    assert result.exit_code == 0
    assert len(service.search_requests) == 1
    assert service.sync_calls == []
    assert "No matching books." in result.output
    assert "metadata is unavailable" not in result.output


def test_uninitialized_catalogue_with_disabled_providers_guides_to_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.catalogue_initialized = False
    service.catalogue_book_count = 0
    disabled = ProviderStatus(
        provider_id="fixture-provider",
        display_name="Fixture provider",
        base_url=None,
        enabled=False,
        kind="builtin",
        sync_status="never",
        last_synced_at=None,
    )
    service.provider_statuses = lambda: (disabled,)  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="3\n\n8\n")

    assert result.exit_code == 0
    assert "no providers are enabled" in result.output
    assert "Providers" in result.output
    assert service.sync_calls == []


def test_failed_refresh_leaves_cached_catalogue_searchable_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    failed_status = ProviderStatus(
        provider_id="fixture-provider",
        display_name="Fixture provider",
        base_url=None,
        enabled=True,
        kind="builtin",
        sync_status="failed",
        last_synced_at="2026-01-02T00:00:00+00:00",
    )
    service.provider_statuses = lambda: (failed_status,)  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="2\nriver\n\nb\n8\n")

    assert result.exit_code == 0
    assert len(service.search_requests) == 1
    assert service.search_requests[0].query == "river"
    assert service.sync_calls == []
    assert "A Test Book" in result.output
    assert "metadata is unavailable" not in result.output


def test_successful_empty_first_sync_reports_empty_without_retry_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.catalogue_initialized = False
    service.catalogue_book_count = 0
    service.initialized_after_sync = True
    service.book_count_after_sync = 0
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="3\n\ny\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == [(None, False)]
    assert len(service.search_requests) == 2
    assert (
        "No books are available in the local catalogue after synchronization."
        in result.output
    )


def test_first_run_failed_sync_reports_failure_and_returns_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.catalogue_initialized = False
    service.catalogue_book_count = 0

    def fail_sync(provider_id: str | None = None, *, force: bool = False):
        service.sync_calls.append((provider_id, force))
        raise ProviderSyncFailures(
            (), (ProviderError("fixture-provider", "network_failed", "Offline."),)
        )

    service.sync_providers = fail_sync  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="2\nriver\n\ny\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == [(None, False)]
    assert len(service.search_requests) == 2
    assert "fixture-provider: Offline." in result.output
    assert "Synchronization did not complete successfully." in result.output
    assert (
        "No books are available in the local catalogue after synchronization."
        in result.output
    )


def test_root_menu_enter_defaults_to_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)

    result = CliRunner().invoke(cli.app, [], input="\n")

    assert result.exit_code == 0
    assert "Choose an option [8]" in result.output


def test_sync_menu_enter_defaults_to_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)

    result = CliRunner().invoke(cli.app, [], input="1\n\n\n")

    assert result.exit_code == 0
    assert "Choose an option [5]" in result.output
    assert "TTSForge Library" in result.output


def test_root_menu_routes_sync_and_back_without_syncing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n5\n8\n")

    assert result.exit_code == 0
    assert "1 Sync catalogue" in result.output
    assert "8 Exit" in result.output
    assert "5 Back" in result.output
    assert service.sync_calls == []


def test_interactive_sync_all_enabled_calls_service_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n1\n\n5\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == [(None, False)]
    assert "2 records published" in result.output
    assert "Sync complete." in result.output


def test_interactive_sync_selected_provider_passes_exact_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n2\nfixture-provider\n\n5\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == [("fixture-provider", False)]
    assert "fixture-provider: Fixture provider (enabled)" in result.output


def test_interactive_sync_rejects_invalid_selected_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n2\nmissing\n\n5\n8\n")

    assert result.exit_code == 0
    assert "Choose a displayed provider number or ID." in result.output
    assert service.sync_calls == []


def test_interactive_force_sync_requires_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="1\n3\n2\nfixture-provider\ny\n\n5\n8\n",
    )

    assert result.exit_code == 0
    assert service.sync_calls == [("fixture-provider", True)]
    assert "bypass provider freshness checks" in result.output


def test_interactive_force_decline_does_not_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n3\n1\nn\n\n5\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == []
    assert "Force sync cancelled." in result.output


def test_interactive_sync_status_shows_enabled_state_and_last_successful_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n4\n\n5\n8\n")

    assert result.exit_code == 0
    assert "fixture-provider: Fixture provider (enabled, sync=success)" in result.output
    assert "Last successful sync: 2026-01-02T00:00:00+00:00" in result.output


def test_interactive_sync_reports_partial_failure_and_returns_to_menu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    successful = SyncResult(
        sync_id="sync-ok",
        provider_id="fixture-provider",
        status="success",
        records_seen=2,
        records_published=2,
        books_unlisted=0,
    )

    def partial_sync(provider_id: str | None = None, *, force: bool = False):
        del provider_id, force
        raise ProviderSyncFailures(
            (successful,),
            (ProviderError("broken", "network_failed", "Feed unavailable."),),
        )

    service.sync_providers = partial_sync  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n1\n\n5\n8\n")

    assert result.exit_code == 0
    assert "fixture-provider: success, 2 records published" in result.output
    assert "broken: Feed unavailable." in result.output
    assert "Sync incomplete: 1 provider(s) failed." in result.output
    assert "5 Back" in result.output


def test_interactive_sync_status_reports_unknown_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    status = ProviderStatus(
        provider_id="fixture-provider",
        display_name="Fixture provider",
        base_url=None,
        enabled=False,
        kind="builtin",
        sync_status="never",
        last_synced_at=None,
    )
    service.provider_statuses = lambda: (status,)  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n4\n\n5\n8\n")

    assert result.exit_code == 0
    assert "fixture-provider: Fixture provider (disabled, sync=never)" in result.output
    assert "Last successful sync: unknown" in result.output


def test_interactive_sync_reports_total_failure_without_false_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()

    def fail_sync(provider_id: str | None = None, *, force: bool = False):
        del provider_id, force
        raise ProviderSyncFailures(
            (), (ProviderError("fixture-provider", "network_failed", "Offline."),)
        )

    service.sync_providers = fail_sync  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="1\n1\n\n5\n8\n")

    assert result.exit_code == 0
    assert "fixture-provider: Offline." in result.output
    assert "Sync incomplete" in result.output
    assert "Sync complete." not in result.output
    assert "5 Back" in result.output


def test_interactive_provider_menu_adds_opds_and_returns_to_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input=(
            "6\n2\nhttps://catalog.example/opds.json\n2.0\n"
            "example-opds\nExample OPDS\n\n6\n8\n"
        ),
    )

    assert result.exit_code == 0
    assert service.add_calls == [
        ("https://catalog.example/opds.json", "example-opds", OPDSVersion.V2_0, False)
    ]
    assert "Added example-opds (2.0)." in result.output


def test_interactive_provider_toggle_confirms_and_refreshes_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app, [], input="6\n3\nfixture-provider\ny\n\n6\n8\n"
    )

    assert result.exit_code == 0
    assert service.enable_calls == [("fixture-provider", False)]
    assert "Disabled provider fixture-provider." in result.output
    assert (
        "fixture-provider: Fixture provider (disabled, sync=success)" in result.output
    )


def test_interactive_provider_toggle_decline_does_not_mutate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app, [], input="6\n3\nfixture-provider\nn\n\n6\n8\n"
    )

    assert result.exit_code == 0
    assert service.enable_calls == []
    assert service.provider_enabled is True
    assert "Provider change cancelled." in result.output


def test_interactive_provider_removal_is_confirmed_and_retains_local_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app, [], input="6\n5\nfixture-provider\ny\n\n6\n8\n"
    )

    assert result.exit_code == 0
    assert service.remove_calls == ["fixture-provider"]
    assert service.downloaded_books()
    assert "downloaded books, and audiobooks were retained." in result.output


def test_interactive_provider_menu_enables_disabled_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    service.provider_enabled = False
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app, [], input="6\n3\nfixture-provider\ny\n\n6\n8\n"
    )

    assert result.exit_code == 0
    assert service.enable_calls == [("fixture-provider", True)]
    assert service.provider_enabled is True
    assert "Enabled provider fixture-provider." in result.output


def test_interactive_provider_menu_syncs_selected_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="6\n4\nfixture-provider\n\n6\n8\n")

    assert result.exit_code == 0
    assert service.sync_calls == [("fixture-provider", False)]
    assert "Sync complete." in result.output


def test_interactive_builtin_provider_cannot_be_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    builtin = ProviderStatus(
        provider_id="gutenberg",
        display_name="Project Gutenberg",
        base_url=None,
        enabled=True,
        kind="builtin",
        sync_status="never",
        last_synced_at=None,
    )
    service.provider_statuses = lambda: (builtin,)  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="6\n5\ngutenberg\n\n6\n8\n")

    assert result.exit_code == 0
    assert service.remove_calls == []
    assert "Built-in providers cannot be removed" in result.output


def test_interactive_provider_removal_decline_does_not_mutate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app, [], input="6\n5\nfixture-provider\nn\n\n6\n8\n"
    )

    assert result.exit_code == 0
    assert service.remove_calls == []
    assert service.provider_enabled is True
    assert "Provider removal cancelled." in result.output


def test_interactive_downloaded_book_converts_and_refreshes_audiobooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="4\n1\nen-US\nkokoro\nen-us-model\nvoice-a\n8\n",
    )

    assert result.exit_code == 0
    assert service.convert_calls == [
        {
            "acquisition_id": "acquisition-123",
            "language": "en-US",
            "engine_id": "kokoro",
            "target_id": "en-us-model",
            "voice_id": "voice-a",
        }
    ]
    assert "Output directory: /tmp/audiobooks" in result.output
    assert "Output: /tmp/audiobooks/request-fixture.m4b" in result.output
    assert "acquisition-123" in result.output


def test_interactive_conversion_reports_missing_optional_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()

    def no_core(acquisition_id: str, **options: object) -> dict[str, object]:
        del acquisition_id, options
        raise ConversionError(
            "TTSForge is not installed. Install ttsforge-library[conversion]."
        )

    service.convert_download = no_core  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="4\n1\nen-US\nkokoro\nen-us-model\nvoice-a\n8\n",
    )

    assert result.exit_code == 0
    assert "Install ttsforge-library[conversion]." in result.output
    assert "Audiobook edition" not in result.output
    assert service.downloaded_books()[0]["local_path"] == "/tmp/ebooks/source.epub"


def test_interactive_conversion_reports_incompatible_core_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()

    def incompatible_core(acquisition_id: str, **options: object) -> dict[str, object]:
        del acquisition_id, options
        try:
            raise ImportError("missing supported conversion API")
        except ImportError as cause:
            raise ConversionError("TTSForge conversion failed.") from cause

    service.convert_download = incompatible_core  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="4\n1\nen-US\nkokoro\nen-us-model\nvoice-a\n8\n",
    )

    assert result.exit_code == 0
    assert "ttsforge>=0.5.4,<0.6" in result.output
    assert "missing supported conversion API" in result.output


def test_interactive_conversion_failure_does_not_report_success_or_remove_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()

    def fail_conversion(acquisition_id: str, **options: object) -> dict[str, object]:
        del acquisition_id, options
        raise ConversionError("fixture rendering failure")

    service.convert_download = fail_conversion  # type: ignore[method-assign]
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="4\n1\nen-US\nkokoro\nen-us-model\nvoice-a\n8\n",
    )

    assert result.exit_code == 0
    assert "Conversion failed: fixture rendering failure" in result.output
    assert "Audiobook edition" not in result.output
    assert service.downloaded_books()[0]["local_path"] == "/tmp/ebooks/source.epub"


def test_interactive_conversion_decline_preserves_existing_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    existing_output = tmp_path / "existing.m4b"
    existing_output.write_bytes(b"keep existing audiobook")
    service.converted_editions.append(
        {
            "acquisition_id": "acquisition-123",
            "book_id": service.book.book_id,
            "status": "complete",
            "output_path": str(existing_output),
        }
    )
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(
        cli.app,
        [],
        input="4\n1\nen-US\nkokoro\nen-us-model\nvoice-a\n\n8\n",
    )

    assert result.exit_code == 0
    assert service.convert_calls == []
    assert existing_output.read_bytes() == b"keep existing audiobook"
    assert "Existing output and source were preserved." in result.output


def test_interactive_downloaded_books_can_cancel_before_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_is_interactive", lambda: True)
    service = FakeService()
    _install_service(monkeypatch, service)

    result = CliRunner().invoke(cli.app, [], input="4\n0\n8\n")

    assert result.exit_code == 0
    assert service.convert_calls == []


def test_sync_progress_renders_terminal_status_and_elapsed_time() -> None:
    class ProgressService:
        def sync_providers(self, provider_id=None, *, force=False, progress=None):
            assert provider_id is None
            assert force is False
            assert progress is not None
            progress(SyncProgress("gutenberg", "fetching"))
            progress(SyncProgress("gutenberg", "downloading", 0, 100))
            progress(SyncProgress("gutenberg", "downloading", 100, 100))
            progress(SyncProgress("gutenberg", "publishing", 0, 2))
            progress(SyncProgress("gutenberg", "publishing", 2, 2))
            progress(SyncProgress("gutenberg", "complete"))
            return ()

    output = StringIO()
    console = Console(file=output, force_terminal=True, width=100, color_system=None)
    results = cli._sync_with_progress(ProgressService(), console=console)

    assert results == ()
    assert "gutenberg: Catalogue sync complete" in output.getvalue()
    assert "2/2" in output.getvalue()
    assert "0:00:00" in output.getvalue()
    assert "gutenberg: Parsing catalogue (1,000 rows)" == cli._sync_progress_label(
        SyncProgress("gutenberg", "parsing", 1000)
    )
