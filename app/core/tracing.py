"""Langfuse tracing for the RAG and AIOps runs."""

import json
import os
from random import random
from typing import Literal
from urllib.parse import urlsplit

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import ensure_config, get_async_callback_manager_for_config
from langchain_mcp_adapters.interceptors import MCPToolCallRequest, MCPToolCallResult
from langfuse import Langfuse
from langfuse.langchain import CallbackHandler
from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult, OtelSpanPatch
from loguru import logger
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from app.config import config
from app.core.trace_details import debug_span_io, mcp_details

_MCP_EVENT = "watchdog.mcp_result"
_EXPORTED_ATTRIBUTES = frozenset({
    "langfuse.environment",
    "langfuse.observation.completion_start_time",
    "langfuse.observation.level",
    "langfuse.observation.metadata.outcome",
    "langfuse.observation.metadata.run_id",
    "langfuse.observation.metadata.resumed",
    "langfuse.observation.metadata.mcp_attempts",
    "langfuse.observation.metadata.mcp_outcome",
    "langfuse.observation.metadata.mcp_reused",
    "langfuse.observation.model.name",
    "langfuse.observation.type",
    "langfuse.observation.usage_details",
    "langfuse.trace.name",
})
_client: Langfuse | None = None
_debug_details_enabled = False


def _mask_trace_attributes(*, params: MaskOtelSpansParams) -> MaskOtelSpansResult:
    patches = {}
    for identifier, span in params.spans.items():
        detail_attributes = {}
        if _debug_details_enabled:
            # Fall back to the metadata allowlist when an SDK payload has an unexpected shape.
            try:
                detail_attributes = {
                    f"langfuse.observation.{key}": json.dumps(value, ensure_ascii=False, allow_nan=False)
                    for key, value in debug_span_io(span.name, span.attributes).items()
                }
            except (TypeError, ValueError, RecursionError):
                pass
        patches[identifier] = OtelSpanPatch(
            delete_attributes=tuple(span.attributes.keys() - _EXPORTED_ATTRIBUTES),
            set_attributes=detail_attributes,
        )
    return MaskOtelSpansResult(span_patches=patches)


class _ToolStatusCallback(CallbackHandler):
    def on_custom_event(self, name, data, *, run_id, **kwargs):
        if name != _MCP_EVENT:
            return
        observation = self._get_parent_observation(run_id)
        if not isinstance(observation, Langfuse):
            output = data["output"]
            outcome = output["outcome"]
            metadata = {
                "mcp_attempts": output["attempts"],
                "mcp_outcome": outcome,
                "mcp_reused": output["reused"],
            }
            if _debug_details_enabled:
                metadata["mcp_debug"] = data
            observation.update(
                metadata=metadata,
                level="ERROR" if outcome in {"tool_error", "transport_error"} else None,
            )

    def on_tool_end(self, output, **kwargs):
        if isinstance(output, ToolMessage) and output.status == "error":
            return self.on_tool_error(RuntimeError("Tool returned an error result"), **kwargs)
        return super().on_tool_end(output, **kwargs)


async def record_mcp_result(
    request: MCPToolCallRequest,
    result: MCPToolCallResult | None = None,
    *,
    attempts: int,
    error: Exception | None = None,
    outcome: str | None = None,
    reused: bool = False,
) -> None:
    if _debug_details_enabled or outcome is not None:
        try:
            runnable_config = ensure_config()
            callbacks = get_async_callback_manager_for_config(runnable_config)
            if callbacks.parent_run_id and any(isinstance(cb, _ToolStatusCallback) for cb in callbacks.handlers):
                if _debug_details_enabled:
                    data = mcp_details(request, result, attempts=attempts, error=error)
                else:
                    data = {"output": {"attempts": attempts}}
                if outcome is not None:
                    data["output"]["outcome"] = outcome
                data["output"]["reused"] = reused
                await adispatch_custom_event(
                    _MCP_EVENT,
                    data,
                    config=runnable_config,
                )
        except Exception as exc:
            logger.debug("Langfuse MCP 调试详情记录失败 ({})", type(exc).__name__)


def start_tracing() -> None:
    global _client, _debug_details_enabled
    if not config.langfuse_tracing_enabled or config.langfuse_sample_rate == 0:
        return
    secret_key = config.langfuse_secret_key.get_secret_value()
    if not (config.langfuse_public_key and secret_key and config.langfuse_base_url):
        logger.warning("Langfuse 配置缺少地址或密钥，已跳过追踪")
        return

    try:
        # Media is handled before the export mask, so disable media uploads separately.
        os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = "false"
        endpoint = urlsplit(config.langfuse_base_url)
        _debug_details_enabled = (
            config.langfuse_debug_details
            and endpoint.scheme in {"http", "https"}
            and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        _client = Langfuse(
            public_key=config.langfuse_public_key,
            secret_key=secret_key,
            base_url=config.langfuse_base_url,
            sample_rate=1.0,
            timeout=2,
            tracing_enabled=True,
            tracer_provider=TracerProvider(resource=Resource({"service.name": "watch-dog-ops-agent"})),
            mask_otel_spans=_mask_trace_attributes,
        )
        logger.info("Langfuse 请求追踪已启用，节点调试详情 {}", "开启" if _debug_details_enabled else "关闭")
    except Exception as exc:
        _debug_details_enabled = False
        logger.warning("Langfuse 初始化失败，已跳过追踪 ({})", type(exc).__name__)


def stop_tracing() -> None:
    global _client, _debug_details_enabled
    client, _client = _client, None
    if client is not None:
        try:
            client.shutdown()
        except Exception as exc:
            logger.warning("Langfuse 关闭失败 ({})", type(exc).__name__)
    _debug_details_enabled = False


class TracedRun:
    def __init__(
        self, name: str, session_id: str, *, run_id: str | None = None, resumed: bool = False,
    ) -> None:
        self.config: RunnableConfig = {"configurable": {"thread_id": run_id or session_id}}
        self._span = None
        if _client is not None and random() < config.langfuse_sample_rate:
            try:
                # An explicit parent works across SSE yields and cancellation without a contextvar.
                metadata = {"run_id": run_id, "resumed": resumed} if run_id else None
                self._span = _client.start_observation(name=name, as_type="span", metadata=metadata)
                self.config["callbacks"] = [_ToolStatusCallback(
                    public_key=config.langfuse_public_key,
                    trace_context={"trace_id": self._span.trace_id, "parent_span_id": self._span.id},
                )]
            except Exception as exc:
                logger.warning("Langfuse 无法创建追踪 ({})", type(exc).__name__)
                self.finish("error")

    def finish(self, outcome: Literal["completed", "error", "cancelled"]) -> None:
        span, self._span = self._span, None
        if span is not None:
            try:
                level = {"completed": "DEFAULT", "error": "ERROR", "cancelled": "WARNING"}[outcome]
                span.update(level=level, metadata={"outcome": outcome}).end()
            except Exception as exc:
                logger.warning("Langfuse 无法结束追踪 ({})", type(exc).__name__)
