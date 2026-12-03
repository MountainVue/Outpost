"""Typed failures returned to front-ends as JSON-RPC errors.

Moonraker wraps an agent's error object as the ``data`` of its own error, so a
front-end reads ``error.data.data.reason`` to branch. ``reason`` is the stable
part of the contract; ``message`` is diagnostic English and is never shown to
users verbatim.
"""

from __future__ import annotations

from typing import Any


class OutpostError(Exception):
    code = -32000

    def __init__(self, reason: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.details = details

    def to_jsonrpc(self) -> dict[str, Any]:
        data: dict[str, Any] = {"reason": self.reason}
        if self.details:
            data["details"] = self.details
        return {"code": self.code, "message": self.message, "data": data}


class InvalidParams(OutpostError):
    code = -32602

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__("invalid_params", message, **details)


class MethodNotFound(OutpostError):
    code = -32601

    def __init__(self, method: str) -> None:
        super().__init__("method_not_found", f"Unknown method {method!r}", method=method)
