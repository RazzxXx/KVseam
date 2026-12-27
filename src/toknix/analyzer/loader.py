"""Load captured session turns from SQLite WAL databases or JSONL traces."""

from __future__ import annotations

from pathlib import Path

from toknix.models import CapturedTurn
from toknix.store import SessionStore, load_jsonl


def load_session_turns(
    source: Path | str,
    session_id: str | None = None,
) -> tuple[str, list[CapturedTurn]]:
    """Load ordered turns for a single session from a ``.sqlite``/``.db`` or ``.jsonl`` file."""
    path = Path(source)
    if not path.exists():
        raise FileNotFoundError(f"Trace source not found: {path}")

    if path.suffix.lower() == ".jsonl":
        all_turns = load_jsonl(path)
        if not all_turns:
            if session_id is not None:
                raise ValueError(f"Session '{session_id}' not found in empty trace: {path}")
            return "default", []
        grouped: dict[str, list[CapturedTurn]] = {}
        for turn in all_turns:
            grouped.setdefault(turn.session_id, []).append(turn)
        if session_id is not None:
            if session_id not in grouped:
                raise ValueError(f"Session '{session_id}' not found in trace: {path}")
            turns = sorted(grouped[session_id], key=lambda t: t.seq_num)
            return session_id, turns
        chosen_id = next(reversed(grouped))
        turns = sorted(grouped[chosen_id], key=lambda t: t.seq_num)
        return chosen_id, turns

    with SessionStore(path) as store:
        sessions = store.list_sessions()
        if session_id is not None:
            if store.get_session(session_id) is None:
                raise ValueError(f"Session '{session_id}' not found in database: {path}")
            return session_id, store.list_turns(session_id)
        if not sessions:
            return "default", []
        with_turns = [s for s in sessions if s.turn_count > 0]
        chosen = with_turns[-1] if with_turns else sessions[-1]
        return chosen.session_id, store.list_turns(chosen.session_id)


__all__ = ["load_session_turns"]
