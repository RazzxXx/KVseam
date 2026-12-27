"""Self-contained HTML and Markdown report layer for Toknix."""

from toknix.report.html import render_xray_html, write_xray_report
from toknix.report.live import render_live_dashboard
from toknix.report.markdown import render_gate_markdown

__all__ = [
    "render_gate_markdown",
    "render_live_dashboard",
    "render_xray_html",
    "write_xray_report",
]
