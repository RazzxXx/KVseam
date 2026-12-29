"""Terminal control-sequence sanitizer to prevent ANSI/OSC/CSI spoofing."""

from __future__ import annotations

import re

_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?")
_DCS_APC_PM_RE = re.compile(r"(?:\x1b[PX^_]|\x90|\x98|\x9e|\x9f)[^\x1b\x9c]*(?:\x1b\\|\x9c)?")
_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ESC_SEQ_RE = re.compile(r"\x1b[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize_terminal_text(text: str) -> str:
    """Strip ANSI/OSC/CSI/DCS/APC/PM escape sequences and control chars except ``\\n``/``\\t``."""
    if not text:
        return text
    cleaned = text.replace("\r\n", "\n")
    cleaned = _OSC_RE.sub("", cleaned)
    cleaned = _DCS_APC_PM_RE.sub("", cleaned)
    cleaned = _CSI_RE.sub("", cleaned)
    cleaned = _ESC_SEQ_RE.sub("", cleaned)
    return _CTRL_RE.sub("", cleaned)


__all__ = ["sanitize_terminal_text"]
