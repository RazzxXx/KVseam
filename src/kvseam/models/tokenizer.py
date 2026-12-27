"""Token counting abstraction with strict exact-vs-heuristic provenance."""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from kvseam.models.types import TokenCountMode

_OPENAI_PREFIX_WITH_DASH: tuple[str, ...] = (
    "gpt-",
    "chatgpt-4o",
    "text-embedding-",
)

_OPENAI_BOUNDARY_NAMES: tuple[str, ...] = (
    "o1",
    "o3",
    "o4",
    "davinci",
    "curie",
    "babbage",
    "ada",
)


@dataclass(frozen=True, slots=True)
class TokenCountResult:
    """Token count together with the exact provenance mode used."""

    count: int
    mode: TokenCountMode
    encoding_name: str | None = None


def estimate_tokens_heuristic(text: str) -> int:
    """Return a conservative character-based estimate (~4 chars/token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def is_tiktoken_exact_model(model: str | None) -> bool:
    """Return True only for OpenAI model families with known tiktoken vocabularies."""
    if not model:
        return False
    normalized = model.strip().lower()
    if any(normalized.startswith(prefix) for prefix in _OPENAI_PREFIX_WITH_DASH):
        return True
    for base in _OPENAI_BOUNDARY_NAMES:
        if normalized == base or normalized.startswith(f"{base}-"):
            return True
    return False


@lru_cache(maxsize=32)
def _load_tiktoken_encoding(model: str) -> Any:
    tiktoken = importlib.import_module("tiktoken")
    return tiktoken.encoding_for_model(model)


def count_tokens(
    text: str,
    model: str | None = None,
    *,
    allow_tiktoken: bool = True,
) -> TokenCountResult:
    """Count tokens using tiktoken for exact OpenAI models, else char heuristic.

    Never mislabels non-OpenAI models (e.g. Claude, Llama, Qwen) as exact.
    """
    if allow_tiktoken and model and is_tiktoken_exact_model(model):
        try:
            encoding = _load_tiktoken_encoding(model.strip())
            token_count = len(encoding.encode(text)) if text else 0
            enc_name = getattr(encoding, "name", None)
            return TokenCountResult(
                count=token_count,
                mode=TokenCountMode.EXACT_TIKTOKEN,
                encoding_name=enc_name if isinstance(enc_name, str) else None,
            )
        except (ImportError, KeyError, ValueError, OSError):
            pass

    return TokenCountResult(
        count=estimate_tokens_heuristic(text),
        mode=TokenCountMode.ESTIMATED_CHAR_HEURISTIC,
        encoding_name=None,
    )


__all__ = [
    "TokenCountResult",
    "count_tokens",
    "estimate_tokens_heuristic",
    "is_tiktoken_exact_model",
]
