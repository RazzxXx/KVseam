"""Self-contained HTML and Markdown report layer for Toknix."""

from toknix.report.demo import DEMO_MODEL, DEMO_SESSION_ID, build_demo_turns, generate_demo_report
from toknix.report.html import render_xray_html, write_xray_report
from toknix.report.live import render_live_dashboard
from toknix.report.markdown import render_gate_markdown

__all__ = [
    "DEMO_MODEL",
    "DEMO_SESSION_ID",
    "build_demo_turns",
    "generate_demo_report",
    "render_gate_markdown",
    "render_live_dashboard",
    "render_xray_html",
    "write_xray_report",
]
