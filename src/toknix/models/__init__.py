"""Shared domain models, parsers, and token counter for Toknix."""

from toknix.models.parsers import (
    SSETelemetryAccumulator,
    build_raw_prefix_bytes,
    detect_provider,
    extract_response_telemetry,
    parse_request_payload,
)
from toknix.models.tokenizer import (
    TokenCountResult,
    count_tokens,
    estimate_tokens_heuristic,
    is_tiktoken_exact_model,
)
from toknix.models.types import (
    BlockAlignment,
    CacheTelemetry,
    CapturedTurn,
    DivergenceReport,
    NormalizedMessage,
    NormalizedPayload,
    ProviderFormat,
    RootCauseCode,
    SessionInfo,
    SystemBlock,
    TokenCountMode,
    ToolSpec,
    canonical_json,
    sha256_hex,
)

__all__ = [
    "BlockAlignment",
    "CacheTelemetry",
    "CapturedTurn",
    "DivergenceReport",
    "NormalizedMessage",
    "NormalizedPayload",
    "ProviderFormat",
    "RootCauseCode",
    "SSETelemetryAccumulator",
    "SessionInfo",
    "SystemBlock",
    "TokenCountMode",
    "TokenCountResult",
    "ToolSpec",
    "build_raw_prefix_bytes",
    "canonical_json",
    "count_tokens",
    "detect_provider",
    "estimate_tokens_heuristic",
    "extract_response_telemetry",
    "is_tiktoken_exact_model",
    "parse_request_payload",
    "sha256_hex",
]
