"""Standalone Typer command entry point for TTSForge Library."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

import typer
from click.exceptions import Abort
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

from ttsforge_library.downloads import (
    DownloadError,
    DownloadRecord,
    RightsAcknowledgementRequired,
)
from ttsforge_library.models import BookRecord, RightsStatus, sanitize_description
from ttsforge_library.providers.base import ProviderError
from ttsforge_library.providers.opds import OPDSVersion
from ttsforge_library.search import SearchHit, SearchPage, SearchRequest
from ttsforge_library.service import (
    LibraryService,
    ProviderStatus,
    ProviderSyncFailures,
)
from ttsforge_library.sync import SyncProgress, SyncResult

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    invoke_without_command=True,
    help="Discover free ebooks and create local audiobooks with TTSForge.",
)
providers_app = typer.Typer(no_args_is_help=True, help="Manage catalogue providers.")
app.add_typer(providers_app, name="providers")

_EXIT_USAGE = 2
_EXIT_PROVIDER = 2
_EXIT_RIGHTS_OR_FORMAT = 3
_EXIT_CANCELLED = 130


def _version_callback(value: bool) -> None:
    if not value:
        return
    try:
        installed_version = version("ttsforge-library")
    except PackageNotFoundError:
        typer.echo(
            "ttsforge-library version unavailable in an uninstalled source checkout"
        )
    else:
        typer.echo(f"ttsforge-library version {installed_version}")
    raise typer.Exit()


@app.callback()
def root(
    ctx: typer.Context,
    version_option: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the installed package version.",
        ),
    ] = False,
    config_path: Annotated[
        Path | None,
        typer.Option("--config", help="Use this TOML configuration file."),
    ] = None,
) -> None:
    """Manage a local ebook catalogue and TTSForge audiobook editions."""
    del version_option
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path
    if ctx.invoked_subcommand is None:
        if _is_interactive():
            _interactive_menu(ctx)
        else:
            typer.echo(ctx.get_help())


def _is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _new_service(
    config_path: Path | None, output_dir: Path | None = None
) -> LibraryService:
    return LibraryService.from_config(config_path, ebook_dir=output_dir)


def _open_service(ctx: typer.Context, output_dir: Path | None = None) -> LibraryService:
    root_context = ctx.find_root()
    root_object = root_context.obj or {}
    config_path = root_object.get("config_path")
    return _new_service(config_path, output_dir)


def _emit_json(value: object, *, error: bool = False) -> None:
    typer.echo(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        err=error,
    )


def _fail(
    message: str,
    *,
    error_code: str,
    exit_code: int,
    json_output: bool = False,
) -> None:
    if json_output:
        _emit_json({"error": {"code": error_code, "message": message}}, error=True)
    else:
        typer.echo(f"Error [{error_code}]: {message}", err=True)
    raise typer.Exit(exit_code)


def _handle_error(exc: Exception, *, json_output: bool = False) -> None:
    if isinstance(exc, RightsAcknowledgementRequired):
        _fail(
            exc.safe_diagnostic,
            error_code=exc.error_code,
            exit_code=_EXIT_RIGHTS_OR_FORMAT,
            json_output=json_output,
        )
    if isinstance(exc, DownloadError):
        _fail(
            exc.safe_diagnostic,
            error_code=exc.error_code,
            exit_code=_EXIT_RIGHTS_OR_FORMAT,
            json_output=json_output,
        )
    if isinstance(exc, ProviderError):
        _fail(
            exc.safe_diagnostic,
            error_code=exc.error_code,
            exit_code=_EXIT_PROVIDER,
            json_output=json_output,
        )
    if isinstance(exc, ValueError):
        _fail(
            str(exc),
            error_code="invalid_request",
            exit_code=_EXIT_USAGE,
            json_output=json_output,
        )
    _fail(
        "The requested operation failed.",
        error_code="operation_failed",
        exit_code=1,
        json_output=json_output,
    )


def _safe_url(value: str | None) -> str | None:
    if value is None:
        return None
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _book_payload(book: BookRecord) -> dict[str, object]:
    return {
        "book_id": book.book_id,
        "provider_id": book.provider_id,
        "external_id": book.external_id,
        "title": book.title,
        "subtitle": book.subtitle,
        "authors": [contributor.name for contributor in book.contributors],
        "contributors": [asdict(item) for item in book.contributors],
        "languages": [
            language.normalized or language.raw for language in book.languages
        ],
        "subjects": list(book.subjects),
        "description": book.description,
        "publication_date": book.publication_date,
        "edition_date": book.edition_date,
        "source_url": _safe_url(book.source_url),
        "cover_url": _safe_url(book.cover_url),
        "rights_statement": book.rights_statement,
        "rights_jurisdiction": book.rights_jurisdiction,
        "rights_status": book.rights_status.value,
        "provider_popularity": book.provider_popularity,
        "acquisitions": [
            {
                "variant_id": item.variant_id,
                "url": _safe_url(item.url),
                "media_type": item.media_type,
                "format": item.format,
                "size_bytes": item.size_bytes,
                "checksum_algorithm": item.checksum_algorithm,
                "checksum": item.checksum,
                "is_free": item.is_free,
                "drm_free": item.drm_free,
            }
            for item in book.acquisitions
        ],
    }


def _provider_payload(status: ProviderStatus) -> dict[str, object]:
    payload = asdict(status)
    payload["base_url"] = _safe_url(status.base_url)
    return payload


def _hit_payload(hit: SearchHit) -> dict[str, object]:
    payload = asdict(hit)
    payload["rights_status"] = hit.rights_status.value
    return payload


def _page_payload(page: SearchPage) -> dict[str, object]:
    return {
        "items": [_hit_payload(item) for item in page.items],
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
        "has_more": page.has_more,
        "engine": page.engine,
    }


def _download_payload(record: DownloadRecord) -> dict[str, object]:
    return {
        "provider_id": record.provider_id,
        "book_id": record.book_id,
        "variant_id": record.variant_id,
        "acquisition_id": record.acquisition_id,
        "source_path": str(record.source_path),
        "provenance_path": str(record.provenance_path),
        "source_sha256": record.source_sha256,
        "size_bytes": record.size_bytes,
        "rights_acknowledged_at": (
            record.rights_acknowledged_at.isoformat()
            if record.rights_acknowledged_at is not None
            else None
        ),
        "downloaded_at": record.downloaded_at.isoformat(),
        "reused": record.reused,
    }


def _render_page(page: SearchPage) -> None:
    if not page.items:
        typer.echo("No matching books.")
    for index, hit in enumerate(page.items, start=1):
        authors = ", ".join(sanitize_description(name) for name in hit.authors)
        authors = authors or "Unknown author"
        languages = (
            ", ".join(sanitize_description(language) for language in hit.languages)
            or "Unknown language"
        )
        title = sanitize_description(hit.title)
        book_id = sanitize_description(hit.book_id)
        typer.echo(f"{index}. {title} by {authors}")
        typer.echo(
            f"   {book_id} | {hit.provider_id} | {languages} | "
            f"rights: {hit.rights_status.value}"
        )
        if hit.provider_popularity is not None:
            typer.echo(f"   Provider-reported popularity: {hit.provider_popularity:g}")
    start = page.offset + 1 if page.items else 0
    end = page.offset + len(page.items)
    typer.echo(f"Showing {start}-{end} of {page.total}.")
    if page.has_more:
        typer.echo("More results are available with --offset.")


def _render_book(book: BookRecord) -> None:
    authors = (
        ", ".join(sanitize_description(item.name) for item in book.contributors)
        or "Unknown author"
    )
    languages = (
        ", ".join(
            sanitize_description(item.normalized or item.raw) for item in book.languages
        )
        or "Unknown language"
    )
    typer.echo(
        f"{sanitize_description(book.title)} ({sanitize_description(book.book_id)})"
    )
    typer.echo(f"Author(s): {authors}")
    typer.echo(f"Language: {languages}")
    typer.echo(f"Provider: {book.provider_id}")
    typer.echo(f"Rights: {book.rights_status.value}")
    if book.rights_statement:
        typer.echo(f"Rights statement: {sanitize_description(book.rights_statement)}")
    if book.rights_jurisdiction:
        typer.echo(
            f"Rights jurisdiction: {sanitize_description(book.rights_jurisdiction)}"
        )
    if book.source_url:
        typer.echo(f"Source: {_safe_url(book.source_url)}")
    if book.provider_popularity is not None:
        typer.echo(f"Provider-reported popularity: {book.provider_popularity:g}")
    if book.acquisitions:
        typer.echo("Acquisitions:")
        for item in book.acquisitions:
            typer.echo(
                f"  {sanitize_description(item.variant_id)}: {item.format}, "
                f"free={item.is_free}, DRM-free={item.drm_free}"
            )
    else:
        typer.echo("Acquisitions: not yet resolved")


def _render_rows(rows: tuple[dict[str, object], ...], empty: str) -> None:
    if not rows:
        typer.echo(empty)
        return
    for row in rows:
        typer.echo(json.dumps(row, ensure_ascii=False, sort_keys=True))


@app.command()
def sync(
    ctx: typer.Context,
    provider_id: Annotated[
        str | None, typer.Option("--provider", help="Sync only this provider ID.")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Ignore cached HTTP validators.")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Write JSON to stdout.")
    ] = False,
) -> None:
    """Refresh one or all configured provider catalogues."""
    try:
        with _open_service(ctx) as service:
            results = (
                service.sync_providers(provider_id, force=force)
                if json_output
                else _sync_with_progress(service, provider_id, force=force)
            )
    except ProviderSyncFailures as exc:
        if json_output:
            _emit_json(
                {
                    "results": [asdict(result) for result in exc.results],
                    "errors": [
                        {"provider_id": item.provider_id, "code": item.error_code}
                        for item in exc.failures
                    ],
                }
            )
        for failure in exc.failures:
            typer.echo(f"{failure.provider_id}: {failure.safe_diagnostic}", err=True)
        raise typer.Exit(_EXIT_PROVIDER) from exc
    except (ProviderError, ValueError) as exc:
        _handle_error(exc, json_output=json_output)
    if json_output:
        _emit_json({"results": [asdict(result) for result in results]})
        return
    _render_sync_results(results)


@app.command()
def search(
    ctx: typer.Context,
    query: Annotated[
        str,
        typer.Argument(help="Plain-text title, author, or subject query."),
    ],
    provider_id: Annotated[str | None, typer.Option("--provider")] = None,
    language: Annotated[str | None, typer.Option("--language")] = None,
    limit: Annotated[int, typer.Option(min=1, max=100)] = 20,
    offset: Annotated[int, typer.Option(min=0, max=1_000_000)] = 0,
    sort_by: Annotated[
        Literal["relevance", "title", "popularity"],
        typer.Option("--sort-by"),
    ] = "relevance",
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search the local catalogue without network access."""
    try:
        request = SearchRequest(
            query=query,
            provider_id=provider_id,
            language=language,
            sort_by=sort_by,
            limit=limit,
            offset=offset,
        )
        with _open_service(ctx) as service:
            page = service.search(request)
    except ValueError as exc:
        _handle_error(exc, json_output=json_output)
    if json_output:
        _emit_json(_page_payload(page))
    else:
        _render_page(page)


@app.command()
def browse(
    ctx: typer.Context,
    provider_id: Annotated[str | None, typer.Option("--provider")] = None,
    language: Annotated[str | None, typer.Option("--language")] = None,
    limit: Annotated[int, typer.Option(min=1, max=100)] = 20,
    offset: Annotated[int, typer.Option(min=0, max=1_000_000)] = 0,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Browse a deterministic page of the local catalogue."""
    try:
        request = SearchRequest(
            query="",
            provider_id=provider_id,
            language=language,
            sort_by="title",
            limit=limit,
            offset=offset,
        )
        with _open_service(ctx) as service:
            page = service.search(request)
    except ValueError as exc:
        _handle_error(exc, json_output=json_output)
    if json_output:
        _emit_json(_page_payload(page))
    else:
        _render_page(page)


@app.command()
def show(
    ctx: typer.Context,
    book_id: Annotated[str, typer.Argument(help="Stable provider-qualified book ID.")],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show offline book metadata, local downloads, and editions."""
    try:
        with _open_service(ctx) as service:
            book = service.get_book(book_id)
            downloads = service.downloads_for_book(book_id)
            editions = service.audiobooks(book_id)
    except ValueError as exc:
        _handle_error(exc, json_output=json_output)
    if json_output:
        _emit_json(
            {
                "book": _book_payload(book),
                "downloads": list(downloads),
                "audiobooks": list(editions),
            }
        )
        return
    _render_book(book)
    typer.echo(f"Local downloads: {len(downloads)}")
    typer.echo(f"Audiobook editions: {len(editions)}")


def _select_variant(
    book: BookRecord, variant_id: str | None, *, interactive: bool
) -> str | None:
    eligible = [item for item in book.acquisitions if item.convertible]
    if variant_id is not None:
        return variant_id
    if len(eligible) == 1:
        return eligible[0].variant_id
    if not eligible:
        raise ValueError(
            "No provider-confirmed free, DRM-free acquisition is available."
        )
    if not interactive:
        raise ValueError("Multiple acquisitions are available; pass --variant.")
    typer.echo("Choose an EPUB acquisition:")
    for index, item in enumerate(eligible, start=1):
        typer.echo(f"{index}. {item.variant_id} ({item.media_type})")
    selected = typer.prompt("Acquisition number, or 0 to cancel", default="0")
    if selected == "0":
        raise Abort()
    try:
        index = int(selected) - 1
    except ValueError as exc:
        raise ValueError("Acquisition choice must be a displayed number.") from exc
    if not 0 <= index < len(eligible):
        raise ValueError("Acquisition choice is outside the displayed results.")
    return eligible[index].variant_id


@app.command()
def download(
    ctx: typer.Context,
    book_id: Annotated[str, typer.Argument(help="Stable provider-qualified book ID.")],
    variant_id: Annotated[str | None, typer.Option("--variant")] = None,
    output_dir: Annotated[Path | None, typer.Option("--output-dir")] = None,
    acknowledge_unknown_rights: Annotated[
        bool,
        typer.Option(
            "--acknowledge-unknown-rights",
            help="Acknowledge that the provider reports no usable rights status.",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Download one validated free, DRM-free EPUB into managed local storage."""
    try:
        with _open_service(ctx, output_dir) as service:
            book = service.book_for_acquisition(book_id)
            if not json_output:
                _render_book(book)
            selected_variant = _select_variant(
                book,
                variant_id,
                interactive=_is_interactive() and not json_output,
            )
            if (
                book.rights_status is RightsStatus.UNKNOWN
                and not acknowledge_unknown_rights
            ):
                if _is_interactive() and not json_output:
                    acknowledge_unknown_rights = typer.confirm(
                        "Rights are unknown. Acknowledge before downloading?",
                        default=False,
                    )
                if not acknowledge_unknown_rights:
                    raise RightsAcknowledgementRequired()
            record = service.download_book(
                book_id,
                variant_id=selected_variant,
                acknowledge_unknown_rights=acknowledge_unknown_rights,
            )
    except Abort:
        _fail(
            "Download cancelled. No source was removed.",
            error_code="cancelled",
            exit_code=_EXIT_CANCELLED,
            json_output=json_output,
        )
    except (DownloadError, ProviderError, ValueError) as exc:
        _handle_error(exc, json_output=json_output)
    if json_output:
        _emit_json(_download_payload(record))
        return
    typer.echo(
        f"Downloaded {sanitize_description(book.book_id)} to {record.source_path}"
    )
    typer.echo(f"SHA-256: {record.source_sha256}")


@app.command()
def convert(
    ctx: typer.Context,
    acquisition_id: Annotated[
        str, typer.Argument(help="Acquisition ID shown by `books --json`.")
    ],
    language: Annotated[str, typer.Option("--language", help="Narration language.")],
    engine_id: Annotated[str, typer.Option("--engine", help="TTSForge engine ID.")],
    target_id: Annotated[
        str, typer.Option("--target", help="TTSForge target/model ID.")
    ],
    voice_id: Annotated[str, typer.Option("--voice", help="TTSForge voice ID.")],
    speech_profile: Annotated[
        Path | None,
        typer.Option("--speech-profile", help="Speech replacement profile."),
    ] = None,
    chapters: Annotated[
        str | None,
        typer.Option("--chapters", help="Optional TTSForge chapter selection."),
    ] = None,
    bitrate: Annotated[str | None, typer.Option("--bitrate")] = None,
    pause_timing: Annotated[
        Literal["fixed", "natural", "engaging"] | None,
        typer.Option("--pause-timing"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Create or resume an isolated audiobook edition from a local EPUB."""
    from ttsforge_library.conversion import ConversionError

    try:
        with _open_service(ctx) as service:
            record = service.convert_download(
                acquisition_id,
                language=language,
                engine_id=engine_id,
                target_id=target_id,
                voice_id=voice_id,
                speech_profile=speech_profile,
                chapters=chapters,
                bitrate=bitrate,
                pause_timing=pause_timing,
            )
    except KeyboardInterrupt:
        _fail(
            "Conversion cancelled. The EPUB and TTSForge project were preserved.",
            error_code="cancelled",
            exit_code=_EXIT_CANCELLED,
            json_output=json_output,
        )
    except (ConversionError, ValueError, OSError) as exc:
        _fail(
            str(exc),
            error_code="conversion_failed",
            exit_code=1,
            json_output=json_output,
        )
    if json_output:
        _emit_json(record)
        return
    typer.echo(f"Audiobook edition {record['provisional_request_id']}")
    typer.echo(f"Status: {record['status']}")
    typer.echo(f"Output: {record['output_path']}")


@app.command()
def books(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List validated EPUBs stored in managed local storage."""
    with _open_service(ctx) as service:
        rows = service.downloaded_books()
    if json_output:
        _emit_json({"items": list(rows), "total": len(rows)})
    else:
        _render_rows(rows, "No locally downloaded books.")


@app.command()
def audiobooks(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List local audiobook edition records and their lifecycle statuses."""
    with _open_service(ctx) as service:
        rows = service.audiobooks()
    if json_output:
        _emit_json({"items": list(rows), "total": len(rows)})
    else:
        _render_rows(rows, "No audiobook editions are recorded.")


@providers_app.command("list")
def providers_list(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List built-in and configured OPDS providers."""
    with _open_service(ctx) as service:
        statuses = service.provider_statuses()
    if json_output:
        _emit_json({"items": [_provider_payload(status) for status in statuses]})
        return
    if not statuses:
        typer.echo("No providers are configured.")
        return
    for status in statuses:
        enabled = "enabled" if status.enabled else "disabled"
        typer.echo(
            f"{status.provider_id}: {sanitize_description(status.display_name)} "
            f"({status.kind}, {enabled}, sync={status.sync_status})"
        )
        if status.base_url:
            typer.echo(f"  {_safe_url(status.base_url)}")


@providers_app.command("add")
def providers_add(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="Public OPDS feed URL.")],
    provider_id: Annotated[str | None, typer.Option("--id")] = None,
    version_value: Annotated[Literal["1.2", "2.0"], typer.Option("--version")] = "2.0",
    display_name: Annotated[str | None, typer.Option("--name")] = None,
    allow_http: Annotated[bool, typer.Option("--allow-http")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Register a public OPDS 1.2 or OPDS 2.0 catalogue."""
    try:
        with _open_service(ctx) as service:
            status = service.add_opds_provider(
                url,
                provider_id=provider_id,
                display_name=display_name,
                version=OPDSVersion(version_value),
                allow_http=allow_http,
            )
    except ValueError as exc:
        _handle_error(exc, json_output=json_output)
    if json_output:
        payload = asdict(status)
        payload["base_url"] = _safe_url(status.base_url)
        _emit_json(payload)
    else:
        typer.echo(f"Added {status.provider_id} ({status.version}).")


@providers_app.command("remove")
def providers_remove(
    ctx: typer.Context,
    provider_id: Annotated[str, typer.Argument()],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Disable a provider while retaining its offline records."""
    with _open_service(ctx) as service:
        removed = service.remove_provider(provider_id)
    if not removed:
        _fail(
            f"Provider {provider_id!r} is not registered.",
            error_code="provider_not_found",
            exit_code=_EXIT_USAGE,
            json_output=json_output,
        )
    if json_output:
        _emit_json({"provider_id": provider_id, "enabled": False})
    else:
        typer.echo(f"Disabled provider {provider_id}. Local records were retained.")


@app.command()
def settings(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show effective local storage, network, and provider settings."""
    with _open_service(ctx) as service:
        current = service.settings()
    if json_output:
        _emit_json(current)
        return
    typer.echo(f"Schema version: {current['schema_version']}")
    storage = current["storage"]
    if isinstance(storage, dict):
        typer.echo("Storage:")
        for name, value in storage.items():
            typer.echo(f"  {name}: {value}")
    network = current["network"]
    if isinstance(network, dict):
        typer.echo("Network limits:")
        for name, value in network.items():
            typer.echo(f"  {name}: {value}")
    typer.echo("Providers:")
    providers = current["providers"]
    if isinstance(providers, list):
        for provider in providers:
            typer.echo(f"  {provider['provider_id']}: enabled={provider['enabled']}")


def _render_provider_status(status: ProviderStatus) -> None:
    enabled = "enabled" if status.enabled else "disabled"
    typer.echo(
        f"{status.provider_id}: {sanitize_description(status.display_name)} "
        f"({enabled}, sync={status.sync_status})"
    )
    if status.last_synced_at is not None:
        typer.echo(
            f"  Last successful sync: {sanitize_description(status.last_synced_at)}"
        )
    else:
        typer.echo("  Last successful sync: unknown")


def _render_sync_results(results: tuple[SyncResult, ...]) -> None:
    if not results:
        typer.echo("No providers completed synchronization.")
    for result in results:
        typer.echo(
            f"{result.provider_id}: {result.status}, "
            f"{result.records_published} records published"
        )


def _sync_progress_label(event: SyncProgress) -> str:
    details = {
        "fetching": "Contacting provider",
        "downloading": "Downloading catalogue",
        "parsing": "Parsing catalogue",
        "publishing": "Importing metadata",
        "complete": "Catalogue sync complete",
        "unchanged": "Catalogue unchanged",
        "failed": "Sync failed",
    }
    label = details.get(event.phase, event.phase.capitalize())
    if event.phase == "downloading" and event.completed is not None:
        label += f" ({event.completed:,} bytes)"
    elif event.phase == "parsing" and event.completed is not None:
        label += f" ({event.completed:,} rows)"
    elif event.phase == "publishing" and event.completed is not None:
        label += f" ({event.completed:,} records)"
    return f"{event.provider_id}: {label}"


def _sync_with_progress(
    service: LibraryService,
    provider_id: str | None = None,
    *,
    force: bool = False,
    console: Console | None = None,
) -> tuple[SyncResult, ...]:
    progress_console = console or Console(stderr=True)
    if not progress_console.is_terminal:
        return service.sync_providers(provider_id, force=force)

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=progress_console,
        transient=False,
    ) as display:
        task_id = display.add_task("Waiting for provider...", total=None)
        last_phase: str | None = None

        def report(event: SyncProgress) -> None:
            nonlocal last_phase
            label = _sync_progress_label(event)
            if event.phase in {"complete", "unchanged", "failed"}:
                display.update(task_id, description=label)
                last_phase = event.phase
                return
            if event.phase != last_phase:
                display.reset(
                    task_id,
                    start=False,
                    total=event.total,
                    completed=event.completed or 0,
                    description=label,
                )
            else:
                display.update(
                    task_id,
                    completed=event.completed or 0,
                    description=label,
                )
            last_phase = event.phase

        return service.sync_providers(provider_id, force=force, progress=report)


def _run_interactive_sync(
    ctx: typer.Context, provider_id: str | None = None, *, force: bool = False
) -> bool:
    try:
        with _open_service(ctx) as service:
            results = _sync_with_progress(service, provider_id, force=force)
    except ProviderSyncFailures as exc:
        _render_sync_results(exc.results)
        for failure in exc.failures:
            typer.echo(f"{failure.provider_id}: {failure.safe_diagnostic}", err=True)
        typer.echo(
            f"Sync incomplete: {len(exc.failures)} provider(s) failed.", err=True
        )
        return False
    except (ProviderError, ValueError) as exc:
        typer.echo(f"Sync failed: {exc}", err=True)
        return False
    _render_sync_results(results)
    typer.echo("Sync complete.")
    return True


def _interactive_provider_selection(ctx: typer.Context) -> str | None:
    with _open_service(ctx) as service:
        statuses = service.provider_statuses()
    if not statuses:
        typer.echo("No providers are configured.")
        return None
    typer.echo("Providers:")
    for index, status in enumerate(statuses, start=1):
        enabled = "enabled" if status.enabled else "disabled"
        typer.echo(
            f"{index}. {status.provider_id}: "
            f"{sanitize_description(status.display_name)} ({enabled})"
        )
    choice = typer.prompt("Provider number or ID (blank to cancel)", default="").strip()
    if not choice:
        return None
    if choice.isdecimal():
        index = int(choice) - 1
        if 0 <= index < len(statuses):
            return statuses[index].provider_id
    for status in statuses:
        if choice == status.provider_id:
            return status.provider_id
    typer.echo("Choose a displayed provider number or ID.", err=True)
    return None


def _interactive_sync_menu(ctx: typer.Context) -> None:
    choices = (
        "1 Sync all enabled providers",
        "2 Sync selected provider",
        "3 Force sync",
        "4 Show sync status",
        "5 Back",
    )
    while True:
        typer.echo("Sync catalogue")
        typer.echo("\n".join(choices))
        try:
            choice = typer.prompt("Choose an option", default="5").strip()
            if choice in {"5", "b", "back"}:
                return
            if choice == "1":
                _run_interactive_sync(ctx)
            elif choice == "2":
                provider_id = _interactive_provider_selection(ctx)
                if provider_id is not None:
                    _run_interactive_sync(ctx, provider_id)
            elif choice == "3":
                force_scope = (
                    typer.prompt(
                        "Force all enabled (1), selected provider (2), or back (b)",
                        default="1",
                    )
                    .strip()
                    .casefold()
                )
                if force_scope == "b":
                    continue
                if force_scope == "1":
                    provider_id = None
                elif force_scope == "2":
                    provider_id = _interactive_provider_selection(ctx)
                    if provider_id is None:
                        continue
                else:
                    typer.echo("Choose 1, 2, or b.", err=True)
                    continue
                if typer.confirm(
                    "Force sync may bypass provider freshness checks. Continue?",
                    default=False,
                ):
                    _run_interactive_sync(ctx, provider_id, force=True)
                else:
                    typer.echo("Force sync cancelled.")
            elif choice == "4":
                with _open_service(ctx) as service:
                    statuses = service.provider_statuses()
                if not statuses:
                    typer.echo("No providers are configured.")
                for status in statuses:
                    _render_provider_status(status)
            else:
                typer.echo("Choose a displayed number.", err=True)
        except (Abort, EOFError, KeyboardInterrupt):
            typer.echo("Cancelled.")
            return
        try:
            typer.prompt("Press Enter to return to sync menu", default="")
        except (Abort, EOFError, KeyboardInterrupt):
            return


def _interactive_show_providers(ctx: typer.Context) -> None:
    with _open_service(ctx) as service:
        statuses = service.provider_statuses()
    if not statuses:
        typer.echo("No providers are configured.")
        return
    for status in statuses:
        _render_provider_status(status)


def _interactive_selected_provider_status(
    ctx: typer.Context, provider_id: str
) -> ProviderStatus | None:
    with _open_service(ctx) as service:
        return next(
            (
                status
                for status in service.provider_statuses()
                if status.provider_id == provider_id
            ),
            None,
        )


def _interactive_add_opds_provider(ctx: typer.Context) -> None:
    try:
        url = typer.prompt("Public OPDS feed URL").strip()
        if not url:
            typer.echo("Provider addition cancelled.")
            return
        version_value = OPDSVersion(
            typer.prompt("OPDS version (1.2 or 2.0)", default="2.0").strip()
        )
        provider_id = typer.prompt(
            "Provider ID (blank for automatic)", default=""
        ).strip()
        display_name = typer.prompt("Display name (blank for ID)", default="").strip()
        allow_http = False
        if urlsplit(url).scheme.casefold() == "http":
            allow_http = typer.confirm(
                "Allow HTTP for this loopback feed?", default=False
            )
        with _open_service(ctx) as service:
            status = service.add_opds_provider(
                url,
                provider_id=provider_id or None,
                display_name=display_name or None,
                version=version_value,
                allow_http=allow_http,
            )
        typer.echo(f"Added {status.provider_id} ({status.version}).")
        _interactive_show_providers(ctx)
    except (Abort, EOFError, KeyboardInterrupt):
        typer.echo("Provider addition cancelled.")
    except (ProviderError, ValueError) as exc:
        typer.echo(str(exc), err=True)


def _interactive_toggle_provider(ctx: typer.Context) -> None:
    provider_id = _interactive_provider_selection(ctx)
    if provider_id is None:
        return
    status = _interactive_selected_provider_status(ctx, provider_id)
    if status is None:
        typer.echo(f"Provider {provider_id!r} is not registered.", err=True)
        return
    enabled = not status.enabled
    action = "Enable" if enabled else "Disable"
    if not typer.confirm(
        f"{action} {sanitize_description(status.display_name)}?", default=False
    ):
        typer.echo("Provider change cancelled.")
        return
    with _open_service(ctx) as service:
        changed = service.set_provider_enabled(provider_id, enabled)
    if not changed:
        typer.echo(f"Provider {provider_id!r} is not registered.", err=True)
        return
    typer.echo(f"{action}d provider {provider_id}.")
    _interactive_show_providers(ctx)


def _interactive_remove_provider(ctx: typer.Context) -> None:
    provider_id = _interactive_provider_selection(ctx)
    if provider_id is None:
        return
    status = _interactive_selected_provider_status(ctx, provider_id)
    if status is None:
        typer.echo(f"Provider {provider_id!r} is not registered.", err=True)
        return
    if status.kind == "builtin":
        typer.echo("Built-in providers cannot be removed; disable them instead.")
        return
    if not typer.confirm(
        "Removal disables this provider and retains catalogue metadata, "
        "downloaded books, and audiobooks. Continue?",
        default=False,
    ):
        typer.echo("Provider removal cancelled.")
        return
    with _open_service(ctx) as service:
        removed = service.remove_provider(provider_id)
    if not removed:
        typer.echo(f"Provider {provider_id!r} is not registered.", err=True)
        return
    typer.echo(
        f"Disabled provider {provider_id}. Catalogue metadata, "
        "downloaded books, and audiobooks were retained."
    )
    _interactive_show_providers(ctx)


def _interactive_provider_menu(ctx: typer.Context) -> None:
    choices = (
        "1 List providers and sync status",
        "2 Add OPDS provider",
        "3 Enable / disable provider",
        "4 Sync provider",
        "5 Remove provider",
        "6 Back",
    )
    while True:
        typer.echo("Providers")
        typer.echo("\n".join(choices))
        try:
            choice = typer.prompt("Choose an option", default="6").strip()
            if choice in {"6", "b", "back"}:
                return
            if choice == "1":
                _interactive_show_providers(ctx)
            elif choice == "2":
                _interactive_add_opds_provider(ctx)
            elif choice == "3":
                _interactive_toggle_provider(ctx)
            elif choice == "4":
                provider_id = _interactive_provider_selection(ctx)
                if provider_id is not None:
                    _run_interactive_sync(ctx, provider_id)
            elif choice == "5":
                _interactive_remove_provider(ctx)
            else:
                typer.echo("Choose a displayed number.", err=True)
        except (Abort, EOFError, KeyboardInterrupt):
            typer.echo("Cancelled.")
            return
        except (ProviderError, ValueError) as exc:
            typer.echo(str(exc), err=True)
        try:
            typer.prompt("Press Enter to return to provider menu", default="")
        except (Abort, EOFError, KeyboardInterrupt):
            return


def _interactive_downloaded_books(ctx: typer.Context) -> None:
    try:
        with _open_service(ctx) as service:
            books = service.downloaded_books()
        if not books:
            typer.echo("No locally downloaded books.")
            return
        typer.echo("Downloaded books:")
        for index, book in enumerate(books, start=1):
            typer.echo(
                f"{index}. {sanitize_description(str(book['title']))} "
                f"({sanitize_description(str(book['book_id']))})"
            )
        choice = typer.prompt("Book number, or 0 to return", default="0").strip()
        if choice in {"0", "b", "back"}:
            return
        try:
            index = int(choice) - 1
        except ValueError:
            typer.echo("Choose a displayed book number.", err=True)
            return
        if not 0 <= index < len(books):
            typer.echo("Selection is outside the displayed books.", err=True)
            return
        _interactive_convert_download(ctx, books[index])
    except (Abort, EOFError, KeyboardInterrupt):
        return
    except (ProviderError, ValueError) as exc:
        typer.echo(str(exc), err=True)


def _interactive_convert_download(
    ctx: typer.Context, download: dict[str, object]
) -> None:
    from ttsforge_library.conversion import ConversionError

    acquisition_id = str(download["acquisition_id"])
    source_path = str(download["local_path"])
    try:
        with _open_service(ctx) as service:
            settings = service.settings()
            existing_editions = [
                edition
                for edition in service.audiobooks()
                if edition.get("acquisition_id") == acquisition_id
                and isinstance(edition.get("output_path"), str)
                and Path(str(edition["output_path"])).is_file()
            ]
        storage = settings["storage"]
        output_dir = (
            storage["audiobook_dir"] if isinstance(storage, dict) else "unknown"
        )
        typer.echo(f"Source: {sanitize_description(source_path)}")
        typer.echo(f"Output directory: {sanitize_description(str(output_dir))}")
        language = typer.prompt("Narration language").strip()
        engine_id = typer.prompt("TTSForge engine ID").strip()
        target_id = typer.prompt("TTSForge target/model ID").strip()
        voice_id = typer.prompt("TTSForge voice ID").strip()
        if not all((language, engine_id, target_id, voice_id)):
            typer.echo("Language, engine, target, and voice are required.", err=True)
            return
        typer.echo(
            f"Settings: language={language}, engine={engine_id}, "
            f"target={target_id}, voice={voice_id}"
        )
        for edition in existing_editions:
            typer.echo(f"Existing output: {edition['output_path']}")
        if existing_editions and not typer.confirm(
            "An output already exists. Reuse or replace this request?", default=False
        ):
            typer.echo(
                "Conversion cancelled. Existing output and source were preserved."
            )
            return
        with _open_service(ctx) as service:
            record = service.convert_download(
                acquisition_id,
                language=language,
                engine_id=engine_id,
                target_id=target_id,
                voice_id=voice_id,
            )
    except (Abort, EOFError, KeyboardInterrupt):
        typer.echo("Conversion cancelled. The source book was preserved.")
        return
    except ConversionError as exc:
        if isinstance(exc.__cause__, (ImportError, AttributeError)):
            typer.echo(
                "This TTSForge version is incompatible. Install "
                "ttsforge-library[conversion] with ttsforge>=0.5.4,<0.6. "
                f"Details: {exc.__cause__}",
                err=True,
            )
        else:
            typer.echo(f"Conversion failed: {exc}", err=True)
        return
    except (OSError, ProviderError, ValueError) as exc:
        typer.echo(f"Conversion failed: {exc}", err=True)
        return
    typer.echo(f"Audiobook edition {record['provisional_request_id']}")
    typer.echo(f"Status: {record['status']}")
    typer.echo(f"Output: {record['output_path']}")
    with _open_service(ctx) as service:
        editions = tuple(
            edition
            for edition in service.audiobooks()
            if edition.get("acquisition_id") == acquisition_id
        )
    _render_rows(editions, "No audiobook editions are recorded for this book.")


def _interactive_menu(ctx: typer.Context) -> None:
    choices = (
        "1 Sync catalogue",
        "2 Search",
        "3 Browse",
        "4 Downloaded books",
        "5 Audiobooks",
        "6 Providers",
        "7 Settings",
        "8 Exit",
    )
    while True:
        typer.echo("TTSForge Library")
        typer.echo("\n".join(choices))
        try:
            choice = typer.prompt("Choose an option", default="8").strip()
        except (Abort, EOFError, KeyboardInterrupt):
            typer.echo("Cancelled.")
            return
        if choice in {"8", "q", "quit", "exit"}:
            return
        if choice == "1":
            _interactive_sync_menu(ctx)
            continue
        if choice == "6":
            _interactive_provider_menu(ctx)
            continue
        if choice == "4":
            _interactive_downloaded_books(ctx)
            continue
        if choice in {"2", "3"}:
            _interactive_search(ctx, browse=choice == "3")
            continue
        try:
            with _open_service(ctx) as service:
                if choice == "5":
                    _render_rows(
                        service.audiobooks(), "No audiobook editions are recorded."
                    )
                elif choice == "7":
                    current = service.settings()
                    typer.echo(json.dumps(current, ensure_ascii=False, indent=2))
                else:
                    typer.echo("Choose a displayed number.", err=True)
        except (ProviderError, ValueError) as exc:
            typer.echo(str(exc), err=True)
        try:
            typer.prompt("Press Enter to return to the menu", default="")
        except (Abort, EOFError, KeyboardInterrupt):
            return


def _interactive_search(ctx: typer.Context, *, browse: bool) -> None:
    try:
        query = (
            ""
            if browse
            else typer.prompt("Search title, author, or subject", default="")
        )
        provider_id = (
            typer.prompt("Provider ID (blank for all)", default="").strip() or None
        )
        request = SearchRequest(
            query=query,
            provider_id=provider_id,
            sort_by="title" if browse else "relevance",
            limit=20,
        )
        with _open_service(ctx) as service:
            catalogue_status = service.catalogue_status()
            page = service.search(request)
        first_run_sync = False
        if not catalogue_status.initialized:
            with _open_service(ctx) as service:
                enabled_providers = [
                    status for status in service.provider_statuses() if status.enabled
                ]
            if not enabled_providers:
                typer.echo(
                    "Local catalogue metadata is unavailable and no providers are "
                    "enabled. Manage providers in Providers."
                )
                return
            if not typer.confirm(
                "Local catalogue metadata is unavailable. Sync enabled providers now?",
                default=False,
            ):
                typer.echo(
                    "Local metadata is unavailable. Synchronization was not started."
                )
                return
            sync_succeeded = _run_interactive_sync(ctx)
            first_run_sync = True
            with _open_service(ctx) as service:
                catalogue_status = service.catalogue_status()
                page = service.search(request)
            if not sync_succeeded:
                typer.echo("Synchronization did not complete successfully.", err=True)
        offset = 0
        while True:
            _render_page(page)
            if first_run_sync and catalogue_status.book_count == 0:
                typer.echo(
                    "No books are available in the local catalogue "
                    "after synchronization."
                )
                return
            if not page.items:
                return
            choice = (
                typer.prompt(
                    "Enter a displayed number, n for next page, or b to return",
                    default="b",
                )
                .strip()
                .casefold()
            )
            if choice == "b":
                return
            if choice == "n":
                if page.has_more:
                    offset += page.limit
                    request = SearchRequest(
                        query=query,
                        provider_id=provider_id,
                        sort_by="title" if browse else "relevance",
                        limit=20,
                        offset=offset,
                    )
                    with _open_service(ctx) as service:
                        page = service.search(request)
                continue
            try:
                index = int(choice) - 1
            except ValueError:
                typer.echo("Choose a displayed number, n, or b.", err=True)
                continue
            if not 0 <= index < len(page.items):
                typer.echo("Selection is outside the displayed page.", err=True)
                continue
            selected = page.items[index]
            with _open_service(ctx) as service:
                book = service.get_book(selected.book_id)
                _render_book(book)
                typer.echo(
                    f"Local downloads: {len(service.downloads_for_book(book.book_id))}"
                )
                typer.echo(
                    f"Audiobook editions: {len(service.audiobooks(book.book_id))}"
                )
            action = typer.prompt("Enter d to download, or b to return", default="b")
            if action.strip().casefold() == "d":
                _interactive_download(ctx, selected.book_id)
    except (Abort, EOFError, KeyboardInterrupt):
        return
    except (ProviderError, ValueError) as exc:
        typer.echo(str(exc), err=True)


def _interactive_download(ctx: typer.Context, book_id: str) -> None:
    try:
        with _open_service(ctx) as service:
            book = service.book_for_acquisition(book_id)
            _render_book(book)
            variant_id = _select_variant(book, None, interactive=True)
            acknowledge = False
            if book.rights_status is RightsStatus.UNKNOWN:
                acknowledge = typer.confirm(
                    "Rights are unknown. Acknowledge before downloading?",
                    default=False,
                )
                if not acknowledge:
                    typer.echo("Download cancelled. No source was removed.")
                    return
            record = service.download_book(
                book_id,
                variant_id=variant_id,
                acknowledge_unknown_rights=acknowledge,
            )
        typer.echo(f"Downloaded {book_id} to {record.source_path}")
    except (Abort, EOFError):
        typer.echo("Download cancelled. No source was removed.")
    except (DownloadError, ProviderError, ValueError) as exc:
        typer.echo(str(exc), err=True)


def main() -> None:
    """Run the standalone TTSForge Library command."""
    app(prog_name="ttsforge-library")
