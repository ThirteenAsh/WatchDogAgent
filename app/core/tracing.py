"""Metadata-only tracing for the RAG and AIOps runs."""

import os
from random import random
from typing import Literal

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langfuse import Langfuse
from langfuse.langchain import CallbackHandler
from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult, OtelSpanPatch
from loguru import logger
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from app.config import config

_EXPORTED_ATTRIBUTES = frozenset({
    "langfuse.environment",
    "langfuse.observation.completion_start_time",
    "langfuse.observation.level",
    "langfuse.observation.metadata.outcome",
    "langfuse.observation.model.name",
    "langfuse.observation.type",
    "langfuse.observation.usage_details",
    "langfuse.trace.name",
})
_client: Langfuse | None = None


def _mask_trace_attributes(*, params: MaskOtelSpansParams) -> MaskOtelSpansResult:
    return MaskOtelSpansResult(span_patches={
        identifier: OtelSpanPatch(delete_attributes=tuple(span.attributes.keys() - _EXPORTED_ATTRIBUTES))
        for identifier, span in params.spans.items()
    })


class _ToolStatusCallback(CallbackHandler):
    def on_tool_end(self, output, **kwargs):
        if isinstance(output, ToolMessage) and output.status == "error":
            return self.on_tool_error(RuntimeError("Tool returned an error result"), **kwargs)
        return super().on_tool_end(output, **kwargs)


def start_tracing() -> None:
    global _client
    if not config.langfuse_tracing_enabled or config.langfuse_sample_rate == 0:
        return
    secret_key = config.langfuse_secret_key.get_secret_value()
    if not (config.langfuse_public_key and secret_key and config.langfuse_base_url):
        logger.warning("Langfuse 配置缺少地址或密钥，已跳过追踪")
        return

    try:
        # Media is handled before the export mask, so disable media uploads separately.
        os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = "false"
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
        logger.info("Langfuse 请求追踪已启用")
    except Exception as exc:
        logger.warning("Langfuse 初始化失败，已跳过追踪 ({})", type(exc).__name__)


def stop_tracing() -> None:
    global _client
    client, _client = _client, None
    if client is not None:
        try:
            client.shutdown()
        except Exception as exc:
            logger.warning("Langfuse 关闭失败 ({})", type(exc).__name__)


class TracedRun:
    def __init__(self, name: str, session_id: str) -> None:
        self.config: RunnableConfig = {"configurable": {"thread_id": session_id}}
        self._span = None
        if _client is not None and random() < config.langfuse_sample_rate:
            try:
                # An explicit parent works across SSE yields and cancellation without a contextvar.
                self._span = _client.start_observation(name=name, as_type="span")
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
