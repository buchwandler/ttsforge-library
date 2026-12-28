"""TTSForge conversion orchestration and local edition lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from ttsforge_library.config import StorageConfig
from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.editions import (
    AcquisitionIdentity,
    EditionIdentity,
    VoiceIdentity,
)


class ConversionError(RuntimeError):
    """A TTSForge edition could not be created or verified."""


@dataclass(frozen=True, slots=True)
class ConversionOptions:
    acquisition_id: str
    language: str
    engine_id: str
    target_id: str
    voice_id: str
    speech_profile: Path | None = None
    chapters: str | None = None
    bitrate: str | None = None
    pause_timing: Literal["fixed", "natural", "engaging"] | None = None

    def __post_init__(self) -> None:
        for name in (
            "acquisition_id",
            "language",
            "engine_id",
            "target_id",
            "voice_id",
        ):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be empty.")


@dataclass(frozen=True, slots=True)
class CoreConversionRequest:
    source: Path
    project: Path
    output: Path
    language: str
    engine_id: str
    target_id: str
    voice_id: str
    speech_profile: Path | None
    chapters: str | None
    bitrate: str | None
    pause_timing: Literal["fixed", "natural", "engaging"] | None
    replace_output: bool
    retention_policy: Literal["final"] = "final"


class CoreConversionBoundary(Protocol):
    def prepare(self, request: CoreConversionRequest) -> object: ...

    def execute(self, prepared: object) -> object: ...

    def output_path(self, result: object) -> Path: ...


BoundaryFactory = Callable[[], CoreConversionBoundary]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _installed_core_version() -> str:
    try:
        return version("ttsforge")
    except PackageNotFoundError as exc:
        raise ConversionError(
            "TTSForge is not installed. Install ttsforge-library[conversion]."
        ) from exc


def _plain_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain_json(nested) for key, nested in value.items()}
    if isinstance(value, tuple):
        return [_plain_json(nested) for nested in value]
    return value


def _json(value: object) -> str:
    return json.dumps(
        _plain_json(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


@contextmanager
def _edition_lock(lock_root: Path, edition_id: str) -> Iterator[None]:
    if lock_root.is_symlink():
        raise ConversionError("The edition lock directory must not be a symbolic link.")
    lock_root.mkdir(parents=True, exist_ok=True)
    resolved_root = lock_root.resolve()
    if not resolved_root.is_relative_to(lock_root.parent.resolve()):
        raise ConversionError(
            "The edition lock directory resolves outside project storage."
        )
    lock_path = resolved_root / f"{edition_id}.lock"
    if lock_path.is_symlink():
        raise ConversionError("The edition lock file must not be a symbolic link.")
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            msvcrt_api = cast(Any, msvcrt)

            lock_file.seek(0)
            if not lock_file.read(1):
                lock_file.write(bytes(1))
                lock_file.flush()
            lock_file.seek(0)
            try:
                msvcrt_api.locking(lock_file.fileno(), msvcrt_api.LK_NBLCK, 1)
            except OSError as exc:
                raise ConversionError(
                    "This audiobook edition is already running."
                ) from exc
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt_api.locking(lock_file.fileno(), msvcrt_api.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ConversionError(
                    "This audiobook edition is already running."
                ) from exc
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


class TTSForgeBoundary:
    """Lazy adapter around TTSForge's public application conversion API."""

    def __init__(self) -> None:
        self._coordinator: Any = None

    def prepare(self, request: CoreConversionRequest) -> object:
        from ttsforge.application import (
            AudiobookApplicationService,
            AudiobookRequest,
            CatalogApplicationService,
            ConversionCoordinator,
            InputOverrides,
        )
        from ttsforge.readio_backend import ReadioBackend, create_readio

        backend = ReadioBackend(create_readio())
        audiobook = AudiobookApplicationService(backend)
        catalog = CatalogApplicationService(backend)
        self._coordinator = ConversionCoordinator(audiobook, catalog)
        core_request = AudiobookRequest(
            source=request.source,
            project=request.project,
            output=request.output,
            language=request.language,
            engine=request.engine_id,
            target=request.target_id,
            voice=request.voice_id,
            speech_profile=request.speech_profile,
            chapters=request.chapters,
            bitrate=request.bitrate,
            pause_timing=request.pause_timing,
            spacy="off",
            retention_policy=request.retention_policy,
            replace_output=request.replace_output,
        )
        overrides = InputOverrides(
            frozenset(
                {
                    "chapters",
                    "output",
                    "language",
                    "engine",
                    "target",
                    "voice",
                    "speech_profile",
                    "bitrate",
                    "pause_timing",
                    "spacy",
                }
            )
        )
        return self._coordinator.prepare(core_request, overrides)

    def execute(self, prepared: object) -> object:
        if self._coordinator is None:
            raise ConversionError("TTSForge conversion was not prepared.")
        result = self._coordinator.execute(prepared)
        self._coordinator.inspect_completion(prepared)
        return result

    @staticmethod
    def output_path(result: object) -> Path:
        output = getattr(result, "output", None)
        if not isinstance(output, Path):
            raise ConversionError("TTSForge did not return a verified output path.")
        return output


class AudiobookConversionService:
    """Persist and run isolated editions for locally downloaded EPUBs."""

    def __init__(
        self,
        database: CatalogueDatabase,
        storage: StorageConfig,
        *,
        boundary_factory: BoundaryFactory = TTSForgeBoundary,
        core_version: str | None = None,
    ) -> None:
        self._database = database
        self._storage = storage
        self._boundary_factory = boundary_factory
        self._core_version = core_version

    def convert(self, options: ConversionOptions) -> dict[str, object]:
        source_row = self._download_row(options.acquisition_id)
        source = Path(str(source_row["local_path"]))
        ebook_root = self._storage.ebook_dir.resolve()
        if not source.resolve().is_relative_to(ebook_root):
            raise ConversionError(
                "The downloaded EPUB is outside managed ebook storage."
            )
        if not source.is_file():
            self._set_download_status(options.acquisition_id, "missing")
            raise ConversionError(
                "The downloaded EPUB is missing. Download it again first."
            )
        if _digest(source) != source_row["source_sha256"]:
            self._set_download_status(options.acquisition_id, "corrupt")
            raise ConversionError(
                "The downloaded EPUB no longer matches its recorded hash."
            )
        profile_path = options.speech_profile
        profile_hash: str | None = None
        if profile_path is not None:
            profile_path = profile_path.expanduser().resolve()
            if not profile_path.is_file():
                raise ConversionError("The speech profile file was not found.")
            profile_hash = _digest(profile_path)

        core_version = self._core_version or _installed_core_version()
        acquisition = AcquisitionIdentity(
            provider_id=str(source_row["provider_id"]),
            external_id=str(source_row["external_id"]),
            variant_id=str(source_row["variant_id"]),
            source_sha256=str(source_row["source_sha256"]),
        )
        identity = EditionIdentity(
            acquisition=acquisition,
            core_version=core_version,
            language=options.language,
            voice=VoiceIdentity(
                engine_id=options.engine_id,
                model_id=options.target_id,
                voice_id=options.voice_id,
            ),
            narration_profile_sha256=profile_hash,
            chapter_selection=(options.chapters,) if options.chapters else (),
            render_settings={
                key: value
                for key, value in (
                    ("bitrate", options.bitrate),
                    ("pause_timing", options.pause_timing),
                    ("output_format", "m4b"),
                    ("retention_policy", "final"),
                )
                if value is not None
            },
        )
        return self._convert_edition(
            identity=identity,
            source=source,
            options=options,
            profile_path=profile_path,
            profile_hash=profile_hash,
        )

    def _convert_edition(
        self,
        *,
        identity: EditionIdentity,
        source: Path,
        options: ConversionOptions,
        profile_path: Path | None,
        profile_hash: str | None,
    ) -> dict[str, object]:
        request_id = identity.provisional_request_id
        project = self._storage.project_dir / request_id
        output = self._storage.audiobook_dir / f"{request_id}.m4b"
        with _edition_lock(self._storage.project_dir / ".locks", request_id):
            existing = self._existing_edition(request_id)
            if existing is not None and existing["status"] == "complete":
                completed_output = Path(str(existing["output_path"] or ""))
                if self._verified_output(completed_output, existing["output_sha256"]):
                    return existing
                self._set_status(request_id, "missing", error_code="output_missing")

            self._upsert_edition(identity, project, output)
            request = CoreConversionRequest(
                source=source,
                project=project,
                output=output,
                language=options.language,
                engine_id=options.engine_id,
                target_id=options.target_id,
                voice_id=options.voice_id,
                speech_profile=profile_path,
                chapters=options.chapters,
                bitrate=options.bitrate,
                pause_timing=options.pause_timing,
                replace_output=existing is not None,
            )
            try:
                self._set_status(request_id, "configuring")
                boundary = self._boundary_factory()
                prepared = boundary.prepare(request)
                self._set_status(request_id, "rendering_exporting")
                result = boundary.execute(prepared)
                actual_output = boundary.output_path(result)
                if actual_output.resolve() != output.resolve():
                    raise ConversionError(
                        "TTSForge returned an unexpected output path."
                    )
                if not actual_output.is_file() or actual_output.is_symlink():
                    self._set_status(request_id, "missing", error_code="output_missing")
                    raise ConversionError(
                        "TTSForge reported success but the M4B output is missing."
                    )
                if actual_output.stat().st_size == 0:
                    self._set_status(request_id, "missing", error_code="output_empty")
                    raise ConversionError(
                        "TTSForge reported success but the M4B output is empty."
                    )
                if profile_path is not None and _digest(profile_path) != profile_hash:
                    raise ConversionError(
                        "The speech profile changed during conversion."
                    )
                output_sha256 = _digest(actual_output)
            except KeyboardInterrupt:
                self._set_status(request_id, "cancelled", error_code="cancelled")
                raise
            except Exception as exc:
                current = self._existing_edition(request_id)
                if current is None or current["status"] != "missing":
                    self._set_status(
                        request_id,
                        "failed",
                        error_code="conversion_failed",
                        safe_diagnostic=type(exc).__name__,
                    )
                raise ConversionError(f"TTSForge conversion failed: {exc}") from exc

            self._complete(request_id, output, output_sha256)
            record = self._existing_edition(request_id)
            if record is None:
                raise ConversionError("Completed edition was not persisted.")
            return record

    def _download_row(self, acquisition_id: str) -> Mapping[str, object]:
        with self._database.connection() as connection:
            row = connection.execute(
                """SELECT d.acquisition_id, d.source_sha256, d.local_path, d.status,
                          a.variant_id, b.provider_id, b.external_id
                   FROM downloads AS d
                   JOIN acquisitions AS a ON a.variant_key = d.variant_key
                   JOIN books AS b ON b.book_id = a.book_id
                   WHERE d.acquisition_id = ?""",
                (acquisition_id,),
            ).fetchone()
        if row is None:
            raise ConversionError(f"Download {acquisition_id!r} was not found.")
        if row["status"] != "downloaded":
            raise ConversionError(
                "The selected download is not available for conversion."
            )
        return dict(row)

    def _set_download_status(self, acquisition_id: str, status: str) -> None:
        with self._database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE downloads SET status = ? WHERE acquisition_id = ?",
                (status, acquisition_id),
            )

    def _existing_edition(self, request_id: str) -> dict[str, object] | None:
        with self._database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM editions WHERE provisional_request_id = ?", (request_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def _upsert_edition(
        self, identity: EditionIdentity, project: Path, output: Path
    ) -> None:
        now = _now()
        with self._database.transaction(immediate=True) as connection:
            connection.execute(
                """INSERT INTO editions(
                       provisional_request_id, acquisition_id, source_sha256,
                       core_version, language, engine_id, engine_version, model_id,
                       model_version, voice_id, voice_version,
                       narration_profile_sha256, speech_replacements_sha256,
                       chapter_selection_json, pause_configuration_json,
                       render_settings_json, status, project_path, output_path,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                             'planned', ?, ?, ?, ?)
                   ON CONFLICT(provisional_request_id) DO UPDATE SET
                       status = 'planned', project_path = excluded.project_path,
                       output_path = excluded.output_path, output_sha256 = NULL,
                       updated_at = excluded.updated_at, error_code = NULL,
                       safe_diagnostic = NULL, cleanup_status = NULL""",
                (
                    identity.provisional_request_id,
                    identity.acquisition.acquisition_id,
                    identity.acquisition.source_sha256,
                    identity.core_version,
                    identity.language,
                    identity.voice.engine_id,
                    identity.voice.engine_version,
                    identity.voice.model_id,
                    identity.voice.model_version,
                    identity.voice.voice_id,
                    identity.voice.voice_version,
                    identity.narration_profile_sha256,
                    identity.speech_replacements_sha256,
                    _json(identity.chapter_selection),
                    _json(identity.pause_configuration),
                    _json(identity.render_settings),
                    str(project),
                    str(output),
                    now,
                    now,
                ),
            )

    def _set_status(
        self,
        request_id: str,
        status: str,
        *,
        error_code: str | None = None,
        safe_diagnostic: str | None = None,
    ) -> None:
        with self._database.transaction(immediate=True) as connection:
            connection.execute(
                """UPDATE editions SET status = ?, updated_at = ?, error_code = ?,
                          safe_diagnostic = ? WHERE provisional_request_id = ?""",
                (status, _now(), error_code, safe_diagnostic, request_id),
            )

    def _complete(self, request_id: str, output: Path, output_sha256: str) -> None:
        with self._database.transaction(immediate=True) as connection:
            connection.execute(
                """UPDATE editions SET status = 'complete', output_path = ?,
                          output_sha256 = ?, updated_at = ?, error_code = NULL,
                          safe_diagnostic = NULL, cleanup_status = 'core-managed'
                   WHERE provisional_request_id = ?""",
                (str(output), output_sha256, _now(), request_id),
            )

    @staticmethod
    def _verified_output(path: Path, recorded_hash: object) -> bool:
        if (
            not path.is_file()
            or path.is_symlink()
            or not isinstance(recorded_hash, str)
        ):
            return False
        return _digest(path) == recorded_hash
