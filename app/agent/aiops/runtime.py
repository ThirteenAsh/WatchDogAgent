"""SQLite-backed tool execution records for one AIOps diagnosis."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import aiosqlite
import httpx
from langchain_mcp_adapters.interceptors import MCPToolCallRequest, MCPToolCallResult
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED, CallToolResult, TextContent

from app.core.trace_details import mcp_payload, mcp_result_outcome
from app.core.tracing import record_mcp_result

_METRIC_TOOLS = {"query_cpu_metrics", "query_memory_metrics"}
_READ_TOOLS = {
    "monitor": _METRIC_TOOLS,
    "cls": {
        "get_region_code_by_name",
        "get_topic_info_by_name",
        "list_services",
        "search_topic_by_service_name",
        "search_log",
    },
}
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


class DiagnosisRuntime:
    def __init__(self, db: aiosqlite.Connection, run_id: str, started_at: datetime):
        self.db = db
        self.run_id = run_id
        self.started_at = started_at
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    @property
    def time_reference(self) -> str:
        timestamp = int(self.started_at.timestamp() * 1000)
        return f"本次诊断时间基准：{self.started_at.isoformat()}，毫秒时间戳：{timestamp}。相对查询时间以此为基准。"

    def _normalize_args(self, request: MCPToolCallRequest) -> dict:
        args = dict(request.args)
        if request.server_name == "monitor" and request.name in _METRIC_TOOLS:
            for key, fallback in (
                ("start_time", self.started_at - timedelta(hours=1)),
                ("end_time", self.started_at),
            ):
                value = args.get(key)
                parsed = datetime.strptime(value.strip(), _TIME_FORMAT) if value else fallback
                args[key] = parsed.strftime(_TIME_FORMAT)
            if args["start_time"] > args["end_time"]:
                raise ValueError("start_time 必须早于或等于 end_time")
            args.setdefault("interval", "1m")
        if request.server_name == "cls":
            if request.name == "search_log":
                args.setdefault("limit", 100)
            elif request.name in {"get_topic_info_by_name", "search_topic_by_service_name"}:
                args.setdefault("region_code", None)
        return args

    async def call(
        self,
        request: MCPToolCallRequest,
        handler: Callable[[MCPToolCallRequest], Awaitable[MCPToolCallResult]],
    ) -> MCPToolCallResult:
        if request.name not in _READ_TOOLS.get(request.server_name, ()):
            return await handler(request)

        try:
            request = request.override(args=self._normalize_args(request))
            arguments = json.dumps(
                request.args, sort_keys=True, ensure_ascii=False, allow_nan=False
            )
        except (TypeError, ValueError, AttributeError) as error:
            key = (request.server_name, request.name, "{}")
            return await self._failure(request, key, "tool_error", 0, error)

        key = (request.server_name, request.name, arguments)
        async with self._locks.setdefault(key, asyncio.Lock()):
            async with self.db.execute(
                """SELECT outcome, result FROM aiops_tool_calls
                   WHERE run_id = ? AND server = ? AND tool = ? AND arguments = ?
                     AND result IS NOT NULL ORDER BY id DESC LIMIT 1""",
                (self.run_id, *key),
            ) as cursor:
                saved = await cursor.fetchone()

            if saved is not None:
                outcome, payload = saved
                result = CallToolResult.model_validate_json(payload)
                await self._record(key, outcome, 0, reused=True)
                await record_mcp_result(request, result, attempts=0, outcome=outcome, reused=True)
                return result

            for attempt in range(1, 4):
                try:
                    result = await handler(request)
                    break
                except Exception as error:
                    retryable = _retryable(error)
                    if not retryable or attempt == 3:
                        outcome = "transport_error" if retryable else "tool_error"
                        return await self._failure(request, key, outcome, attempt, error)
                    await asyncio.sleep(2 ** (attempt - 1))

            outcome = mcp_result_outcome(result)
            if (
                outcome == "tool_error"
                and isinstance(result, CallToolResult)
                and not result.isError
            ):
                result = result.model_copy(update={"isError": True})
                if not result.content:
                    payload = mcp_payload(result)
                    detail = payload.get("error") if isinstance(payload, dict) else None
                    result.content = [
                        TextContent(type="text", text=str(detail or "MCP 工具返回业务错误"))
                    ]

            saved_result = (
                result.model_dump_json(by_alias=True)
                if isinstance(result, CallToolResult) and outcome in {"success", "no_results"}
                else None
            )
            await self._record(key, outcome, attempt, result=saved_result)
            await record_mcp_result(request, result, attempts=attempt, outcome=outcome)
            return result

    async def _failure(self, request, key, outcome, attempts, error) -> CallToolResult:
        await self._record(key, outcome, attempts)
        await record_mcp_result(request, attempts=attempts, error=error, outcome=outcome)
        return CallToolResult(
            isError=True,
            content=[TextContent(type="text", text=f"{request.name} 调用失败：{error}")],
        )

    async def _record(self, key, outcome, attempts, *, reused=False, result=None) -> None:
        # The connection uses autocommit. A saved result survives a crash before the graph checkpoint.
        await self.db.execute(
            """INSERT INTO aiops_tool_calls
               (run_id, server, tool, arguments, outcome, attempts, reused, result)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (self.run_id, *key, outcome, attempts, reused, result),
        )


def _retryable(error: BaseException) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return bool(error.exceptions) and all(_retryable(item) for item in error.exceptions)
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in {408, 429} or 500 <= status < 600
    if isinstance(error, McpError):
        return error.error.code in {408, -32001, CONNECTION_CLOSED}
    return isinstance(error, (TimeoutError, ConnectionError, httpx.TransportError))
