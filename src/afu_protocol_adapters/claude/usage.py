"""Bounded Anthropic response observation; never expose response text to logs."""

import json

FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
STOP_REASONS = {"end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal"}
ERROR_TYPES = {
    "invalid_request_error",
    "authentication_error",
    "permission_error",
    "not_found_error",
    "request_too_large",
    "rate_limit_error",
    "api_error",
    "overloaded_error",
}


def usage_numbers(value):
    if not isinstance(value, dict):
        return {}
    return {k: value[k] for k in FIELDS if type(value.get(k)) is int and value[k] >= 0}


class ResponseObservation:
    """Observe after forwarding chunks; bounded memory, no changes to transport."""

    LIMIT = 8 * 1024 * 1024

    def __init__(self, streaming=False):
        self.streaming = streaming
        self.data = bytearray()
        self.overflow = False
        self.error = None
        self.upstream_error_type = None

    def feed(self, chunk):
        if len(self.data) + len(chunk) > self.LIMIT:
            self.overflow = True
            self.data.clear()
        if not self.overflow:
            self.data.extend(chunk)

    def result(self):
        self.error = self.upstream_error_type = None
        usage = {}
        if self.overflow:
            self.error = "observation_limit"
            return {}, None
        try:
            if not self.streaming:
                body = json.loads(self.data)
                if not isinstance(body, dict):
                    self.error = "invalid_response"
                    return {}, None
                usage = usage_numbers(body.get("usage"))
                if body.get("type") == "error" or isinstance(body.get("error"), dict):
                    self._upstream_error(body)
                    return usage, None
                if not isinstance(body.get("content"), list):
                    self.error = "invalid_response"
                    return usage, None
                if body.get("stop_reason") not in STOP_REASONS:
                    self.error = "incomplete_response"
                    return usage, None
                return usage, body
            blocks, reason, complete, started = {}, None, False, False
            frames = bytes(self.data).replace(b"\r\n", b"\n").split(b"\n\n")
            # An unterminated SSE frame is not dispatched by the client.
            for frame in frames[:-1]:
                data = b"\n".join(
                    line[5:].strip() for line in frame.splitlines() if line.startswith(b"data:")
                )
                if not data:
                    continue
                event = json.loads(data)
                kind = event.get("type")
                if kind == "error":
                    self._upstream_error(event)
                    return usage, None
                if kind == "message_start":
                    started = True
                    usage.update(usage_numbers(event.get("message", {}).get("usage")))
                elif kind == "content_block_start":
                    blocks[event["index"]] = dict(event["content_block"])
                elif kind == "content_block_delta":
                    delta = event.get("delta", {})
                    block = blocks[event["index"]]
                    if delta.get("type") == "text_delta":
                        block["text"] = block.get("text", "") + delta["text"]
                    elif delta.get("type") == "thinking_delta":
                        block["thinking"] = block.get("thinking", "") + delta["thinking"]
                    elif delta.get("type") == "signature_delta":
                        block["signature"] = block.get("signature", "") + delta["signature"]
                elif kind == "message_delta":
                    usage.update(usage_numbers(event.get("usage")))
                    reason = event.get("delta", {}).get("stop_reason", reason)
                elif kind == "message_stop":
                    complete = True
            if frames[-1].strip() or not started or not complete or reason not in STOP_REASONS:
                self.error = "incomplete_response"
                return usage, None
            body = {
                "role": "assistant",
                "content": [blocks[k] for k in sorted(blocks)],
                "stop_reason": reason,
            }
            return usage, body
        except (ValueError, KeyError, TypeError, AttributeError):
            self.error = "invalid_response"
            return usage, None

    def _upstream_error(self, body):
        self.error = "upstream_error"
        error = body.get("error")
        kind = error.get("type") if isinstance(error, dict) else None
        # upstream type/message may contain secrets. Persist only fixed
        # protocol categories, never raw error text or an arbitrary type string.
        self.upstream_error_type = (
            kind if isinstance(kind, str) and kind in ERROR_TYPES else "other"
        )
