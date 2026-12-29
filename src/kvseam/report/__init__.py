"""Self-contained HTML and Markdown report layer for KVSeam."""

from kvseam.report.demo import DEMO_MODEL, DEMO_SESSION_ID, build_demo_turns, generate_demo_report
from kvseam.report.html import render_xray_html, write_xray_report
from kvseam.report.live import render_live_dashboard
from kvseam.report.markdown import render_gate_markdown
from kvseam.report.terminal import sanitize_terminal_text

__all__ = [
    "DEMO_MODEL",
    "DEMO_SESSION_ID",
    "build_demo_turns",
    "generate_demo_report",
    "render_gate_markdown",
    "render_live_dashboard",
    "render_xray_html",
    "sanitize_terminal_text",
    "write_xray_report",
]
