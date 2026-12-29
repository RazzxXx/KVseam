"""Read-only offline auditor for local Claude Code JSONL transcripts."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kvseam.analyzer.pricing import PRICING_AS_OF, calculate_turn_input_cost_usd, resolve_pricing
from kvseam.models import CacheTelemetry, ProviderFormat, TokenCountMode


@dataclass(frozen=True, slots=True)
class ClaudeLaneStats:
    """Aggregated 5-token cache telemetry for a single lane (main or subagents)."""

    turn_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    gaps_over_5m: int = 0
    ttl_gap_drops: int = 0
    model_switches: int = 0
    unpriced_turns: int = 0
    est_input_cache_cost_usd: float | None = None

    @property
    def total_prompt_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_5m_tokens
            + self.cache_write_1h_tokens
        )

    @property
    def cache_hit_rate(self) -> float | None:
        total = self.total_prompt_tokens
        if total <= 0:
            return None
        return self.cache_read_tokens / total

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_count": self.turn_count,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_5m_tokens": self.cache_write_5m_tokens,
            "cache_write_1h_tokens": self.cache_write_1h_tokens,
            "total_prompt_tokens": self.total_prompt_tokens,
            "cache_hit_rate": self.cache_hit_rate,
            "gaps_over_5m": self.gaps_over_5m,
            "ttl_gap_drops": self.ttl_gap_drops,
            "model_switches": self.model_switches,
            "unpriced_turns": self.unpriced_turns,
            "est_input_cache_cost_usd": self.est_input_cache_cost_usd,
        }


@dataclass(frozen=True, slots=True)
class ClaudeSessionAudit:
    """Per-file audit summary for one Claude Code transcript JSONL file."""

    path: str
    session_id: str
    lane: str
    models: tuple[str, ...]
    stats: ClaudeLaneStats

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "session_id": self.session_id,
            "lane": self.lane,
            "models": list(self.models),
            "stats": self.stats.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ClaudeAuditReport:
    """Consolidated offline audit report across local Claude Code transcripts."""

    files_scanned: int
    raw_events_seen: int
    deduplicated_turns: int
    main: ClaudeLaneStats
    subagents: ClaudeLaneStats
    sessions: tuple[ClaudeSessionAudit, ...]
    pricing_as_of: str = PRICING_AS_OF
    methodology: str = (
        "Deduplicated by requestId (fallback message.id, never uuid); final chunk kept per "
        "request. Cost estimates cover input + cache read (0.1x) + 5m write (1.25x) + "
        "1h write (2.0x) and exclude output tokens."
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "files_scanned": self.files_scanned,
            "raw_events_seen": self.raw_events_seen,
            "deduplicated_turns": self.deduplicated_turns,
            "main": self.main.to_dict(),
            "subagents": self.subagents.to_dict(),
            "sessions": [s.to_dict() for s in self.sessions],
            "pricing_as_of": self.pricing_as_of,
            "methodology": self.methodology,
        }


@dataclass(slots=True)
class _ParsedEvent:
    dedup_key: str
    line_idx: int
    has_stop_reason: int
    timestamp_epoch: float | None
    lane: str
    session_id: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    has_split_creation: bool


def _as_non_neg_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    norm = raw.strip()
    if norm.endswith("Z"):
        norm = f"{norm[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def discover_claude_transcripts(path: Path | str | None = None) -> list[Path]:
    """Discover Claude Code ``*.jsonl`` transcripts recursively (including ``subagents/``)."""
    if path is not None:
        target = Path(path).expanduser()
        if not target.exists():
            raise FileNotFoundError(f"Claude transcript path does not exist: {target}")
        if target.is_file():
            return [target]
        return sorted(p for p in target.rglob("*.jsonl") if p.is_file())

    home = Path.home()
    roots = [home / ".claude" / "projects", home / ".config" / "claude" / "projects"]
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        for item in sorted(root.rglob("*.jsonl")):
            if item.is_file():
                resolved = item.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(item)
    return found


def _extract_event(obj: dict[str, Any], file_path: Path, line_idx: int) -> _ParsedEvent | None:
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
    usage = None
    if msg is not None and isinstance(msg.get("usage"), dict):
        usage = msg["usage"]
    elif isinstance(obj.get("usage"), dict):
        usage = obj["usage"]
    if usage is None:
        return None

    token_keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cache_creation",
    )
    if not any(k in usage for k in token_keys):
        return None

    req_id = obj.get("requestId")
    msg_id = msg.get("id") if msg is not None else None
    if isinstance(req_id, str) and req_id.strip():
        dedup_key = f"req:{req_id.strip()}"
    elif isinstance(msg_id, str) and msg_id.strip():
        dedup_key = f"msg:{msg_id.strip()}"
    else:
        dedup_key = f"line:{line_idx}"

    stop_reason = (msg.get("stop_reason") if msg is not None else None) or obj.get("stop_reason")
    has_stop = 1 if stop_reason is not None else 0

    is_subagent = bool(obj.get("isSidechain")) or "subagents" in file_path.parts
    lane = "subagents" if is_subagent else "main"
    session_id = str(obj.get("sessionId") or file_path.stem)
    model = str((msg.get("model") if msg is not None else None) or obj.get("model") or "")

    inp = _as_non_neg_int(usage.get("input_tokens"))
    out = _as_non_neg_int(usage.get("output_tokens"))
    read = _as_non_neg_int(usage.get("cache_read_input_tokens"))
    create_total = _as_non_neg_int(usage.get("cache_creation_input_tokens"))
    create_obj = usage.get("cache_creation")
    c5m = 0
    c1h = 0
    has_split = False
    if isinstance(create_obj, dict):
        has_split = (
            "ephemeral_5m_input_tokens" in create_obj or "ephemeral_1h_input_tokens" in create_obj
        )
        c5m = _as_non_neg_int(create_obj.get("ephemeral_5m_input_tokens"))
        c1h = _as_non_neg_int(create_obj.get("ephemeral_1h_input_tokens"))
    if has_split:
        extra_unsplit = max(0, create_total - (c5m + c1h))
        c5m += extra_unsplit
    else:
        c5m = create_total

    return _ParsedEvent(
        dedup_key=dedup_key,
        line_idx=line_idx,
        has_stop_reason=has_stop,
        timestamp_epoch=_parse_iso_epoch(obj.get("timestamp")),
        lane=lane,
        session_id=session_id,
        model=model,
        input_tokens=inp,
        output_tokens=out,
        cache_read_tokens=read,
        cache_write_5m_tokens=c5m,
        cache_write_1h_tokens=c1h,
        has_split_creation=has_split,
    )


def _compute_lane_stats(
    events: list[_ParsedEvent],
    *,
    input_price_per_mtok: float | None = None,
) -> ClaudeLaneStats:
    if not events:
        return ClaudeLaneStats()
    inp = sum(e.input_tokens for e in events)
    out = sum(e.output_tokens for e in events)
    read = sum(e.cache_read_tokens for e in events)
    w5m = sum(e.cache_write_5m_tokens for e in events)
    w1h = sum(e.cache_write_1h_tokens for e in events)

    gaps_over_5m = 0
    ttl_gap_drops = 0
    model_switches = 0
    for idx in range(1, len(events)):
        prev = events[idx - 1]
        curr = events[idx]
        if prev.model and curr.model and prev.model != curr.model:
            model_switches += 1
        if prev.timestamp_epoch is not None and curr.timestamp_epoch is not None:
            delta = curr.timestamp_epoch - prev.timestamp_epoch
            if delta > 300.0:
                gaps_over_5m += 1
                if (
                    curr.cache_write_5m_tokens > 0
                    or curr.cache_write_1h_tokens > 0
                    or curr.cache_read_tokens == 0
                ):
                    ttl_gap_drops += 1

    total_cost = 0.0
    priced_any = False
    unpriced_turns = 0
    for ev in events:
        pricing = resolve_pricing(
            ev.model or None,
            ProviderFormat.ANTHROPIC_MESSAGES,
            input_price_per_mtok=input_price_per_mtok,
        )
        if pricing is None:
            unpriced_turns += 1
            continue
        priced_any = True
        total_create = ev.cache_write_5m_tokens + ev.cache_write_1h_tokens
        tel = CacheTelemetry(
            prompt_tokens=ev.input_tokens + ev.cache_read_tokens + total_create,
            cached_tokens=ev.cache_read_tokens,
            cache_creation_tokens=total_create,
            completion_tokens=ev.output_tokens,
            token_count_mode=TokenCountMode.BACKEND_REPORTED,
            cache_creation_5m_tokens=ev.cache_write_5m_tokens if ev.has_split_creation else None,
            cache_creation_1h_tokens=ev.cache_write_1h_tokens if ev.has_split_creation else None,
        )
        total_cost += calculate_turn_input_cost_usd(tel, pricing)

    return ClaudeLaneStats(
        turn_count=len(events),
        input_tokens=inp,
        output_tokens=out,
        cache_read_tokens=read,
        cache_write_5m_tokens=w5m,
        cache_write_1h_tokens=w1h,
        gaps_over_5m=gaps_over_5m,
        ttl_gap_drops=ttl_gap_drops,
        model_switches=model_switches,
        unpriced_turns=unpriced_turns,
        est_input_cache_cost_usd=round(total_cost, 6) if priced_any else None,
    )


def _merge_lane_stats(items: list[ClaudeLaneStats]) -> ClaudeLaneStats:
    if not items:
        return ClaudeLaneStats()
    costs = [i.est_input_cache_cost_usd for i in items if i.est_input_cache_cost_usd is not None]
    return ClaudeLaneStats(
        turn_count=sum(i.turn_count for i in items),
        input_tokens=sum(i.input_tokens for i in items),
        output_tokens=sum(i.output_tokens for i in items),
        cache_read_tokens=sum(i.cache_read_tokens for i in items),
        cache_write_5m_tokens=sum(i.cache_write_5m_tokens for i in items),
        cache_write_1h_tokens=sum(i.cache_write_1h_tokens for i in items),
        gaps_over_5m=sum(i.gaps_over_5m for i in items),
        ttl_gap_drops=sum(i.ttl_gap_drops for i in items),
        model_switches=sum(i.model_switches for i in items),
        unpriced_turns=sum(i.unpriced_turns for i in items),
        est_input_cache_cost_usd=round(sum(costs), 6) if costs else None,
    )


def audit_claude_transcripts(
    path: Path | str | None = None,
    *,
    input_price_per_mtok: float | None = None,
) -> ClaudeAuditReport:
    """Audit local Claude Code JSONL transcripts recursively without modifying files."""
    files = discover_claude_transcripts(path)
    raw_events_seen = 0
    dedup_total = 0
    main_stats_list: list[ClaudeLaneStats] = []
    sub_stats_list: list[ClaudeLaneStats] = []
    sessions: list[ClaudeSessionAudit] = []

    for file_path in files:
        best_by_key: dict[str, _ParsedEvent] = {}
        try:
            with file_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line_idx, raw_line in enumerate(fh):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ev = _extract_event(obj, file_path, line_idx)
                    if ev is None:
                        continue
                    raw_events_seen += 1
                    prev = best_by_key.get(ev.dedup_key)
                    if prev is None:
                        best_by_key[ev.dedup_key] = ev
                    else:
                        prev_score = (prev.has_stop_reason, prev.output_tokens, prev.line_idx)
                        curr_score = (ev.has_stop_reason, ev.output_tokens, ev.line_idx)
                        if curr_score >= prev_score:
                            best_by_key[ev.dedup_key] = ev
        except OSError:
            continue

        if not best_by_key:
            continue

        by_lane: dict[str, list[_ParsedEvent]] = {"main": [], "subagents": []}
        for ev in best_by_key.values():
            by_lane[ev.lane].append(ev)

        for lane_name, lane_events in by_lane.items():
            if not lane_events:
                continue
            lane_events.sort(key=lambda e: (e.timestamp_epoch or 0.0, e.line_idx))
            dedup_total += len(lane_events)
            lane_stats = _compute_lane_stats(
                lane_events,
                input_price_per_mtok=input_price_per_mtok,
            )
            if lane_name == "main":
                main_stats_list.append(lane_stats)
            else:
                sub_stats_list.append(lane_stats)
            models = tuple(sorted({e.model for e in lane_events if e.model}))
            sessions.append(
                ClaudeSessionAudit(
                    path=str(file_path),
                    session_id=lane_events[0].session_id,
                    lane=lane_name,
                    models=models,
                    stats=lane_stats,
                )
            )

    sessions.sort(key=lambda s: s.stats.total_prompt_tokens, reverse=True)
    return ClaudeAuditReport(
        files_scanned=len(files),
        raw_events_seen=raw_events_seen,
        deduplicated_turns=dedup_total,
        main=_merge_lane_stats(main_stats_list),
        subagents=_merge_lane_stats(sub_stats_list),
        sessions=tuple(sessions),
    )


__all__ = [
    "ClaudeAuditReport",
    "ClaudeLaneStats",
    "ClaudeSessionAudit",
    "audit_claude_transcripts",
    "discover_claude_transcripts",
]
