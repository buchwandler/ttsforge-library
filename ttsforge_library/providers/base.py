"""Provider interfaces and safe errors shared by catalogue adapters."""

from __future__ import annotations

from typing import Protocol

from ttsforge_library.models import BookRecord
from ttsforge_library.sync import SyncSnapshot


class ProviderError(RuntimeError):
    """A provider failure with a non-sensitive diagnostic."""

    def __init__(self, provider_id: str, error_code: str, message: str) -> None:
        super().__init__(message)
        self.provider_id = provider_id
        self.error_code = error_code
        self.safe_diagnostic = message


class CatalogueProvider(Protocol):
    provider_id: str
    display_name: str

    def fetch_catalogue(
        self, *, etag: str | None = None, last_modified: str | None = None
    ) -> SyncSnapshot: ...

    def get_book(self, external_id: str) -> BookRecord: ...
