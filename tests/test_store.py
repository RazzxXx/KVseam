"""Unit tests for SQLite WAL SessionStore and JSONL export/import."""

from __future__ import annotations

import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kvseam.models import (
    CacheTelemetry,
    CapturedTurn,
    ProviderFormat,
    TokenCountMode,
    parse_request_payload,
)
from kvseam.store import SCHEMA_VERSION, SessionStore, load_jsonl


def _make_turn(
    turn_id: str,
    session_id: str,
    seq_num: int,
    *,
    prompt_text: str = "hello",
    cached_tokens: int | None = 0,
    proxy_error: str | None = None,
) -> CapturedTurn:
    raw = f'{{"model":"gpt-4o","messages":[{{"role":"user","content":"{prompt_text}"}}]}}'
    norm = parse_request_payload(raw.encode("utf-8"), endpoint="/v1/chat/completions")
    return CapturedTurn(
        turn_id=turn_id,
        session_id=session_id,
        seq_num=seq_num,
        timestamp_utc=f"2026-12-27T00:00:{seq_num % 60:02d}+00:00",
        provider=ProviderFormat.OPENAI_CHAT,
        endpoint="/v1/chat/completions",
        model="gpt-4o",
        ttft_ms=10.0 + seq_num,
        total_latency_ms=30.0 + seq_num,
        status_code=200,
        streamed=True,
        request_raw_json=raw,
        normalized_payload=norm,
        telemetry=CacheTelemetry(
            prompt_tokens=32,
            cached_tokens=cached_tokens,
            cache_creation_tokens=None,
            completion_tokens=8,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
            raw_usage_json='{"usage":{"prompt_tokens":32}}',
            load_duration_ms=12.5,
            prompt_eval_duration_ms=4.25,
        ),
        proxy_error=proxy_error,
        healed=True,
        heal_actions=("sorted_tools",),
    )


def test_store_wal_mode_schema_and_indices(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "kvseam.sqlite"
    with SessionStore(db_file) as store:
        assert db_file.exists()
        assert store.get_journal_mode() == "wal"
        assert store.get_schema_version() == SCHEMA_VERSION

        conn = sqlite3.connect(str(db_file))
        try:
            index_names = {row[1] for row in conn.execute("PRAGMA index_list('turns')").fetchall()}
            assert "idx_turns_session_seq" in index_names
            assert "idx_turns_prefix_hash" in index_names
        finally:
            conn.close()


def test_store_sessions_ordered_turns_and_round_trip(tmp_path: Path) -> None:
    db_file = tmp_path / "session.sqlite"
    with SessionStore(db_file) as store:
        info = store.ensure_session("s1", upstream_url="http://127.0.0.1:8000", metadata={"a": 1})
        assert info.session_id == "s1"
        assert info.turn_count == 0

        # Insert out of order and confirm list_turns orders by seq_num ASC
        t2 = _make_turn("t2", "s1", 2, prompt_text="second", cached_tokens=16)
        t1 = _make_turn("t1", "s1", 1, prompt_text="first", cached_tokens=0, proxy_error="warn")
        store.record_turn(t2)
        store.record_turn(t1)

        # Turn with normalized_payload=None
        t3 = CapturedTurn(
            turn_id="t3",
            session_id="s1",
            seq_num=3,
            timestamp_utc="2026-12-27T00:00:03+00:00",
            provider=ProviderFormat.UNKNOWN,
            endpoint="/v1/chat/completions",
            model="",
            ttft_ms=None,
            total_latency_ms=5.0,
            status_code=500,
            streamed=False,
            request_raw_json="{bad",
            normalized_payload=None,
            telemetry=CacheTelemetry(token_count_mode=TokenCountMode.ESTIMATED_CHAR_HEURISTIC),
            proxy_error="parser_boom",
        )
        store.record_turn(t3)

        turns = store.list_turns("s1")
        assert [t.turn_id for t in turns] == ["t1", "t2", "t3"]
        assert turns[0] == t1
        assert turns[1] == t2
        assert turns[2] == t3
        assert store.get_turn("t2") == t2
        assert store.get_turn("missing") is None

        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].turn_count == 3


def test_store_jsonl_export_load_and_import(tmp_path: Path) -> None:
    src_db = tmp_path / "src.sqlite"
    dst_db = tmp_path / "dst.sqlite"
    jsonl_all = tmp_path / "all.jsonl"
    jsonl_s1 = tmp_path / "s1.jsonl"

    with SessionStore(src_db) as store:
        t1 = _make_turn("a1", "s1", 1, prompt_text="alpha")
        t2 = _make_turn("a2", "s1", 2, prompt_text="beta", cached_tokens=16)
        t3 = _make_turn("b1", "s2", 1, prompt_text="gamma")
        store.record_turn(t1)
        store.record_turn(t2)
        store.record_turn(t3)

        assert store.export_jsonl(jsonl_all) == 3
        assert store.export_jsonl(jsonl_s1, session_id="s1") == 2

    loaded_s1 = load_jsonl(jsonl_s1)
    assert [t.turn_id for t in loaded_s1] == ["a1", "a2"]
    assert loaded_s1[0].normalized_payload == t1.normalized_payload

    with SessionStore(dst_db) as dst:
        assert dst.import_jsonl(jsonl_all) == 3
        assert [t.turn_id for t in dst.list_turns("s1")] == ["a1", "a2"]
        assert [t.turn_id for t in dst.list_turns("s2")] == ["b1"]


def test_store_concurrent_writes_assign_sequential_seq_nums(tmp_path: Path) -> None:
    db_file = tmp_path / "concurrent.sqlite"
    with SessionStore(db_file) as store:

        def _write(idx: int) -> CapturedTurn:
            turn = _make_turn(f"ct-{idx}", "shared", 0, prompt_text=f"msg-{idx}")
            return store.record_turn(turn)

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(_write, range(10)))

        assert sorted(r.seq_num for r in results) == list(range(1, 11))
        stored = store.list_turns("shared")
        assert len(stored) == 10
        assert [t.seq_num for t in stored] == list(range(1, 11))


def test_store_migrates_v1_schema_to_latest_idempotently(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_v1.sqlite"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at_utc TEXT NOT NULL);
            INSERT INTO schema_version(version, applied_at_utc)
                VALUES (1, '2026-01-01T00:00:00+00:00');
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                created_at_utc TEXT NOT NULL,
                upstream_url TEXT,
                metadata_json TEXT
            );
            CREATE TABLE turns (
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
                FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE,
                UNIQUE (session_id, seq_num)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    with SessionStore(db_file) as store:
        assert store.get_schema_version() == SCHEMA_VERSION
        turn = _make_turn("migrated-1", "legacy", 1)
        store.record_turn(turn)
        assert store.get_turn("migrated-1") == turn

    # Re-opening must remain idempotent
    with SessionStore(db_file) as store2:
        assert store2.get_schema_version() == SCHEMA_VERSION
        assert store2.get_turn("migrated-1") is not None


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits only")
def test_store_enforces_0600_permissions_on_sqlite_and_wal_sidecars(tmp_path: Path) -> None:
    db_file = tmp_path / "secure.sqlite"
    with SessionStore(db_file) as store:
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        store.ensure_session("perm-sess", upstream_url="http://127.0.0.1:8000")
        store.record_turn(_make_turn("p1", "perm-sess", 1))
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{db_file}{suffix}")
            assert candidate.exists(), f"Expected {candidate} to exist in WAL mode"
            assert stat.S_IMODE(candidate.stat().st_mode) == 0o600

    # Re-opening a loosely permissioned DB tightens permissions back to 0600
    os.chmod(db_file, 0o644)
    with SessionStore(db_file) as store:
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        store.record_turn(_make_turn("p2", "perm-sess", 2))
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{db_file}{suffix}")
            if candidate.exists():
                assert stat.S_IMODE(candidate.stat().st_mode) == 0o600
