"""SQLite-backed implementation of the StateStore protocol."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import cast

from instagram_to_mealie._validation import (
    normalize_optional_str,
    normalize_utc,
    strip_non_empty,
    validate_min_int,
)
from instagram_to_mealie.exceptions import PostNotFoundError, StateError
from instagram_to_mealie.models import (
    BackfillState,
    PostSortField,
    PostStatus,
    RawPost,
    SortOrder,
    StoredPost,
)

_POST_COLUMNS = (
    "media_id, shortcode, url, author, caption, image_path, "
    "status, retry_count, last_error, mealie_slug, "
    "fetched_at, updated_at, next_retry_at"
)

_CREATE_POSTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS posts (
    media_id TEXT PRIMARY KEY,
    shortcode TEXT NOT NULL,
    url TEXT NOT NULL,
    author TEXT NOT NULL,
    caption TEXT NOT NULL,
    image_path TEXT,
    status TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    mealie_slug TEXT,
    fetched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    next_retry_at TEXT
);
"""

_CREATE_POSTS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_posts_status_fetched_next_retry
ON posts (status, fetched_at, next_retry_at);
"""

_CREATE_SYNC_STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    cursor TEXT NULL,
    completed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

_UPSERT_SYNC_STATE_SQL = """
INSERT INTO sync_state (key, cursor, completed, updated_at)
VALUES (?, ?, ?, ?)
ON CONFLICT(key) DO UPDATE SET
    cursor = excluded.cursor,
    completed = excluded.completed,
    updated_at = excluded.updated_at;
"""

_SORT_COLUMN_MAP: dict[PostSortField, str] = {
    PostSortField.FETCHED_AT: "fetched_at",
    PostSortField.UPDATED_AT: "updated_at",
    PostSortField.STATUS: "status",
    PostSortField.AUTHOR: "author",
    PostSortField.RETRY_COUNT: "retry_count",
}

_SORT_ORDER_MAP: dict[SortOrder, str] = {
    SortOrder.ASC: "ASC",
    SortOrder.DESC: "DESC",
}

_SEARCHABLE_COLUMNS = (
    "media_id",
    "shortcode",
    "author",
    "caption",
    "mealie_slug",
    "last_error",
)

_RESET_POST_SET_CLAUSE = (
    "status = ?, retry_count = 0, last_error = NULL, "
    "next_retry_at = NULL, mealie_slug = NULL, updated_at = ?"
)
_SQLITE_IN_CHUNK_SIZE = 500


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards (\\, %, _) using backslash as the escape character."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _format_utc(dt: datetime) -> str:
    """Format a datetime as a UTC ISO-8601 string with microsecond precision."""
    return normalize_utc(dt).isoformat(timespec="microseconds")


def _parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    return normalize_utc(datetime.fromisoformat(value))


def _now_utc() -> datetime:
    """Return the current UTC-aware datetime."""
    return datetime.now(UTC)


def _optional_str(value: object) -> str | None:
    """Convert a nullable SQLite column value to str or None."""
    return str(value) if value is not None else None


def _compute_retry_transition(
    current_retry_count: int,
    max_retries: int,
    retry_backoff_minutes: int,
    now_utc: datetime,
) -> tuple[PostStatus, int, datetime | None]:
    """Compute the next failure status, incremented retry count, and retry timestamp."""
    new_retry_count = current_retry_count + 1
    if new_retry_count > max_retries:
        return PostStatus.FAILED_PERMANENT, new_retry_count, None
    delay_minutes = retry_backoff_minutes * (2 ** (new_retry_count - 1))
    return PostStatus.FAILED, new_retry_count, now_utc + timedelta(minutes=delay_minutes)


class SqliteStateStore:
    """Persistent post state store backed by SQLite."""

    def __init__(self, db_path: Path | str) -> None:
        """Initialize the SQLite connection, WAL mode (for file DBs), and schema."""
        self._closed = True
        conn: sqlite3.Connection | None = None

        try:
            if str(db_path) == ":memory:":
                conn = sqlite3.connect(":memory:")
            else:
                file_path = Path(db_path)
                file_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(file_path)
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA journal_mode=WAL;")

            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(_CREATE_POSTS_TABLE_SQL)
                conn.execute(_CREATE_POSTS_INDEX_SQL)
                conn.execute(_CREATE_SYNC_STATE_TABLE_SQL)
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            raise StateError(f"Failed to initialize SQLite state store: {exc}") from exc

        self._conn = conn
        self._closed = False

    def __enter__(self) -> SqliteStateStore:
        """Enter the context manager and return this store instance."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the database connection upon exiting the context manager."""
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection safely and idempotently."""
        if not self._closed:
            try:
                self._conn.close()
            finally:
                self._closed = True

    def exists(self, media_id: str) -> bool:
        """Return True if a row with media_id exists regardless of status."""
        row = self._fetchone(
            "SELECT 1 FROM posts WHERE media_id = ? LIMIT 1;",
            (media_id,),
            f"Failed to check existence for media_id '{media_id}'",
        )
        return row is not None

    def known_media_ids(self) -> set[str]:
        """Return the set of all media_id values currently stored in posts."""
        rows = self._fetchall(
            "SELECT media_id FROM posts;",
            (),
            "Failed to list known media IDs",
        )
        return {str(row["media_id"]) for row in rows}

    def get(self, media_id: str) -> StoredPost | None:
        """Return the StoredPost for media_id, or None if not found."""
        row = self._fetchone(
            f"SELECT {_POST_COLUMNS} FROM posts WHERE media_id = ?;",
            (media_id,),
            f"Failed to fetch post '{media_id}'",
        )
        return self._row_to_stored_post(row) if row is not None else None

    def enqueue_new(self, post: RawPost) -> bool:
        """Insert a new post as PENDING if unseen; return True if inserted, else False."""
        now_str = _format_utc(_now_utc())
        fetched_str = _format_utc(post.fetched_at)
        image_path_str = str(post.image_path) if post.image_path is not None else None
        sql = f"""
            INSERT OR IGNORE INTO posts ({_POST_COLUMNS})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        params = (
            post.media_id,
            post.shortcode,
            post.url,
            post.author,
            post.caption,
            image_path_str,
            PostStatus.PENDING.value,
            0,
            None,
            None,
            fetched_str,
            now_str,
            None,
        )
        with self._transaction(f"Failed to enqueue post '{post.media_id}'") as conn:
            cursor = conn.execute(sql, params)
        return cursor.rowcount > 0

    def get_next_pending(self, now: datetime | None = None) -> StoredPost | None:
        """Return the earliest eligible PENDING or due FAILED post, or None."""
        effective_now = normalize_utc(now) if now is not None else _now_utc()
        effective_now_str = _format_utc(effective_now)
        sql = f"""
            SELECT {_POST_COLUMNS}
            FROM posts
            WHERE status = ?
               OR (status = ? AND (next_retry_at IS NULL OR next_retry_at <= ?))
            ORDER BY fetched_at ASC, rowid ASC
            LIMIT 1;
        """
        row = self._fetchone(
            sql,
            (PostStatus.PENDING.value, PostStatus.FAILED.value, effective_now_str),
            "Failed to query next pending post",
        )
        return self._row_to_stored_post(row) if row is not None else None

    def mark_processing(self, media_id: str) -> None:
        """Transition a post to PROCESSING and update updated_at."""
        self._execute_update_for_media(
            "UPDATE posts SET status = ?, updated_at = ? WHERE media_id = ?;",
            (PostStatus.PROCESSING.value, _format_utc(_now_utc()), media_id),
            media_id,
        )

    def mark_processed(self, media_id: str, mealie_slug: str) -> None:
        """Transition a post to PROCESSED with a non-empty Mealie recipe slug."""
        cleaned_slug = strip_non_empty(mealie_slug, "mealie_slug")

        self._execute_update_for_media(
            """
            UPDATE posts
            SET status = ?,
                mealie_slug = ?,
                last_error = NULL,
                next_retry_at = NULL,
                updated_at = ?
            WHERE media_id = ?;
            """,
            (PostStatus.PROCESSED.value, cleaned_slug, _format_utc(_now_utc()), media_id),
            media_id,
        )

    def mark_skipped(self, media_id: str, reason: str) -> None:
        """Transition a post to SKIPPED_NO_RECIPE and record the reason."""
        self._execute_update_for_media(
            """
            UPDATE posts
            SET status = ?,
                last_error = ?,
                next_retry_at = NULL,
                updated_at = ?
            WHERE media_id = ?;
            """,
            (PostStatus.SKIPPED_NO_RECIPE.value, reason, _format_utc(_now_utc()), media_id),
            media_id,
        )

    def mark_failed(
        self,
        media_id: str,
        error: str,
        max_retries: int,
        retry_backoff_minutes: int,
    ) -> PostStatus:
        """Record failure, schedule exponential retry or mark permanent failure."""
        validate_min_int(max_retries, "max_retries", min_value=0)
        validate_min_int(retry_backoff_minutes, "retry_backoff_minutes", min_value=1)

        with self._transaction(f"Failed to mark post '{media_id}' as failed") as conn:
            row = conn.execute(
                "SELECT retry_count FROM posts WHERE media_id = ?;",
                (media_id,),
            ).fetchone()
            if row is None:
                raise PostNotFoundError(f"Post not found for media_id: {media_id}")

            now_utc = _now_utc()
            new_status, new_retry_count, next_retry_at = _compute_retry_transition(
                current_retry_count=int(row["retry_count"]),
                max_retries=max_retries,
                retry_backoff_minutes=retry_backoff_minutes,
                now_utc=now_utc,
            )
            conn.execute(
                """
                UPDATE posts
                SET status = ?,
                    retry_count = ?,
                    last_error = ?,
                    next_retry_at = ?,
                    updated_at = ?
                WHERE media_id = ?;
                """,
                (
                    new_status.value,
                    new_retry_count,
                    error,
                    _format_utc(next_retry_at) if next_retry_at is not None else None,
                    _format_utc(now_utc),
                    media_id,
                ),
            )

        return new_status

    def mark_rate_limited(self, media_id: str, error: str, cooldown_minutes: int) -> None:
        """Record a rate-limit cooldown without incrementing retry_count."""
        validate_min_int(cooldown_minutes, "cooldown_minutes", min_value=1)

        now_utc = _now_utc()
        next_retry_at = now_utc + timedelta(minutes=cooldown_minutes)
        self._execute_update_for_media(
            """
            UPDATE posts
            SET status = ?,
                last_error = ?,
                next_retry_at = ?,
                updated_at = ?
            WHERE media_id = ?;
            """,
            (
                PostStatus.FAILED.value,
                error,
                _format_utc(next_retry_at),
                _format_utc(now_utc),
                media_id,
            ),
            media_id,
        )

    def recover_interrupted(self) -> int:
        """Reset PROCESSING posts back to PENDING without modifying retry_count."""
        with self._transaction("Failed to recover interrupted posts") as conn:
            cursor = conn.execute(
                "UPDATE posts SET status = ?, updated_at = ? WHERE status = ?;",
                (
                    PostStatus.PENDING.value,
                    _format_utc(_now_utc()),
                    PostStatus.PROCESSING.value,
                ),
            )
        return cursor.rowcount

    def reset_failed_permanent(self) -> int:
        """Reset FAILED_PERMANENT posts back to PENDING and clear retry state."""
        return self._reset_where(
            "status = ?",
            (PostStatus.FAILED_PERMANENT.value,),
            "Failed to reset permanently failed posts",
        )

    def list_posts(
        self,
        *,
        status: PostStatus | None = None,
        search: str | None = None,
        sort_by: PostSortField = PostSortField.FETCHED_AT,
        sort_order: SortOrder = SortOrder.DESC,
    ) -> list[StoredPost]:
        """List posts filtered by optional status/search and sorted by allowlisted column."""
        sort_column = _SORT_COLUMN_MAP.get(sort_by)
        if sort_column is None:
            raise ValueError(f"Unsupported sort field: {sort_by}")
        sort_direction = _SORT_ORDER_MAP.get(sort_order)
        if sort_direction is None:
            raise ValueError(f"Unsupported sort order: {sort_order}")

        conditions: list[str] = []
        params: list[object] = []

        if status is not None:
            conditions.append("status = ?")
            params.append(status.value)

        if search is not None:
            trimmed = search.strip()
            if trimmed:
                like_pattern = f"%{_escape_like(trimmed.lower())}%"
                search_clauses = " OR ".join(
                    f"LOWER({col}) LIKE ? ESCAPE '\\'" for col in _SEARCHABLE_COLUMNS
                )
                conditions.append(f"({search_clauses})")
                params.extend([like_pattern] * len(_SEARCHABLE_COLUMNS))

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = (
            f"SELECT {_POST_COLUMNS} FROM posts "
            f"{where_sql} "
            f"ORDER BY {sort_column} {sort_direction}, rowid ASC;"
        )
        rows = self._fetchall(sql, tuple(params), "Failed to list posts")
        return [self._row_to_stored_post(row) for row in rows]

    def count_by_status(self) -> dict[PostStatus, int]:
        """Return row counts for every PostStatus member (0 if absent)."""
        counts: dict[PostStatus, int] = {member: 0 for member in PostStatus}
        rows = self._fetchall(
            "SELECT status, COUNT(*) AS cnt FROM posts GROUP BY status;",
            (),
            "Failed to count posts by status",
        )
        for row in rows:
            counts[PostStatus(str(row["status"]))] = int(row["cnt"])
        return counts

    def reset_post(self, media_id: str) -> None:
        """Reset a single post back to PENDING and clear retry/error/slug state."""
        updated = self._reset_where(
            "media_id = ?",
            (media_id,),
            f"SQLite update failed for media_id '{media_id}'",
        )
        if updated == 0:
            raise PostNotFoundError(f"Post not found for media_id: {media_id}")

    def reset_posts(self, media_ids: Sequence[str]) -> int:
        """Reset matching posts back to PENDING inside a single transaction."""
        self._require_open_conn()
        normalized = list(dict.fromkeys(cleaned for item in media_ids if (cleaned := item.strip())))
        if not normalized:
            return 0

        now_str = _format_utc(_now_utc())
        updated = 0
        with self._transaction("Failed to reset posts") as conn:
            for start in range(0, len(normalized), _SQLITE_IN_CHUNK_SIZE):
                chunk = normalized[start : start + _SQLITE_IN_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                sql = (
                    f"UPDATE posts SET {_RESET_POST_SET_CLAUSE} WHERE media_id IN ({placeholders});"
                )
                cursor = conn.execute(sql, (PostStatus.PENDING.value, now_str, *chunk))
                updated += cursor.rowcount
        return updated

    def clear_image_path(self, media_id: str) -> None:
        """Clear image_path for a stored post and update updated_at."""
        self._execute_update_for_media(
            "UPDATE posts SET image_path = NULL, updated_at = ? WHERE media_id = ?;",
            (_format_utc(_now_utc()), media_id),
            media_id,
        )

    def get_backfill_state(self, collection_key: str) -> BackfillState:
        """Return stored backfill cursor and completion state for `collection_key`."""
        cleaned_key = strip_non_empty(collection_key, "collection_key")
        row = self._fetchone(
            "SELECT cursor, completed, updated_at FROM sync_state WHERE key = ?;",
            (cleaned_key,),
            f"Failed to fetch backfill state for '{cleaned_key}'",
        )
        if row is None:
            return BackfillState(cursor=None, completed=False, updated_at=None)
        updated_at_str = _optional_str(row["updated_at"])
        return BackfillState(
            cursor=_optional_str(row["cursor"]),
            completed=bool(int(row["completed"])),
            updated_at=_parse_utc(updated_at_str) if updated_at_str is not None else None,
        )

    def save_backfill_state(
        self,
        collection_key: str,
        *,
        cursor: str | None,
        completed: bool,
    ) -> None:
        """Upsert backfill cursor and completion state for `collection_key` in UTC."""
        cleaned_key = strip_non_empty(collection_key, "collection_key")
        normalized_cursor = normalize_optional_str(cursor)
        now_str = _format_utc(_now_utc())
        with self._transaction(f"Failed to save backfill state for '{cleaned_key}'") as conn:
            conn.execute(
                _UPSERT_SYNC_STATE_SQL,
                (cleaned_key, normalized_cursor, int(completed), now_str),
            )

    def reset_backfill_state(self, collection_key: str) -> None:
        """Reset backfill cursor and completion state for `collection_key`."""
        self.save_backfill_state(collection_key, cursor=None, completed=False)

    def _require_open_conn(self) -> sqlite3.Connection:
        """Return the active SQLite connection or raise StateError if closed."""
        if self._closed:
            raise StateError("SQLite state store is closed")
        return self._conn

    @contextmanager
    def _transaction(self, error_context: str) -> Iterator[sqlite3.Connection]:
        """Run a write transaction, wrapping SQLite errors in StateError."""
        conn = self._require_open_conn()
        try:
            with conn:
                yield conn
        except sqlite3.Error as exc:
            raise StateError(f"{error_context}: {exc}") from exc

    def _fetchone(
        self,
        sql: str,
        params: tuple[object, ...],
        error_context: str,
    ) -> sqlite3.Row | None:
        """Execute a read query returning a single row or None."""
        conn = self._require_open_conn()
        try:
            return cast(sqlite3.Row | None, conn.execute(sql, params).fetchone())
        except sqlite3.Error as exc:
            raise StateError(f"{error_context}: {exc}") from exc

    def _fetchall(
        self,
        sql: str,
        params: tuple[object, ...],
        error_context: str,
    ) -> list[sqlite3.Row]:
        """Execute a read query returning all matching rows."""
        conn = self._require_open_conn()
        try:
            return cast(list[sqlite3.Row], conn.execute(sql, params).fetchall())
        except sqlite3.Error as exc:
            raise StateError(f"{error_context}: {exc}") from exc

    def _execute_update_for_media(
        self,
        sql: str,
        params: tuple[object, ...],
        media_id: str,
    ) -> None:
        """Execute an UPDATE statement and raise PostNotFoundError if no row matched."""
        with self._transaction(f"SQLite update failed for media_id '{media_id}'") as conn:
            cursor = conn.execute(sql, params)
            if cursor.rowcount == 0:
                raise PostNotFoundError(f"Post not found for media_id: {media_id}")

    def _reset_where(
        self,
        where_clause: str,
        where_params: Sequence[object],
        error_context: str,
    ) -> int:
        """Reset rows matching `where_clause` back to PENDING in one transaction."""
        sql = f"UPDATE posts SET {_RESET_POST_SET_CLAUSE} WHERE {where_clause};"
        with self._transaction(error_context) as conn:
            cursor = conn.execute(
                sql,
                (PostStatus.PENDING.value, _format_utc(_now_utc()), *where_params),
            )
        return cursor.rowcount

    @staticmethod
    def _row_to_stored_post(row: sqlite3.Row) -> StoredPost:
        """Hydrate a StoredPost domain model from a SQLite row."""
        image_path_str = _optional_str(row["image_path"])
        next_retry_str = _optional_str(row["next_retry_at"])
        return StoredPost(
            media_id=str(row["media_id"]),
            shortcode=str(row["shortcode"]),
            url=str(row["url"]),
            author=str(row["author"]),
            caption=str(row["caption"]),
            image_path=Path(image_path_str) if image_path_str is not None else None,
            status=PostStatus(str(row["status"])),
            retry_count=int(row["retry_count"]),
            last_error=_optional_str(row["last_error"]),
            mealie_slug=_optional_str(row["mealie_slug"]),
            fetched_at=_parse_utc(str(row["fetched_at"])),
            updated_at=_parse_utc(str(row["updated_at"])),
            next_retry_at=_parse_utc(next_retry_str) if next_retry_str is not None else None,
        )
