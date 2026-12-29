"""Self-contained interactive HTML KV-Block X-Ray report (zero external assets)."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from kvseam.analyzer import (
    SessionAnalysis,
    SimulationReport,
    analyze_session,
    load_session_turns,
    simulate_what_if,
)
from kvseam.models import CapturedTurn, count_tokens

_MAX_RENDERED_BLOCKS_PER_ROW = 96


def _safe_json_for_script(obj: Any) -> str:
    """Serialize *obj* to JSON safe to embed inside an HTML ``<script>`` tag."""
    raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _build_turn_rows(
    analysis: SessionAnalysis,
    turns: Sequence[CapturedTurn],
) -> list[dict[str, Any]]:
    ordered = sorted(turns, key=lambda t: t.seq_num)
    reports_by_seq = {rep.seq_num: rep for rep in analysis.turn_reports}
    rows: list[dict[str, Any]] = []

    for idx, turn in enumerate(ordered):
        rep = reports_by_seq.get(turn.seq_num)
        block_size = analysis.block_size
        if rep is not None:
            al = rep.alignment
            total_blocks = al.total_blocks
            reusable = al.reusable_blocks
            invalidated = al.invalidated_blocks
            first_div_block = al.first_divergent_block
            causes = [c.value for c in rep.root_causes]
            summary = rep.summary
            recommendation = rep.recommendation
            culprit_section = al.culprit_section
            culprit_field = rep.culprit_field
            json_path = rep.json_path
            diff_before = rep.diff_snippet_before
            diff_after = rep.diff_snippet_after
            wasted_tokens = al.wasted_recompute_tokens
            evicted_tokens = rep.evicted_tokens
            compared_to = rep.compared_to_seq_num
            first_div_byte = al.first_divergent_byte
            first_div_token = al.first_divergent_token
        else:
            norm = turn.normalized_payload
            if norm is not None:
                text = norm.raw_prefix_bytes.decode("utf-8", errors="replace")
                tok_count = count_tokens(text, model=turn.model or None).count
            else:
                tok_count = turn.telemetry.prompt_tokens or 0
            total_blocks = math.ceil(tok_count / block_size) if tok_count > 0 else 0
            reusable = 0
            invalidated = 0
            first_div_block = None
            causes = ["none"]
            summary = "Initial turn (cold baseline)." if idx == 0 else "No comparison available."
            recommendation = "Baseline turn populates initial KV-cache blocks."
            culprit_section = None
            culprit_field = None
            json_path = None
            diff_before = None
            diff_after = None
            wasted_tokens = 0
            evicted_tokens = 0
            compared_to = None
            first_div_byte = None
            first_div_token = None

        display_blocks = min(total_blocks, _MAX_RENDERED_BLOCKS_PER_ROW)
        scale = (total_blocks / display_blocks) if display_blocks > 0 else 1.0
        blocks: list[str] = []
        for b_idx in range(display_blocks):
            orig_idx = int(b_idx * scale)
            if idx == 0:
                blocks.append("new")
            elif first_div_block is None:
                blocks.append("reused" if orig_idx < reusable else "new")
            elif orig_idx < reusable:
                blocks.append("reused")
            elif orig_idx == first_div_block or (
                b_idx > 0 and int((b_idx - 1) * scale) < first_div_block < orig_idx
            ):
                blocks.append("culprit")
            else:
                blocks.append("invalidated")

        rows.append(
            {
                "seq_num": turn.seq_num,
                "compared_to_seq_num": compared_to,
                "model": turn.model or "-",
                "provider": turn.provider.value,
                "ttft_ms": turn.ttft_ms,
                "total_latency_ms": turn.total_latency_ms,
                "cached_tokens": turn.telemetry.cached_tokens,
                "prompt_tokens": turn.telemetry.prompt_tokens,
                "token_count_mode": turn.telemetry.token_count_mode.value,
                "total_blocks": total_blocks,
                "reusable_blocks": reusable,
                "invalidated_blocks": invalidated,
                "wasted_tokens": wasted_tokens,
                "evicted_tokens": evicted_tokens,
                "truncated_blocks": total_blocks > _MAX_RENDERED_BLOCKS_PER_ROW,
                "blocks": blocks,
                "root_causes": causes,
                "culprit_section": culprit_section,
                "culprit_field": culprit_field,
                "json_path": json_path,
                "first_divergent_byte": first_div_byte,
                "first_divergent_token": first_div_token,
                "first_divergent_block": first_div_block,
                "summary": summary,
                "recommendation": recommendation,
                "diff_before": diff_before,
                "diff_after": diff_after,
                "healed": turn.healed,
                "heal_actions": list(turn.heal_actions),
                "redacted": turn.redacted,
            }
        )
    return rows


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>KVSeam KV-Block X-Ray Report</title>
<style>
  :root {
    --bg: #0d1117;
    --panel: #161b22;
    --border: #30363d;
    --text: #e6edf3;
    --muted: #8b949e;
    --green: #2ea043;
    --yellow: #d29922;
    --red: #f85149;
    --blue: #388bfd;
    --cyan: #58a6ff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px;
    background: var(--bg);
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 13px;
    line-height: 1.5;
  }
  .wrap { max-width: 1180px; margin: 0 auto; }
  header {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    border-bottom: 1px solid var(--border);
    padding-bottom: 12px;
    margin-bottom: 18px;
  }
  h1 { margin: 0; font-size: 20px; color: var(--cyan); }
  h2 { margin: 0 0 12px 0; font-size: 14px; color: var(--text); }
  .meta { color: var(--muted); font-size: 12px; }
  .banner {
    background: rgba(210, 153, 34, 0.14);
    border: 1px solid var(--yellow);
    color: #f2cc60;
    padding: 10px 14px;
    border-radius: 6px;
    margin-bottom: 18px;
  }
  .kpis {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 14px;
  }
  .kpi-label { color: var(--muted); font-size: 11px; text-transform: uppercase; }
  .kpi-val { font-size: 22px; font-weight: 700; margin-top: 4px; }
  .kpi-sub { color: var(--muted); font-size: 11px; margin-top: 4px; }
  .legend { display: flex; gap: 16px; flex-wrap: wrap; margin-bottom: 10px; font-size: 11px; }
  .legend-item { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); }
  .swatch { width: 11px; height: 11px; border-radius: 2px; display: inline-block; }
  .sw-reused { background: var(--green); }
  .sw-culprit { background: var(--yellow); }
  .sw-invalidated { background: var(--red); }
  .sw-new { background: var(--blue); }
  .row {
    display: grid;
    grid-template-columns: 90px 1fr 190px;
    gap: 12px;
    align-items: center;
    padding: 8px;
    border-radius: 6px;
    border: 1px solid transparent;
    cursor: pointer;
  }
  .row:hover, .row.active { background: #1f2630; border-color: var(--cyan); }
  .blocks { display: flex; flex-wrap: wrap; gap: 2px; }
  .blk { width: 10px; height: 14px; border-radius: 2px; }
  .blk.reused { background: var(--green); }
  .blk.culprit { background: var(--yellow); }
  .blk.invalidated { background: var(--red); }
  .blk.new { background: var(--blue); }
  .badge {
    font-size: 11px;
    color: var(--muted);
    text-align: right;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .detail {
    margin-top: 14px;
    padding: 14px;
    background: #0f141b;
    border: 1px solid var(--border);
    border-radius: 6px;
  }
  .diff-box {
    margin-top: 8px;
    padding: 8px 10px;
    background: #090c10;
    border: 1px solid var(--border);
    border-radius: 4px;
    white-space: pre-wrap;
    word-break: break-all;
    font-size: 12px;
  }
  .diff-del { color: #ff7b72; }
  .diff-add { color: #7ee787; }
  .bar-row {
    display: grid;
    grid-template-columns: 120px 1fr 70px;
    gap: 10px;
    align-items: center;
    margin: 8px 0;
  }
  .bar-track {
    height: 14px;
    background: #090c10;
    border: 1px solid var(--border);
    border-radius: 4px;
    overflow: hidden;
  }
  .bar-fill { height: 100%; }
  table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  .num { text-align: right; }
  .grid-2 { display: grid; grid-template-columns: 1fr; gap: 16px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>KVSeam KV-Block X-Ray</h1>
    <div id="hdr-meta" class="meta"></div>
  </header>
  <div id="est-banner" class="banner" style="display:none"></div>
  <div id="redact-banner" class="banner" style="display:none"></div>
  <section id="kpis" class="kpis"></section>
  <div class="grid-2">
    <section class="card">
      <h2>KV-Block Heatmap (click a turn to inspect diff &amp; recommendation)</h2>
      <div class="legend">
        <span class="legend-item"><span class="swatch sw-reused"></span>Reused block</span>
        <span class="legend-item">
          <span class="swatch sw-culprit"></span>First divergent block
        </span>
        <span class="legend-item">
          <span class="swatch sw-invalidated"></span>Invalidated cascade
        </span>
        <span class="legend-item">
          <span class="swatch sw-new"></span>Cold baseline / new suffix
        </span>
      </div>
      <div id="heatmap"></div>
      <div id="detail" class="detail"></div>
    </section>
    <section class="card">
      <h2>What-If Simulator (Offline Before vs. After)</h2>
      <div id="sim-bars"></div>
      <div id="sim-summary" class="meta" style="margin-top:8px"></div>
      <table id="sim-table">
        <thead>
          <tr>
            <th>Fix</th>
            <th class="num">Reuse After</th>
            <th class="num">Tokens Rescued</th>
            <th class="num">Blocks Rescued</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
      <div class="meta" style="margin-top:8px">
        Note: Individual fixes are non-additive &mdash; an earlier prefix break
        (e.g. in system or tool ordering) masks downstream fixes (e.g. schema key
        canonicalization) until applied together.
      </div>
      <div id="cost-ttl" class="detail" style="margin-top:12px"></div>
    </section>
  </div>
</div>
<script id="kvseam-data" type="application/json">__KVSEAM_DATA__</script>
<script>
(function() {
  var data = JSON.parse(document.getElementById("kvseam-data").textContent);
  var analysis = data.analysis;
  var sim = data.simulation;
  var turns = data.turns;

  function fmtPct(v) { return v === null || v === undefined ? "-" : (v * 100).toFixed(1) + "%"; }
  function fmtMs(v) { return v === null || v === undefined ? "-" : v.toFixed(1) + "ms"; }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  document.getElementById("hdr-meta").textContent =
    "session=" + analysis.session_id +
    " | turns=" + analysis.turn_count +
    " | block_size=" + analysis.block_size;

  if (analysis.is_estimated) {
    var banner = document.getElementById("est-banner");
    banner.style.display = "block";
    banner.textContent =
      "Transparency notice: one or more models use ESTIMATED_CHAR_HEURISTIC token counts " +
      "(~4 chars/token). KV block boundaries shown below are approximate estimates, " +
      "not exact backend tokenizer boundaries.";
  }

  if (analysis.redacted_turns && analysis.redacted_turns > 0) {
    var rBanner = document.getElementById("redact-banner");
    rBanner.style.display = "block";
    rBanner.textContent =
      "Privacy mode (--redact): " + analysis.redacted_turns +
      " turn(s) have plaintext stripped; SHA-256 hashes, tool names, and block metrics " +
      "are preserved for offline forensics.";
  }

  var topCause = analysis.root_cause_counts.length > 0
    ? analysis.root_cause_counts[0].code
    : "none";
  var topCount = analysis.root_cause_counts.length > 0
    ? analysis.root_cause_counts[0].count + " turn(s)"
    : "clean session";
  var backendText = analysis.backend_cached_tokens !== null
    ? analysis.backend_cached_tokens + " backend cached"
    : "not reported";

  var reuseLabel = analysis.is_estimated ? "estimated boundaries" : "tiktoken (canonical prefix)";
  var evictedTot = analysis.total_evicted_tokens || 0;
  var wasteSub = backendText + " | " + evictedTot + " evicted | " +
    analysis.invalidated_blocks + " blk inv.";
  var ttftVal = fmtMs(analysis.ttft_p50_ms) + " / " + fmtMs(analysis.ttft_p95_ms);
  var kpiItems = [
    ["Theoretical Prefix Overlap", fmtPct(analysis.prefix_reuse_rate), reuseLabel],
    ["Backend Cache Hit Rate", fmtPct(analysis.backend_cache_hit_rate), backendText],
    ["Wasted / Evicted", analysis.wasted_recompute_tokens + " / " + evictedTot + " tok", wasteSub],
    ["TTFT p50 / p95", ttftVal, "measured at proxy"],
    ["Top Root Cause", topCause, topCount]
  ];
  var kpis = document.getElementById("kpis");
  kpiItems.forEach(function(item) {
    var card = el("div", "card");
    card.appendChild(el("div", "kpi-label", item[0]));
    card.appendChild(el("div", "kpi-val", item[1]));
    card.appendChild(el("div", "kpi-sub", item[2]));
    kpis.appendChild(card);
  });

  var detailEl = document.getElementById("detail");
  function showDetail(row) {
    detailEl.textContent = "";
    var cmp = row.compared_to_seq_num !== null ? " vs #" + row.compared_to_seq_num : " (baseline)";
    var title = "Turn #" + row.seq_num + cmp;
    detailEl.appendChild(el("h2", null, title + " — " + row.root_causes.join(", ")));
    detailEl.appendChild(el("div", "meta",
      "model=" + row.model + " | provider=" + row.provider +
      " | section=" + (row.culprit_section || "-") + " | field=" + (row.culprit_field || "-") +
      " | json_path=" + (row.json_path || "-") +
      " | byte=" + (row.first_divergent_byte !== null ? row.first_divergent_byte : "-") +
      " | tok=" + (row.first_divergent_token !== null ? row.first_divergent_token : "-") +
      " | blk=" + (row.first_divergent_block !== null ? row.first_divergent_block : "-") +
      " | wasted=" + row.wasted_tokens + " tok (prefix)" +
      " | evicted=" + (row.evicted_tokens || 0) + " tok (backend)"
    ));
    detailEl.appendChild(el("p", null, "Summary: " + row.summary));
    detailEl.appendChild(el("p", null, "Recommendation: " + row.recommendation));
    if (row.healed || (row.heal_actions && row.heal_actions.length > 0)) {
      var hText = row.heal_actions.length > 0 ? row.heal_actions.join(", ") : "applied";
      detailEl.appendChild(el("p", "meta", "Healer: " + hText));
    }
    if (row.diff_before !== null || row.diff_after !== null) {
      var box = el("div", "diff-box");
      box.appendChild(el("div", "diff-del", "- " + (row.diff_before || "")));
      box.appendChild(el("div", "diff-add", "+ " + (row.diff_after || "")));
      detailEl.appendChild(box);
    }
  }

  var heatmap = document.getElementById("heatmap");
  var rowNodes = [];
  turns.forEach(function(row, idx) {
    var rowEl = el("div", "row");
    rowEl.appendChild(el("div", null, "#" + row.seq_num + " (" + fmtMs(row.ttft_ms) + ")"));
    var blkWrap = el("div", "blocks");
    row.blocks.forEach(function(state) {
      blkWrap.appendChild(el("span", "blk " + state));
    });
    if (row.truncated_blocks) {
      blkWrap.appendChild(el("span", "meta", " …(" + row.total_blocks + " blks)"));
    }
    rowEl.appendChild(blkWrap);
    var flags = [];
    if (row.healed) flags.push("healed");
    if (row.redacted) flags.push("redacted");
    var badgeText = flags.length > 0
      ? row.root_causes[0] + " [" + flags.join(",") + "]"
      : row.root_causes[0];
    rowEl.appendChild(el("div", "badge", badgeText));
    rowEl.addEventListener("click", function() {
      rowNodes.forEach(function(n) { n.classList.remove("active"); });
      rowEl.classList.add("active");
      showDetail(row);
    });
    heatmap.appendChild(rowEl);
    rowNodes.push(rowEl);
    if (idx === turns.length - 1) {
      rowEl.classList.add("active");
      showDetail(row);
    }
  });
  if (turns.length === 0) {
    detailEl.textContent = "No turns recorded in this session.";
  }

  var bars = document.getElementById("sim-bars");
  function addBar(label, val, color) {
    var pct = val === null || val === undefined ? 0 : Math.max(0, Math.min(100, val * 100));
    var r = el("div", "bar-row");
    r.appendChild(el("div", null, label));
    var track = el("div", "bar-track");
    var fill = el("div", "bar-fill");
    fill.style.width = pct.toFixed(1) + "%";
    fill.style.background = color;
    track.appendChild(fill);
    r.appendChild(track);
    r.appendChild(el("div", "num", fmtPct(val)));
    bars.appendChild(r);
  }
  addBar("Actual", sim.baseline_prefix_reuse_rate, "var(--red)");
  addBar("Simulated", sim.simulated_prefix_reuse_rate, "var(--green)");
  document.getElementById("sim-summary").textContent =
    "Offline simulation rescues " + sim.tokens_rescued + " tokens / " + sim.blocks_rescued +
    " blocks (wasted " + sim.baseline_wasted_tokens + " -> " +
    sim.simulated_wasted_tokens + " tok).";

  var tbody = document.querySelector("#sim-table tbody");
  sim.fix_impacts.forEach(function(fix) {
    var tr = el("tr");
    tr.appendChild(el("td", null, fix.fix_id));
    tr.appendChild(el("td", "num", fmtPct(fix.simulated_prefix_reuse_rate)));
    tr.appendChild(el("td", "num", fix.tokens_rescued));
    tr.appendChild(el("td", "num", fix.blocks_rescued));
    tbody.appendChild(tr);
  });

  var costBox = document.getElementById("cost-ttl");
  var ttl = sim.ttl_simulation;
  costBox.appendChild(el("h2", null, "Est. Cost & TTL Impact (5m vs 1h)"));
  if (sim.est_actual_cost_usd === null || sim.est_actual_cost_usd === undefined) {
    costBox.appendChild(el("div", "meta",
      "Local inference ($0 API cost — pass --input-price to model cloud cost)."
    ));
  } else {
    costBox.appendChild(el("div", "meta",
      "model=" + sim.pricing_model + " | est. USD as of " + sim.pricing_as_of +
      " ($" + sim.input_price_per_mtok_usd + "/MTok input) | " +
      "actual=$" + sim.est_actual_cost_usd.toFixed(4) +
      " | wasted=$" + (sim.est_wasted_cost_usd || 0).toFixed(4) +
      " | simulated=$" + (sim.est_simulated_cost_usd || 0).toFixed(4) +
      " | est. savings=$" + (sim.est_savings_usd || 0).toFixed(4)
    ));
  }
  if (ttl) {
    var ttlLine = "TTL 5m vs 1h: rec=" + ttl.recommendation +
      " (rewrites 5m=" + ttl.rewrites_5m + ", 1h=" + ttl.rewrites_1h + ") — " + ttl.reason;
    costBox.appendChild(el("p", null, ttlLine));
  }
})();
</script>
</body>
</html>
"""


def render_xray_html(
    analysis: SessionAnalysis,
    simulation: SimulationReport,
    turns: Sequence[CapturedTurn],
) -> str:
    """Render a self-contained interactive HTML KV-Block X-Ray report."""
    payload = {
        "analysis": analysis.to_dict(),
        "simulation": simulation.to_dict(),
        "turns": _build_turn_rows(analysis, turns),
    }
    return _HTML_TEMPLATE.replace("__KVSEAM_DATA__", _safe_json_for_script(payload))


def write_xray_report(
    source: Path | str,
    output_path: Path | str,
    *,
    session_id: str | None = None,
    block_size: int = 16,
    input_price_per_mtok: float | None = None,
    ttl_seconds: int | None = None,
) -> Path:
    """Load *source*, analyze + simulate offline, and write an HTML X-Ray report."""
    resolved_session, turns = load_session_turns(source, session_id=session_id)
    analysis = analyze_session(
        turns,
        session_id=resolved_session,
        block_size=block_size,
        ttl_seconds=ttl_seconds,
    )
    simulation = simulate_what_if(
        turns,
        session_id=resolved_session,
        block_size=block_size,
        input_price_per_mtok=input_price_per_mtok,
        ttl_seconds=ttl_seconds,
    )
    html = render_xray_html(analysis, simulation, turns)
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    return target


__all__ = ["render_xray_html", "write_xray_report"]
