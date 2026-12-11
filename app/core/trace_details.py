"""Project the data needed to diagnose an agent call before it leaves the process."""

import json
import re
from collections.abc import Mapping
from typing import Any

from langchain_mcp_adapters.interceptors import MCPToolCallRequest, MCPToolCallResult

from app.config import config

_LIMIT = 3
_PARSE_LIMIT = 200_000
_SENSITIVE_KEY = re.compile(
    r"authorization|cookie|pass(?:word|wd)?|secret|token|credential|api[ _-]?key|private[ _-]?key",
    re.IGNORECASE,
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?ix)(["']?\b[\w-]*(?:api[_-]?key|secret|access[_-]?token|refresh[_-]?token|
        token|pass(?:word|wd)?|authorization|cookie|credential)[\w-]*["']?\s*[:=]\s*)
        (?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|(?:bearer\s+|basic\s+)?[^\s,;\]}&]+)"""
)
_CREDENTIAL_VALUE = re.compile(
    r"(?i)(?:\b(?:bearer|basic)\s+[^\s,;\]}]+|\b(?:sk-|ghp_|github_pat_|AKIA|LTAI)[a-z0-9_-]{8,}"
    r"|\beyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+|(?<=://)[^/\s@]+:[^/\s@]+(?=@))"
)
_COOKIE_HEADER = re.compile(r"(?im)(^\s*(?:cookie|set-cookie)\s*:\s*)[^\r\n]*")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)",
    re.IGNORECASE | re.DOTALL,
)


def _preview(value: str, limit: int = 360) -> str:
    # Redact before truncating so a credential crossing the preview boundary is removed whole.
    for secret in (config.dashscope_api_key, config.langfuse_secret_key.get_secret_value()):
        if secret:
            value = value.replace(secret, "[REDACTED]")
    value = _PRIVATE_KEY.sub("[REDACTED]", value)
    value = _COOKIE_HEADER.sub(r"\1[REDACTED]", value)
    value = _CREDENTIAL_ASSIGNMENT.sub(r"\1[REDACTED]", value)
    value = _CREDENTIAL_VALUE.sub("[REDACTED]", value)
    return value if len(value) <= limit else value[:limit] + "…"


def _json_value(value: object) -> object:
    if isinstance(value, str) and len(value) <= _PARSE_LIMIT:
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return None


def _fields(values: object, names: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(values, dict):
        return {}
    return {
        key: _preview(value, 160) if isinstance(value, str) else value
        for key in names
        if isinstance(value := values.get(key), (str, int, float, bool))
    }


def _arguments(args: object) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    result = {}
    for key, value in list(args.items())[:16]:
        name = _preview(key, 80)
        if _SENSITIVE_KEY.search(key):
            result[name] = "[REDACTED]"
        elif isinstance(value, str):
            result[name] = _preview(value, 240)
        elif value is None or isinstance(value, (int, float, bool)):
            result[name] = value
        else:
            result[name] = {"type": type(value).__name__, "length": len(value)} if isinstance(
                value, (dict, list)
            ) else {"type": type(value).__name__}
    return result


def mcp_payload(result: MCPToolCallResult | None) -> object:
    payload = getattr(result, "structuredContent", None)
    if isinstance(payload, dict) and set(payload) == {"result"}:
        return payload["result"]
    return payload


def mcp_result_outcome(result: MCPToolCallResult | None) -> str:
    if getattr(result, "isError", False) or getattr(result, "status", None) == "error":
        return "tool_error"
    payload = mcp_payload(result)
    if isinstance(payload, dict):
        if payload.get("error") or payload.get("success") is False:
            return "tool_error"
        if payload.get("total") == 0 or any(
            payload.get(key) == [] for key in ("data_points", "logs", "topics", "services")
        ):
            return "no_results"
    if payload is None and getattr(result, "content", None) == []:
        return "no_results"
    return "success"


def mcp_details(
    request: MCPToolCallRequest,
    result: MCPToolCallResult | None = None,
    *,
    attempts: int,
    error: Exception | None = None,
) -> dict[str, Any]:
    payload = mcp_payload(result)
    output: dict[str, Any] = {"outcome": mcp_result_outcome(result), "attempts": attempts}
    if error:
        output.update(outcome="transport_error", error_type=type(error).__name__)
    elif getattr(result, "isError", False):
        error_text = next((block.text for block in result.content if block.type == "text"), "")
        if error_text:
            output["error_preview"] = _preview(error_text, 240)
    elif isinstance(payload, dict):
        output.update(_fields(payload, (
            "total", "log_count", "took_ms", "topic_id", "topic_name", "service_name",
            "region_code", "metric_name", "interval",
        )))
        output.update(_fields(payload.get("statistics"), ("avg", "min", "max", "p95", "spike_detected")))
        topics = payload.get("topics")
        if isinstance(topics, list):
            output["topics"] = [
                _fields(topic, ("topic_id", "topic_name", "service_name", "region_code"))
                for topic in topics[:_LIMIT] if isinstance(topic, dict)
            ]
        data_points = payload.get("data_points")
        if isinstance(data_points, list):
            output["data_point_count"] = len(data_points)
            output["data_points"] = [
                _fields(point, ("timestamp", "value", "used_gb", "total_gb"))
                for point in data_points[:_LIMIT] if isinstance(point, dict)
            ]
        logs = payload.get("logs")
        if isinstance(logs, list):
            output["log_samples"] = [
                _fields(entry, ("timestamp", "level"))
                for entry in logs[:_LIMIT] if isinstance(entry, dict)
            ]
        if output["outcome"] == "tool_error" and isinstance(payload.get("error"), str):
            output["error_preview"] = _preview(payload["error"], 240)
    elif isinstance(payload, (bool, int, float)):
        output["value"] = payload

    call_id = getattr(request.runtime, "tool_call_id", None)
    return {
        "input": {
            "server": _preview(request.server_name, 80),
            "tool_call_id": _preview(call_id, 128) if isinstance(call_id, str) else None,
            "arguments": _arguments(request.args),
        },
        "output": output,
    }


def debug_span_io(name: str, attributes: Mapping[str, object]) -> dict[str, Any]:
    observation_type = attributes.get("langfuse.observation.type")
    raw_input = attributes.get("langfuse.observation.input")
    raw_output = attributes.get("langfuse.observation.output")
    if observation_type == "generation":
        message = _json_value(raw_output)
        if isinstance(message, dict):
            calls = []
            for field in ("tool_calls", "invalid_tool_calls"):
                tool_calls = message.get(field)
                if not isinstance(tool_calls, list):
                    continue
                for call in tool_calls[:8]:
                    if isinstance(call, dict):
                        detail = _fields(call, ("id", "name"))
                        args = call.get("args")
                        detail["arguments"] = _arguments(args if isinstance(args, dict) else _json_value(args))
                        if field == "invalid_tool_calls":
                            detail["outcome"] = "invalid_arguments"
                        calls.append(detail)
            if calls:
                return {"output": {"tool_calls": calls}}
    elif observation_type == "retriever" and name == "VectorStoreRetriever":
        query = _json_value(raw_input)
        if isinstance(query, dict):
            query = query.get("query") or query.get("input")
        if not isinstance(query, str):
            query = raw_input
        documents = _json_value(raw_output)
        io: dict[str, Any] = {"input": {"query": _preview(query), "top_k": config.rag_top_k}} if isinstance(
            query, str
        ) else {}
        if isinstance(documents, list):
            hits = []
            for rank, document in enumerate(documents[:_LIMIT], 1):
                if isinstance(document, dict):
                    hit = {"rank": rank}
                    if isinstance(document.get("page_content"), str):
                        hit["snippet"] = _preview(document["page_content"])
                    hit.update(_fields(document.get("metadata"), ("_file_name", "h1", "h2", "h3")))
                    hits.append(hit)
            io["output"] = {"total": len(documents), "hits": hits}
        return io
    elif observation_type == "tool":
        details = _json_value(attributes.get("langfuse.observation.metadata.mcp_debug"))
        if isinstance(details, dict):
            return details
        tool_run = _json_value(raw_input)
        if attributes.get("langfuse.observation.level") == "ERROR" and isinstance(tool_run, dict):
            tool_call_id = _json_value(attributes.get("langfuse.observation.metadata.tool_call_id"))
            return {
                "input": {
                    "tool_call_id": _preview(tool_call_id, 128) if isinstance(tool_call_id, str) else None,
                    "arguments_before_execution": _arguments(tool_run),
                },
                "output": {"outcome": "execution_error"},
            }
    return {}
