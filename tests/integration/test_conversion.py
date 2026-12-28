from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from ttsforge_library.config import StorageConfig
from ttsforge_library.conversion import (
    AudiobookConversionService,
    ConversionError,
    ConversionOptions,
    CoreConversionRequest,
)
from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.editions import AcquisitionIdentity
from ttsforge_library.models import AcquisitionVariant, BookRecord
from ttsforge_library.sync import (
    CatalogueSynchronizer,
    SyncSnapshot,
    acquisition_variant_key,
)


class FakeCore:
    def __init__(self) -> None:
        self.mode = "success"
        self.requests: list[CoreConversionRequest] = []
        self.execute_count = 0
        self.block = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def prepare(self, request: CoreConversionRequest) -> object:
        self.requests.append(request)
        return request

    def execute(self, prepared: object) -> object:
        self.execute_count += 1
        request = prepared
        assert isinstance(request, CoreConversionRequest)
        if self.block:
            self.entered.set()
            if not self.release.wait(timeout=5):
                raise RuntimeError("fixture core was not released")
        if self.mode == "failure":
            raise RuntimeError("fixture rendering failure")
        if self.mode == "cancel":
            raise KeyboardInterrupt
        if self.mode != "missing":
            request.output.parent.mkdir(parents=True, exist_ok=True)
            request.output.write_bytes(b"fixture verified m4b")
        return SimpleNamespace(output=request.output)

    @staticmethod
    def output_path(result: object) -> Path:
        output = cast(SimpleNamespace, result).output
        assert isinstance(output, Path)
        return output


def _fixture(
    tmp_path: Path,
) -> tuple[CatalogueDatabase, StorageConfig, str, Path, FakeCore]:
    database = CatalogueDatabase(tmp_path / "catalogue.sqlite3")
    database.migrate()
    root = tmp_path / "library"
    storage = StorageConfig(
        root_dir=root,
        ebook_dir=root / "ebooks",
        audiobook_dir=root / "audiobooks",
        project_dir=root / "projects",
        cover_cache_dir=root / "cache" / "covers",
        catalogue_path=database.path,
    )
    source = storage.ebook_dir / "gutenberg" / "42" / "fixture.epub"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"fixture epub source")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    book = BookRecord(
        provider_id="gutenberg",
        external_id="42",
        title="Fixture Book",
        acquisitions=(
            AcquisitionVariant(
                variant_id="epub-no-images",
                url="https://example.test/42.epub",
                media_type="application/epub+zip",
                format="epub",
                is_free=True,
                drm_free=True,
            ),
        ),
    )
    CatalogueSynchronizer(database).publish(
        SyncSnapshot(
            provider_id=book.provider_id,
            display_name="Fixture provider",
            records=(book,),
            is_complete=False,
        )
    )
    acquisition_id = AcquisitionIdentity(
        provider_id=book.provider_id,
        external_id=book.external_id,
        variant_id="epub-no-images",
        source_sha256=source_hash,
    ).acquisition_id
    with database.transaction(immediate=True) as connection:
        connection.execute(
            """INSERT INTO downloads(
                   acquisition_id, variant_key, source_sha256, local_path, size_bytes,
                   rights_acknowledged_at, downloaded_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                acquisition_id,
                acquisition_variant_key(book.book_id, "epub-no-images"),
                source_hash,
                str(source),
                source.stat().st_size,
                "2025-01-01T00:00:00+00:00",
                "2025-01-01T00:00:01+00:00",
            ),
        )
    return database, storage, acquisition_id, source, FakeCore()


def _options(
    acquisition_id: str,
    *,
    voice: str = "voice-a",
    profile: Path | None = None,
) -> ConversionOptions:
    return ConversionOptions(
        acquisition_id=acquisition_id,
        language="en-US",
        engine_id="kokoro",
        target_id="en-us-model",
        voice_id=voice,
        speech_profile=profile,
        bitrate="96k",
        pause_timing="engaging",
    )


def _service(
    database: CatalogueDatabase, storage: StorageConfig, core: FakeCore
) -> AudiobookConversionService:
    return AudiobookConversionService(
        database,
        storage,
        boundary_factory=lambda: core,
        core_version="0.5.4",
    )


def _edition(database: CatalogueDatabase) -> dict[str, object]:
    with database.connection() as connection:
        row = connection.execute("SELECT * FROM editions").fetchone()
    assert row is not None
    return dict(row)


def test_verified_output_is_recorded_and_core_owns_cleanup(tmp_path: Path) -> None:
    database, storage, acquisition_id, source, core = _fixture(tmp_path)

    record = _service(database, storage, core).convert(_options(acquisition_id))

    assert record["status"] == "complete"
    assert record["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    output = Path(str(record["output_path"]))
    assert output.is_file()
    assert record["output_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert record["cleanup_status"] == "core-managed"
    assert core.requests[0].retention_policy == "final"
    assert source.is_file()

    repeated = _service(database, storage, core).convert(_options(acquisition_id))
    assert repeated["provisional_request_id"] == record["provisional_request_id"]
    assert core.execute_count == 1


def test_different_voices_get_independent_projects_and_outputs(tmp_path: Path) -> None:
    database, storage, acquisition_id, _, core = _fixture(tmp_path)
    service = _service(database, storage, core)

    first = service.convert(_options(acquisition_id, voice="voice-a"))
    second = service.convert(_options(acquisition_id, voice="voice-b"))

    assert first["provisional_request_id"] != second["provisional_request_id"]
    assert first["project_path"] != second["project_path"]
    assert first["output_path"] != second["output_path"]
    assert core.execute_count == 2


def test_different_speech_profiles_get_independent_editions(tmp_path: Path) -> None:
    database, storage, acquisition_id, _, core = _fixture(tmp_path)
    service = _service(database, storage, core)
    first_profile = tmp_path / "first-profile.toml"
    second_profile = tmp_path / "second-profile.toml"
    first_profile.write_text("version = 1\\n", encoding="utf-8")
    second_profile.write_text("version = 2\\n", encoding="utf-8")

    first = service.convert(_options(acquisition_id, profile=first_profile))
    second = service.convert(_options(acquisition_id, profile=second_profile))

    assert first["provisional_request_id"] != second["provisional_request_id"]
    assert first["narration_profile_sha256"] != second["narration_profile_sha256"]
    assert core.requests[0].speech_profile == first_profile.resolve()
    assert core.requests[1].speech_profile == second_profile.resolve()


def test_same_edition_cannot_run_concurrently(tmp_path: Path) -> None:
    database, storage, acquisition_id, _, core = _fixture(tmp_path)
    core.block = True
    service = _service(database, storage, core)

    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(service.convert, _options(acquisition_id))
        assert core.entered.wait(timeout=5)
        with pytest.raises(ConversionError, match="already running"):
            service.convert(_options(acquisition_id))
        core.release.set()
        record = running.result(timeout=5)

    assert record["status"] == "complete"
    assert core.execute_count == 1


def test_failure_preserves_source_and_records_failed_state(tmp_path: Path) -> None:
    database, storage, acquisition_id, source, core = _fixture(tmp_path)
    core.mode = "failure"

    with pytest.raises(ConversionError, match="fixture rendering failure"):
        _service(database, storage, core).convert(_options(acquisition_id))

    record = _edition(database)
    assert record["status"] == "failed"
    assert record["error_code"] == "conversion_failed"
    assert source.is_file()


def test_cancellation_records_resumable_state_and_preserves_source(
    tmp_path: Path,
) -> None:
    database, storage, acquisition_id, source, core = _fixture(tmp_path)
    core.mode = "cancel"

    with pytest.raises(KeyboardInterrupt):
        _service(database, storage, core).convert(_options(acquisition_id))

    record = _edition(database)
    assert record["status"] == "cancelled"
    assert source.is_file()


def test_retry_resumes_the_same_isolated_project_after_failure(tmp_path: Path) -> None:
    database, storage, acquisition_id, source, core = _fixture(tmp_path)
    service = _service(database, storage, core)
    core.mode = "failure"
    with pytest.raises(ConversionError):
        service.convert(_options(acquisition_id))
    failed_request = core.requests[-1]

    core.mode = "success"
    record = service.convert(_options(acquisition_id))

    assert record["status"] == "complete"
    assert core.requests[-1].project == failed_request.project
    assert core.requests[-1].output == failed_request.output
    assert core.requests[-1].replace_output is True
    assert source.is_file()


def test_core_success_without_output_is_not_recorded_complete(tmp_path: Path) -> None:
    database, storage, acquisition_id, source, core = _fixture(tmp_path)
    core.mode = "missing"

    with pytest.raises(ConversionError, match="output is missing"):
        _service(database, storage, core).convert(_options(acquisition_id))

    record = _edition(database)
    assert record["status"] == "missing"
    assert record["error_code"] == "output_missing"
    assert record["output_sha256"] is None
    assert source.is_file()
