"""Reproducible KV-cache benchmark scenarios for mock and real local runtimes."""

from __future__ import annotations

import argparse
import json
import platform
import shlex
import sys
from pathlib import Path
from typing import Any

import httpx

from toknix import __version__
from toknix.analyzer import analyze_session, simulate_what_if
from toknix.proxy import BackgroundProxyServer, ProxyConfig
from toknix.report import render_xray_html
from toknix.store import SessionStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}_{i}" for i in range(count))


def _tool_def(name: str, desc: str, *, reverse_keys: bool = False) -> dict[str, Any]:
    props = (
        {"limit": {"type": "integer"}, "query": {"type": "string"}}
        if reverse_keys
        else {"query": {"type": "string"}, "limit": {"type": "integer"}}
    )
    params = (
        {"properties": props, "type": "object"}
        if reverse_keys
        else {"type": "object", "properties": props}
    )
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": params,
        },
    }


def _build_scenario_requests(scenario: str, model: str) -> list[dict[str, Any]]:
    base_sys = _words("system_rule", 60)
    tool_alpha = _tool_def("alpha_search", "Search workspace files")
    tool_beta = _tool_def("beta_read", "Read file slices")

    if scenario == "stable_baseline":
        return [
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Turn one question."},
                ],
                "tools": [tool_alpha, tool_beta],
            },
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Turn one question."},
                    {"role": "assistant", "content": "Turn one answer."},
                    {"role": "user", "content": "Turn two question."},
                ],
                "tools": [tool_alpha, tool_beta],
            },
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Turn one question."},
                    {"role": "assistant", "content": "Turn one answer."},
                    {"role": "user", "content": "Turn two question."},
                    {"role": "assistant", "content": "Turn two answer."},
                    {"role": "user", "content": "Turn three question."},
                ],
                "tools": [tool_alpha, tool_beta],
            },
        ]

    if scenario == "volatile_system_timestamp":
        return [
            {
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": f"timestamp=2026-12-27T00:00:0{i}Z {base_sys}",
                    },
                    {"role": "user", "content": f"Question {i}"},
                ],
                "tools": [tool_alpha, tool_beta],
            }
            for i in range(1, 4)
        ]

    if scenario == "tool_order_drift":
        return [
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Step 1"},
                ],
                "tools": [tool_alpha, tool_beta],
            },
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Step 1"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "Step 2"},
                ],
                "tools": [tool_beta, tool_alpha],
            },
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Step 1"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "Step 2"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": "Step 3"},
                ],
                "tools": [tool_alpha, tool_beta],
            },
        ]

    if scenario == "tool_schema_key_mutation":
        return [
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Run query 1"},
                ],
                "tools": [_tool_def("alpha_search", "Search workspace files", reverse_keys=False)],
            },
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "Run query 1"},
                    {"role": "assistant", "content": "Done"},
                    {"role": "user", "content": "Run query 2"},
                ],
                "tools": [_tool_def("alpha_search", "Search workspace files", reverse_keys=True)],
            },
        ]

    if scenario == "history_compaction_shift":
        return [
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": _words("early_msg", 24)},
                    {"role": "assistant", "content": _words("early_reply", 24)},
                    {"role": "user", "content": "Follow-up question."},
                ],
            },
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": base_sys},
                    {"role": "user", "content": "COMPACTED_SUMMARY: earlier context"},
                    {"role": "user", "content": "Follow-up question."},
                    {"role": "user", "content": "Another follow-up."},
                ],
            },
        ]

    raise ValueError(f"Unknown scenario: {scenario}")


_SCENARIOS = (
    "stable_baseline",
    "volatile_system_timestamp",
    "tool_order_drift",
    "tool_schema_key_mutation",
    "history_compaction_shift",
)


def _detect_runtime_version(upstream_url: str) -> str | None:
    try:
        resp = httpx.get(f"{upstream_url.rstrip('/')}/api/version", timeout=3.0)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("version"):
                return f"ollama {data['version']}"
    except Exception:
        pass
    return None


def _run_against_upstream(
    *,
    upstream_url: str,
    model: str,
    provider: str,
    db_path: Path,
    block_size: int,
    output_dir: Path,
    runtime_label: str,
) -> dict[str, Any]:
    endpoint = "/api/chat" if provider == "ollama" else "/v1/chat/completions"
    scenario_results: list[dict[str, Any]] = []
    combined_session_id = "benchmark-demo"

    for scenario in _SCENARIOS:
        requests = _build_scenario_requests(scenario, model=model)
        cfg = ProxyConfig(
            upstream_url=upstream_url,
            host="127.0.0.1",
            port=0,
            db_path=db_path,
            session_id=scenario,
        )
        with (
            BackgroundProxyServer(cfg) as srv,
            httpx.Client(base_url=srv.base_url, timeout=120.0) as client,
        ):
            for req in requests:
                payload = dict(req)
                payload["stream"] = False
                if provider == "ollama":
                    payload["options"] = {"num_predict": 8, "temperature": 0}
                else:
                    payload["max_tokens"] = 8
                resp = client.post(endpoint, json=payload)
                resp.raise_for_status()

        with SessionStore(db_path) as store:
            turns = store.list_turns(scenario)
        analysis = analyze_session(turns, session_id=scenario, block_size=block_size)
        sim = simulate_what_if(turns, session_id=scenario, block_size=block_size)
        scenario_results.append(
            {
                "scenario": scenario,
                "analysis": analysis.to_dict(),
                "simulation": sim.to_dict(),
            }
        )

    # Generate HTML X-Ray for the showcase scenario with rich drift + What-If delta
    with SessionStore(db_path) as store:
        demo_turns = store.list_turns("volatile_system_timestamp")
        combined_session_id = "volatile_system_timestamp"
    demo_analysis = analyze_session(
        demo_turns,
        session_id=combined_session_id,
        block_size=block_size,
    )
    demo_sim = simulate_what_if(
        demo_turns,
        session_id=combined_session_id,
        block_size=block_size,
    )
    html_path = output_dir / "xray.html"
    html_path.write_text(render_xray_html(demo_analysis, demo_sim, demo_turns), encoding="utf-8")

    return {
        "toknix_version": __version__,
        "python_version": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "runtime": runtime_label,
        "upstream_url": upstream_url,
        "provider": provider,
        "model": model,
        "block_size": block_size,
        "command": "python " + " ".join(shlex.quote(arg) for arg in sys.argv),
        "scenarios": scenario_results,
        "html_report": str(html_path),
    }


def _resolve_provider(mode: str, upstream_url: str, provider: str) -> str:
    if provider != "auto":
        return provider
    if mode == "mock":
        return "ollama"
    low = upstream_url.lower()
    if ":11434" in low or "ollama" in low:
        return "ollama"
    return "openai"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run reproducible Toknix KV-cache scenarios.")
    parser.add_argument("--mode", choices=["mock", "upstream"], default="mock")
    parser.add_argument("--upstream", default="http://127.0.0.1:11434")
    parser.add_argument("--model", default="llama3.1:8b")
    parser.add_argument("--provider", choices=["auto", "ollama", "openai"], default="auto")
    parser.add_argument("--block-size", type=int, default=16)
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/toknix_bench"))
    args = parser.parse_args(argv)

    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    db_path = output_dir / "scenarios.sqlite"
    if db_path.exists():
        db_path.unlink()

    resolved_provider = _resolve_provider(args.mode, args.upstream, args.provider)

    if args.mode == "mock":
        tests_dir = str(_REPO_ROOT / "tests")
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        import socket
        import threading
        import time

        import uvicorn
        from mock_upstream import create_mock_upstream

        mock_app, _ = create_mock_upstream(block_size=args.block_size, max_blocks=128)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        port = int(sock.getsockname()[1])
        server = uvicorn.Server(
            uvicorn.Config(mock_app, host="127.0.0.1", port=port, log_level="error")
        )
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.perf_counter() + 5.0
        while not server.started and time.perf_counter() < deadline:
            time.sleep(0.01)
        try:
            results = _run_against_upstream(
                upstream_url=f"http://127.0.0.1:{port}",
                model=args.model,
                provider=resolved_provider,
                db_path=db_path,
                block_size=args.block_size,
                output_dir=output_dir,
                runtime_label=f"mock_upstream (block_size={args.block_size}, max_blocks=128)",
            )
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)
            sock.close()
    else:
        runtime_label = _detect_runtime_version(args.upstream) or f"upstream ({resolved_provider})"
        results = _run_against_upstream(
            upstream_url=args.upstream,
            model=args.model,
            provider=resolved_provider,
            db_path=db_path,
            block_size=args.block_size,
            output_dir=output_dir,
            runtime_label=runtime_label,
        )

    json_path = output_dir / "results.json"
    json_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"Wrote {json_path} and {results['html_report']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
