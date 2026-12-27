"""Deterministic offline catalogue search with bounded result pages."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Literal

from ttsforge_library.database import CatalogueDatabase
from ttsforge_library.models import RightsStatus, normalize_bcp47

_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_FTS_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_MAX_PAGE_SIZE = 100
_MAX_OFFSET = 1_000_000


@dataclass(frozen=True, slots=True)
class SearchRequest:
    query: str = ""
    provider_id: str | None = None
    language: str | None = None
    sort_by: Literal["relevance", "title", "popularity"] = "relevance"
    limit: int = 20
    offset: int = 0

    def __post_init__(self) -> None:
        query = self.query.strip()
        if len(query) > 256:
            raise ValueError("Search query must not exceed 256 characters.")
        object.__setattr__(self, "query", query)
        if self.provider_id is not None and not _PROVIDER_ID.fullmatch(
            self.provider_id
        ):
            raise ValueError("provider_id is invalid.")
        if self.language is not None:
            normalized = normalize_bcp47(self.language)
            if normalized is None:
                raise ValueError("language must be a valid BCP 47 tag.")
            object.__setattr__(self, "language", normalized)
        if self.sort_by not in {"relevance", "title", "popularity"}:
            raise ValueError(
                "sort_by must be 'relevance', 'title', or 'popularity'."
            )
        if type(self.limit) is not int or not 1 <= self.limit <= _MAX_PAGE_SIZE:
            raise ValueError(f"limit must be between 1 and {_MAX_PAGE_SIZE}.")
        if type(self.offset) is not int or not 0 <= self.offset <= _MAX_OFFSET:
            raise ValueError(f"offset must be between 0 and {_MAX_OFFSET}.")


@dataclass(frozen=True, slots=True)
class SearchHit:
    book_id: str
    provider_id: str
    external_id: str
    title: str
    subtitle: str | None
    description: str | None
    authors: tuple[str, ...]
    languages: tuple[str, ...]
    rights_status: RightsStatus
    provider_popularity: float | None
    score: float | None


@dataclass(frozen=True, slots=True)
class SearchPage:
    items: tuple[SearchHit, ...]
    total: int
    limit: int
    offset: int
    has_more: bool
    engine: Literal["fts5", "like", "browse"]


class CatalogueSearch:
    def __init__(self, database: CatalogueDatabase) -> None:
        self.database = database
        self._fts5_available = database.ensure_fts5()

    def search(self, request: SearchRequest) -> SearchPage:
        fts_query = build_fts_query(request.query)
        if not request.query:
            engine: Literal["fts5", "like", "browse"] = "browse"
        elif self._fts5_available and fts_query:
            engine = "fts5"
        else:
            engine = "like"
        with self.database.transaction() as connection:
            if engine == "fts5":
                total, rows = self._fts_search(connection, request, fts_query)
            else:
                total, rows = self._basic_search(connection, request)
            items = self._hydrate(connection, rows)
        return SearchPage(
            items=items,
            total=total,
            limit=request.limit,
            offset=request.offset,
            has_more=request.offset + len(items) < total,
            engine=engine,
        )

    @staticmethod
    def _filters(request: SearchRequest) -> tuple[list[str], list[object]]:
        clauses = ["b.in_catalogue = 1"]
        parameters: list[object] = []
        if request.provider_id is not None:
            clauses.append("b.provider_id = ?")
            parameters.append(request.provider_id)
        if request.language is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM book_languages AS bl "
                "WHERE bl.book_id = b.book_id AND bl.normalized_tag = ?)"
            )
            parameters.append(request.language)
        return clauses, parameters

    def _fts_search(
        self,
        connection: sqlite3.Connection,
        request: SearchRequest,
        fts_query: str,
    ) -> tuple[int, list[sqlite3.Row]]:
        clauses, parameters = self._filters(request)
        clauses.insert(0, "books_fts MATCH ?")
        parameters.insert(0, fts_query)
        where_clause = " AND ".join(clauses)
        total = int(
            connection.execute(
                """SELECT COUNT(*)
                   FROM books_fts JOIN books AS b ON b.book_id = books_fts.book_id
                   WHERE """ + where_clause,
                parameters,
            ).fetchone()[0]
        )
        score = "bm25(books_fts) AS score, " if request.sort_by == "relevance" else ""
        if request.sort_by == "relevance":
            ordering = "score ASC, b.title COLLATE NOCASE ASC, b.book_id ASC"
        elif request.sort_by == "popularity":
            ordering = (
                "(b.provider_popularity IS NULL) ASC, "
                "b.provider_popularity DESC, b.title COLLATE NOCASE ASC, b.book_id ASC"
            )
        else:
            ordering = "b.title COLLATE NOCASE ASC, b.book_id ASC"
        rows = connection.execute(
            f"""SELECT {score}b.book_id, b.provider_id, b.external_id, b.title,
                       b.subtitle, b.description, b.rights_status,
                       b.provider_popularity
                FROM books_fts JOIN books AS b ON b.book_id = books_fts.book_id
                WHERE {where_clause}
                ORDER BY {ordering}
                LIMIT ? OFFSET ?""",
            (*parameters, request.limit, request.offset),
        ).fetchall()
        return total, rows

    def _basic_search(
        self, connection: sqlite3.Connection, request: SearchRequest
    ) -> tuple[int, list[sqlite3.Row]]:
        clauses, parameters = self._filters(request)
        if request.query:
            pattern = f"%{_escape_like(request.query)}%"
            clauses.append(
                "(b.title LIKE ? ESCAPE '\\' "
                "OR COALESCE(b.subtitle, '') LIKE ? ESCAPE '\\' "
                "OR COALESCE(b.description, '') LIKE ? ESCAPE '\\' "
                "OR b.subjects_json LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM book_contributors AS bc "
                "JOIN contributors AS c ON c.contributor_id = bc.contributor_id "
                "WHERE bc.book_id = b.book_id AND c.name LIKE ? ESCAPE '\\'))"
            )
            parameters.extend([pattern] * 5)
        where_clause = " AND ".join(clauses)
        total = int(
            connection.execute(
                f"SELECT COUNT(*) FROM books AS b WHERE {where_clause}", parameters
            ).fetchone()[0]
        )
        if request.sort_by == "relevance" and request.query:
            escaped_prefix = f"{_escape_like(request.query)}%"
            ordering = (
                "CASE WHEN lower(b.title) = lower(?) THEN 0 "
                "WHEN lower(b.title) LIKE lower(?) ESCAPE '\\' THEN 1 ELSE 2 END, "
                "b.title COLLATE NOCASE ASC, b.book_id ASC"
            )
            ordering_parameters: tuple[object, ...] = (request.query, escaped_prefix)
        elif request.sort_by == "popularity":
            ordering = (
                "(b.provider_popularity IS NULL) ASC, "
                "b.provider_popularity DESC, b.title COLLATE NOCASE ASC, b.book_id ASC"
            )
            ordering_parameters = ()
        else:
            ordering = "b.title COLLATE NOCASE ASC, b.book_id ASC"
            ordering_parameters = ()
        rows = connection.execute(
            f"""SELECT b.book_id, b.provider_id, b.external_id, b.title,
                       b.subtitle, b.description, b.rights_status,
                       b.provider_popularity
                FROM books AS b
                WHERE {where_clause}
                ORDER BY {ordering}
                LIMIT ? OFFSET ?""",
            (*parameters, *ordering_parameters, request.limit, request.offset),
        ).fetchall()
        return total, rows

    @staticmethod
    def _hydrate(
        connection: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> tuple[SearchHit, ...]:
        if not rows:
            return ()
        book_ids = [row["book_id"] for row in rows]
        placeholders = ", ".join("?" for _ in book_ids)
        authors: dict[str, list[str]] = {book_id: [] for book_id in book_ids}
        languages: dict[str, list[str]] = {book_id: [] for book_id in book_ids}
        for row in connection.execute(
            f"""SELECT bc.book_id, c.name
                FROM book_contributors AS bc
                JOIN contributors AS c ON c.contributor_id = bc.contributor_id
                WHERE bc.book_id IN ({placeholders})
                ORDER BY bc.book_id, bc.position""",
            book_ids,
        ):
            authors[row["book_id"]].append(row["name"])
        for row in connection.execute(
            f"""SELECT book_id, normalized_tag FROM book_languages
                WHERE book_id IN ({placeholders}) AND normalized_tag IS NOT NULL
                ORDER BY book_id, position""",
            book_ids,
        ):
            languages[row["book_id"]].append(row["normalized_tag"])
        return tuple(
            SearchHit(
                book_id=row["book_id"],
                provider_id=row["provider_id"],
                external_id=row["external_id"],
                title=row["title"],
                subtitle=row["subtitle"],
                description=row["description"],
                authors=tuple(authors[row["book_id"]]),
                languages=tuple(languages[row["book_id"]]),
                rights_status=RightsStatus(row["rights_status"]),
                provider_popularity=row["provider_popularity"],
                score=float(row["score"]) if "score" in row.keys() else None,
            )
            for row in rows
        )


def build_fts_query(query: str) -> str:
    """Turn plain user text into quoted FTS terms, never FTS operators."""
    return " AND ".join(f'"{token}"' for token in _FTS_TOKEN.findall(query))


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
