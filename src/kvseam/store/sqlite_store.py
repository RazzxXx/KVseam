"""SQLite WAL session store and JSONL trace export/import helpers."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    NormalizedPayload,
    ProviderFormat,
    SessionInfo,
    TokenCountMode,
    canonical_json,
)

SCHEMA_VERSION = 6

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at_utc TEXT NOT NULL,
    upstream_url TEXT,
    metadata_json TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq_num INTEGER NOT NULL,
    timestamp_utc TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    model TEXT NOT NULL,
    ttft_ms REAL,
    total_latency_ms REAL NOT NULL,
    status_code INTEGER NOT NULL,
    streamed INTEGER NOT NULL,
    prefix_hash TEXT,
    prompt_tokens INTEGER,
    cached_tokens INTEGER,
    cache_creation_tokens INTEGER,
    completion_tokens INTEGER,
    token_count_mode TEXT NOT NULL,
    request_raw_json TEXT NOT NULL,
    normalized_payload_json TEXT,
    raw_usage_json TEXT,
    proxy_error TEXT,
    load_duration_ms REAL,
    prompt_eval_duration_ms REAL,
    runtime_options_json TEXT,
    healed INTEGER NOT NULL DEFAULT 0,
    heal_actions_json TEXT,
    cache_breakpoint_count INTEGER NOT NULL DEFAULT 0,
    redacted INTEGER NOT NULL DEFAULT 0,
    cache_creation_5m_tokens INTEGER,
    cache_creation_1h_tokens INTEGER,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
    UNIQUE (session_id, seq_num)
);

CREATE INDEX IF NOT EXISTS idx_turns_session_seq ON turns(session_id, seq_num);
CREATE INDEX IF NOT EXISTS idx_turns_prefix_hash ON turns(prefix_hash);
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _row_to_turn(row: sqlite3.Row) -> CapturedTurn:
    norm_json = row["normalized_payload_json"]
    normalized = (
        NormalizedPayload.from_dict(json.loads(norm_json)) if norm_json is not None else None
    )
    telemetry = CacheTelemetry(
        prompt_tokens=row["prompt_tokens"],
        cached_tokens=row["cached_tokens"],
        cache_creation_tokens=row["cache_creation_tokens"],
        completion_tokens=row["completion_tokens"],
        token_count_mode=TokenCountMode(str(row["token_count_mode"])),
        raw_usage_json=row["raw_usage_json"],
        load_duration_ms=(
            None if row["load_duration_ms"] is None else float(row["load_duration_ms"])
        ),
        prompt_eval_duration_ms=(
            None
            if row["prompt_eval_duration_ms"] is None
            else float(row["prompt_eval_duration_ms"])
        ),
        cache_creation_5m_tokens=row["cache_creation_5m_tokens"],
        cache_creation_1h_tokens=row["cache_creation_1h_tokens"],
    )
    heal_raw = row["heal_actions_json"]
    heal_actions = tuple(str(a) for a in json.loads(heal_raw)) if heal_raw else ()
    return CapturedTurn(
        turn_id=str(row["turn_id"]),
        session_id=str(row["session_id"]),
        seq_num=int(row["seq_num"]),
        timestamp_utc=str(row["timestamp_utc"]),
        provider=ProviderFormat(str(row["provider"])),
        endpoint=str(row["endpoint"]),
        model=str(row["model"]),
        ttft_ms=None if row["ttft_ms"] is None else float(row["ttft_ms"]),
        total_latency_ms=float(row["total_latency_ms"]),
        status_code=int(row["status_code"]),
        streamed=bool(row["streamed"]),
        request_raw_json=str(row["request_raw_json"]),
        normalized_payload=normalized,
        telemetry=telemetry,
        proxy_error=row["proxy_error"],
        healed=bool(row["healed"]),
        heal_actions=heal_actions,
        redacted=bool(row["redacted"]),
    )


def export_turns_jsonl(turns: Sequence[CapturedTurn], path: Path | str) -> int:
    """Write *turns* to a JSONL file (one canonical JSON object per line)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as fh:
        for turn in turns:
            fh.write(canonical_json(turn.to_dict()))
            fh.write("\n")
    return len(turns)


def load_jsonl(path: Path | str) -> list[CapturedTurn]:
    """Load :class:`CapturedTurn` objects from a JSONL file."""
    source = Path(path)
    turns: list[CapturedTurn] = []
    with source.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            data = json.loads(line)
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in JSONL line, got {type(data).__name__}")
            turns.append(CapturedTurn.from_dict(data))
    return turns


class SessionStore:
    """Thread-safe local SQLite WAL store for captured sessions and turns."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path_str = str(db_path)
        if self._db_path_str != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path_str, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._sidecars_tightened = False
        self._initialize()

    def _tighten_file_permissions(self) -> None:
        if os.name != "posix" or self._db_path_str == ":memory:":
            return
        wal_path = f"{self._db_path_str}-wal"
        shm_path = f"{self._db_path_str}-shm"
        for path_str in (self._db_path_str, wal_path, shm_path):
            with suppress(OSError):
                os.chmod(path_str, 0o600)
        self._sidecars_tightened = os.path.exists(wal_path) and os.path.exists(shm_path)

    @property
    def db_path(self) -> str:
        return self._db_path_str

    def _initialize(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(_SCHEMA_SQL)
            with self._conn:
                existing_cols = {
                    str(col_row[1])
                    for col_row in self._conn.execute("PRAGMA table_info('turns')").fetchall()
                }
                if "load_duration_ms" not in existing_cols:
                    self._conn.execute("ALTER TABLE turns ADD COLUMN load_duration_ms REAL")
                if "prompt_eval_duration_ms" not in existing_cols:
                    self._conn.execute("ALTER TABLE turns ADD COLUMN prompt_eval_duration_ms REAL")
                if "runtime_options_json" not in existing_cols:
                    self._conn.execute("ALTER TABLE turns ADD COLUMN runtime_options_json TEXT")
                if "healed" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE turns ADD COLUMN healed INTEGER NOT NULL DEFAULT 0"
                    )
                if "heal_actions_json" not in existing_cols:
                    self._conn.execute("ALTER TABLE turns ADD COLUMN heal_actions_json TEXT")
                if "cache_breakpoint_count" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE turns ADD COLUMN cache_breakpoint_count "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
                if "redacted" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE turns ADD COLUMN redacted INTEGER NOT NULL DEFAULT 0"
                    )
                if "cache_creation_5m_tokens" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE turns ADD COLUMN cache_creation_5m_tokens INTEGER"
                    )
                if "cache_creation_1h_tokens" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE turns ADD COLUMN cache_creation_1h_tokens INTEGER"
                    )
                row = self._conn.execute(
                    "SELECT MAX(version) AS version FROM schema_version"
                ).fetchone()
                current = 0 if row is None or row["version"] is None else int(row["version"])
                if current < SCHEMA_VERSION:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO schema_version(version, applied_at_utc)"
                        " VALUES (?, ?)",
                        (SCHEMA_VERSION, _utc_now_iso()),
                    )
            self._tighten_file_permissions()

    def get_schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(version) AS version FROM schema_version"
            ).fetchone()
            return 0 if row is None or row["version"] is None else int(row["version"])

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return "" if row is None else str(row[0]).lower()

    def ensure_session(
        self,
        session_id: str,
        upstream_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SessionInfo:
        meta_json = canonical_json(metadata) if metadata is not None else None
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT session_id FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO sessions(session_id, created_at_utc, upstream_url, metadata_json)"
                    " VALUES (?, ?, ?, ?)",
                    (session_id, _utc_now_iso(), upstream_url, meta_json),
                )
            else:
                if upstream_url is not None:
                    self._conn.execute(
                        "UPDATE sessions SET upstream_url = COALESCE(upstream_url, ?)"
                        " WHERE session_id = ?",
                        (upstream_url, session_id),
                    )
                if meta_json is not None:
                    self._conn.execute(
                        "UPDATE sessions SET metadata_json = ? WHERE session_id = ?",
                        (meta_json, session_id),
                    )
            info = self._get_session_unlocked(session_id)
            assert info is not None
        if not self._sidecars_tightened:
            with self._lock:
                if not self._sidecars_tightened:
                    self._tighten_file_permissions()
        return info

    def _get_session_unlocked(self, session_id: str) -> SessionInfo | None:
        row = self._conn.execute(
            """
            SELECT s.session_id, s.created_at_utc, s.upstream_url, s.metadata_json,
                   COUNT(t.turn_id) AS turn_count
            FROM sessions s
            LEFT JOIN turns t ON t.session_id = s.session_id
            WHERE s.session_id = ?
            GROUP BY s.session_id
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return SessionInfo(
            session_id=str(row["session_id"]),
            created_at_utc=str(row["created_at_utc"]),
            upstream_url=row["upstream_url"],
            metadata_json=row["metadata_json"],
            turn_count=int(row["turn_count"]),
        )

    def get_session(self, session_id: str) -> SessionInfo | None:
        with self._lock:
            return self._get_session_unlocked(session_id)

    def list_sessions(self) -> list[SessionInfo]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.session_id, s.created_at_utc, s.upstream_url, s.metadata_json,
                       COUNT(t.turn_id) AS turn_count
                FROM sessions s
                LEFT JOIN turns t ON t.session_id = s.session_id
                GROUP BY s.session_id
                ORDER BY s.created_at_utc ASC, s.session_id ASC
                """
            ).fetchall()
            return [
                SessionInfo(
                    session_id=str(row["session_id"]),
                    created_at_utc=str(row["created_at_utc"]),
                    upstream_url=row["upstream_url"],
                    metadata_json=row["metadata_json"],
                    turn_count=int(row["turn_count"]),
                )
                for row in rows
            ]

    def _next_seq_num_unlocked(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT MAX(seq_num) AS max_seq FROM turns WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None or row["max_seq"] is None:
            return 1
        return int(row["max_seq"]) + 1

    def next_seq_num(self, session_id: str) -> int:
        with self._lock:
            return self._next_seq_num_unlocked(session_id)

    def record_turn(self, turn: CapturedTurn) -> CapturedTurn:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, created_at_utc) VALUES (?, ?)",
                (turn.session_id, turn.timestamp_utc or _utc_now_iso()),
            )
            seq_num = turn.seq_num
            if seq_num <= 0:
                seq_num = self._next_seq_num_unlocked(turn.session_id)
            stored = turn if seq_num == turn.seq_num else replace(turn, seq_num=seq_num)

            norm = stored.normalized_payload
            prefix_hash = norm.prefix_hash if norm is not None else None
            norm_json = canonical_json(norm.to_dict()) if norm is not None else None
            runtime_opts_json = (
                canonical_json(dict(norm.runtime_options))
                if norm is not None and norm.runtime_options
                else None
            )
            heal_actions_json = (
                canonical_json(list(stored.heal_actions)) if stored.heal_actions else None
            )
            cache_bp_count = len(norm.cache_breakpoints) if norm is not None else 0
            tel = stored.telemetry

            self._conn.execute(
                """
                INSERT INTO turns(
                    turn_id, session_id, seq_num, timestamp_utc, provider, endpoint, model,
                    ttft_ms, total_latency_ms, status_code, streamed, prefix_hash,
                    prompt_tokens, cached_tokens, cache_creation_tokens, completion_tokens,
                    token_count_mode, request_raw_json, normalized_payload_json,
                    raw_usage_json, proxy_error, load_duration_ms, prompt_eval_duration_ms,
                    runtime_options_json, healed, heal_actions_json, cache_breakpoint_count,
                    redacted, cache_creation_5m_tokens, cache_creation_1h_tokens
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    stored.turn_id,
                    stored.session_id,
                    stored.seq_num,
                    stored.timestamp_utc,
                    stored.provider.value,
                    stored.endpoint,
                    stored.model,
                    stored.ttft_ms,
                    stored.total_latency_ms,
                    stored.status_code,
                    1 if stored.streamed else 0,
                    prefix_hash,
                    tel.prompt_tokens,
                    tel.cached_tokens,
                    tel.cache_creation_tokens,
                    tel.completion_tokens,
                    tel.token_count_mode.value,
                    stored.request_raw_json,
                    norm_json,
                    tel.raw_usage_json,
                    stored.proxy_error,
                    tel.load_duration_ms,
                    tel.prompt_eval_duration_ms,
                    runtime_opts_json,
                    1 if stored.healed else 0,
                    heal_actions_json,
                    cache_bp_count,
                    1 if stored.redacted else 0,
                    tel.cache_creation_5m_tokens,
                    tel.cache_creation_1h_tokens,
                ),
            )
        if not self._sidecars_tightened:
            with self._lock:
                if not self._sidecars_tightened:
                    self._tighten_file_permissions()
        return stored

    def get_turn(self, turn_id: str) -> CapturedTurn | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            return None if row is None else _row_to_turn(row)

    def list_turns(self, session_id: str) -> list[CapturedTurn]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY seq_num ASC",
                (session_id,),
            ).fetchall()
            return [_row_to_turn(row) for row in rows]

    def export_jsonl(self, path: Path | str, session_id: str | None = None) -> int:
        with self._lock:
            if session_id is not None:
                turns = self.list_turns(session_id)
            else:
                rows = self._conn.execute(
                    "SELECT * FROM turns ORDER BY session_id ASC, seq_num ASC"
                ).fetchall()
                turns = [_row_to_turn(row) for row in rows]
        return export_turns_jsonl(turns, path)

    def import_jsonl(self, path: Path | str) -> int:
        turns = load_jsonl(path)
        for turn in turns:
            self.record_turn(turn)
        return len(turns)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _query_readonly_uri(uri: str, session_id: str | None) -> tuple[str, list[CapturedTurn]]:
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        resolved = session_id
        if resolved is None:
            row = conn.execute(
                "SELECT session_id FROM sessions ORDER BY created_at_utc ASC, session_id ASC"
            ).fetchall()
            if not row:
                return "waiting", []
            resolved = str(row[-1]["session_id"])
        turn_rows = conn.execute(
            "SELECT * FROM turns WHERE session_id = ? ORDER BY seq_num ASC",
            (resolved,),
        ).fetchall()
        return resolved, [_row_to_turn(r) for r in turn_rows]
    finally:
        conn.close()


def read_turns_readonly(
    db_path: Path | str,
    session_id: str | None = None,
) -> tuple[str, list[CapturedTurn]]:
    """Read session turns without issuing DDL; fall back to ``immutable=1`` only when RO fails."""
    target = Path(db_path)
    if not target.exists() or target.stat().st_size == 0:
        return (session_id or "waiting"), []

    encoded = quote(str(target.resolve()), safe="/:")
    ro_uri = f"file:{encoded}?mode=ro"
    try:
        return _query_readonly_uri(ro_uri, session_id)
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "no such table" in msg or "malformed" in msg or "not a database" in msg:
            raise
        ro_failure = (
            "readonly" in msg
            or "unable to open" in msg
            or "permission" in msg
            or not os.access(target, os.W_OK)
            or not os.access(target.parent, os.W_OK)
        )
        if not ro_failure:
            raise
        immutable_uri = f"file:{encoded}?mode=ro&immutable=1"
        return _query_readonly_uri(immutable_uri, session_id)


__all__ = [
    "SCHEMA_VERSION",
    "SessionStore",
    "export_turns_jsonl",
    "load_jsonl",
    "read_turns_readonly",
]
