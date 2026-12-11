"""
通用 Plan-Execute-Replan 服务
基于 LangGraph 官方教程实现
"""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import aiosqlite
from anyio import CancelScope
from filelock import FileLock, Timeout
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, StateGraph
from loguru import logger

from app.agent.aiops import PlanExecuteState, executor, planner, replanner
from app.agent.aiops.runtime import DiagnosisRuntime
from app.config import config
from app.core.tracing import TracedRun

# 节点名称常量
NODE_PLANNER = "planner"
NODE_EXECUTOR = "executor"
NODE_REPLANNER = "replanner"


class AIOpsService:
    """通用 Plan-Execute-Replan 服务"""

    def __init__(self, db_path: str | Path | None = None):
        """初始化服务"""
        self.db_path = Path(db_path or config.aiops_db_path).resolve()
        self.workflow = self._build_graph()
        logger.info("Plan-Execute-Replan Service 初始化完成")

    def _build_graph(self):
        """构建 Plan-Execute-Replan 工作流"""
        logger.info("构建工作流图...")

        # 创建状态图
        workflow = StateGraph(PlanExecuteState, context_schema=DiagnosisRuntime)

        # 添加节点
        workflow.add_node(NODE_PLANNER, planner)      # 制定计划
        workflow.add_node(NODE_EXECUTOR, executor)  # 执行步骤
        workflow.add_node(NODE_REPLANNER, replanner)  # 重新规划

        # 设置入口点
        workflow.set_entry_point(NODE_PLANNER)

        # 定义边
        workflow.add_edge(NODE_PLANNER, NODE_EXECUTOR)     # planner -> executor
        workflow.add_edge(NODE_EXECUTOR, NODE_REPLANNER)   # executor -> replanner

        # replanner 的条件边
        def should_continue(state: PlanExecuteState) -> str:
            """判断是否继续执行"""
            # 如果已经生成了最终响应，结束
            if state.get("response"):
                logger.info("已生成最终响应，结束流程")
                return END

            # 如果还有计划步骤，继续执行
            plan = state.get("plan", [])
            if plan:
                logger.info(f"继续执行，剩余 {len(plan)} 个步骤")
                return NODE_EXECUTOR

            # 计划为空但没有响应，返回 replanner 生成响应
            logger.info("计划执行完毕，生成最终响应")
            return END

        workflow.add_conditional_edges(
            NODE_REPLANNER,
            should_continue,
            {
                NODE_EXECUTOR: NODE_EXECUTOR,
                END: END
            }
        )

        return workflow

    async def execute(
        self,
        user_input: str,
        session_id: str = "default"
    ) -> AsyncGenerator[dict[str, Any]]:
        """
        执行 Plan-Execute-Replan 流程

        Args:
            user_input: 用户的任务描述
            session_id: 会话ID

        Yields:
            Dict[str, Any]: 流式事件
        """
        run = self._run(str(uuid4()), user_input=user_input, session_id=session_id)
        async with aclosing(run):
            async for event in run:
                yield event

    async def resume(self, run_id: UUID) -> AsyncGenerator[dict[str, Any]]:
        async with aclosing(self._run(str(run_id))) as events:
            async for event in events:
                yield self._diagnosis_event(event)

    async def get_completed_diagnosis(self, session_id: str) -> dict[str, Any] | None:
        """Read the report and executed steps for an existing diagnosis session."""
        if not self.db_path.is_file():
            return None

        async with aiosqlite.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True) as db:
            async with db.execute(
                "SELECT run_id FROM aiops_runs WHERE session_id = ? ORDER BY rowid DESC LIMIT 1",
                (session_id,),
            ) as cursor:
                run = await cursor.fetchone()
            if run is None:
                return None

            graph = self.workflow.compile(checkpointer=AsyncSqliteSaver(db))
            snapshot = await graph.aget_state({"configurable": {"thread_id": run[0]}})
            report = snapshot.values.get("response")
            if snapshot.next or not report:
                return None

            steps = [step for step, _ in snapshot.values.get("past_steps", [])]
            return {"report": report, "steps": steps}

    async def _run(
        self, run_id: str, *, user_input: str | None = None, session_id: str = "default",
    ) -> AsyncGenerator[dict[str, Any]]:
        resumed = user_input is None
        trace = TracedRun("aiops.diagnose", session_id, run_id=run_id, resumed=resumed)
        resources = AsyncExitStack()
        lock = None
        try:
            try:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                db = await resources.enter_async_context(
                    aiosqlite.connect(self.db_path, isolation_level=None),
                )
                await self._initialize_db(db)
                if resumed:
                    async with db.execute(
                        "SELECT input, started_at FROM aiops_runs WHERE run_id = ?", (run_id,),
                    ) as cursor:
                        saved = await cursor.fetchone()
                    if saved is None:
                        trace.finish("error")
                        yield self._error_event(run_id, "run_not_found", "未找到该诊断运行")
                        return
                    user_input, started_at = saved
                else:
                    started_at = datetime.now().astimezone().isoformat(timespec="seconds")

                lock = FileLock(f"{self.db_path}.{run_id}.lock")
                try:
                    lock.acquire(timeout=0)
                except Timeout:
                    trace.finish("error")
                    yield self._error_event(run_id, "run_in_progress", "该诊断正在执行")
                    return
                if not resumed:
                    await db.execute(
                        "INSERT INTO aiops_runs (run_id, session_id, input, started_at) VALUES (?, ?, ?, ?)",
                        (run_id, session_id, user_input, started_at),
                    )
                runtime = DiagnosisRuntime(db, run_id, datetime.fromisoformat(started_at))
                saver = await resources.enter_async_context(
                    AsyncSqliteSaver.from_conn_string(str(self.db_path)),
                )
                graph = self.workflow.compile(checkpointer=saver)
                snapshot = await graph.aget_state(trace.config) if resumed else None
                yield {
                    "type": "status", "stage": "run_resumed" if resumed else "run_started",
                    "message": "恢复诊断" if resumed else "开始诊断", "run_id": run_id,
                }
                if snapshot is None or snapshot.created_at is None:
                    initial_state: PlanExecuteState | None = {
                        "input": user_input,
                        "plan": [],
                        "past_steps": [],
                        "available_services": None,
                        "response": "",
                    }
                else:
                    initial_state = None

                if initial_state is not None or snapshot.next:
                    completed_steps = len(snapshot.values.get("past_steps", [])) if snapshot else 0
                    events = await resources.enter_async_context(aclosing(graph.astream(
                        initial_state, config=trace.config, context=runtime,
                        stream_mode="updates", durability="sync",
                    )))
                    formatters = {
                        NODE_PLANNER: self._format_planner_event,
                        NODE_REPLANNER: self._format_replanner_event,
                    }
                    async for update in events:
                        if update.get("__metadata__", {}).get("cached"):
                            continue
                        for node, output in update.items():
                            if node == NODE_EXECUTOR:
                                completed_steps += len((output or {}).get("past_steps", []))
                                formatted = self._format_executor_event(output, completed_steps)
                            elif node in formatters:
                                formatted = formatters[node](output)
                            else:
                                continue
                            yield {**formatted, "run_id": run_id}
                    snapshot = await graph.aget_state(trace.config)
                response = snapshot.values.get("response", "")
            finally:
                # SSE disconnects cancel the request scope. Finish closing graph and SQLite
                # before releasing the lock to a concurrent resume request.
                try:
                    with CancelScope(shield=True):
                        await resources.aclose()
                finally:
                    if lock is not None:
                        lock.release()

            trace.finish("completed")
            yield {
                "type": "complete", "stage": "complete", "message": "任务执行完成",
                "response": response, "run_id": run_id,
            }
        except Exception as error:
            trace.finish("error")
            logger.exception("诊断运行 {} 失败", run_id)
            yield self._error_event(run_id, "execution_failed", f"任务执行出错: {error}")
        finally:
            trace.finish("cancelled")

    @staticmethod
    async def _initialize_db(db: aiosqlite.Connection) -> None:
        async with db.executescript("""
            CREATE TABLE IF NOT EXISTS aiops_runs (
                run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, input TEXT NOT NULL,
                started_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS aiops_tool_calls (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, server TEXT NOT NULL,
                tool TEXT NOT NULL, arguments TEXT NOT NULL, outcome TEXT NOT NULL,
                attempts INTEGER NOT NULL, reused INTEGER NOT NULL, result TEXT
            );
            CREATE INDEX IF NOT EXISTS aiops_tool_result_lookup
                ON aiops_tool_calls (run_id, server, tool, arguments) WHERE result IS NOT NULL;
        """):
            pass

    @staticmethod
    def _error_event(run_id: str, code: str, message: str) -> dict:
        return {"type": "error", "stage": "error", "run_id": run_id, "code": code, "message": message}

    @staticmethod
    def _diagnosis_event(event: dict) -> dict:
        if event["type"] != "complete":
            return event
        return {
            "type": "complete", "stage": "diagnosis_complete", "message": "诊断流程完成",
            "run_id": event["run_id"],
            "diagnosis": {"status": "completed", "report": event["response"]},
        }

    async def diagnose(
        self,
        session_id: str = "default"
    ) -> AsyncGenerator[dict[str, Any]]:
        """
        AIOps 诊断接口（兼容旧接口）

        Args:
            session_id: 会话ID

        Yields:
            Dict[str, Any]: 诊断过程的流式事件
        """
        # 使用固定的 AIOps 任务描述
        from textwrap import dedent
        aiops_task = dedent("""诊断当前系统是否存在告警，如果存在告警请详细分析告警原因并生成诊断报告，诊断报告输出格式要求：
                ```
                # 告警分析报告

                ---

                ## 📋 活跃告警清单

                | 告警名称 | 级别 | 目标服务 | 首次触发时间 | 最新触发时间 | 状态 |
                |---------|------|----------|-------------|-------------|------|
                | [告警1名称] | [级别] | [服务名] | [时间] | [时间] | 活跃 |
                | [告警2名称] | [级别] | [服务名] | [时间] | [时间] | 活跃 |

                ---

                ## 🔍 告警根因分析1 - [告警名称]

                ### 告警详情
                - **告警级别**: [级别]
                - **受影响服务**: [服务名]
                - **持续时间**: [X分钟]

                ### 症状描述
                [根据监控指标描述症状]

                ### 日志证据
                [引用查询到的关键日志]

                ### 根因结论
                [基于证据得出的根本原因]

                ---

                ## 🛠️ 处理方案执行1 - [告警名称]

                ### 已执行的排查步骤
                1. [步骤1]
                2. [步骤2]

                ### 处理建议
                [给出具体的处理建议]

                ### 预期效果
                [说明预期的效果]

                ---

                ## 🔍 告警根因分析2 - [告警名称]
                [如果有第2个告警，重复上述格式]

                ---

                ## 📊 结论

                ### 整体评估
                [总结所有告警的整体情况]

                ### 关键发现
                - [发现1]
                - [发现2]

                ### 后续建议
                1. [建议1]
                2. [建议2]

                ### 风险评估
                [评估当前风险等级和影响范围]
                ```

                **重要提醒**：
                - 最终输出必须是纯 Markdown 文本，不要包含 JSON 结构
                - 所有内容必须基于工具查询的真实数据，严禁编造
                - 如果某个步骤失败，在结论中如实说明，不要跳过""")

        events = self.execute(aiops_task, session_id)
        async with aclosing(events):
            async for event in events:
                yield self._diagnosis_event(event)

    def _format_planner_event(self, state: dict | None) -> dict:
        """格式化 Planner 节点事件"""
        if not state:
            return {
                "type": "status",
                "stage": "planner",
                "message": "规划节点执行中"
            }

        plan = state.get("plan", [])

        return {
            "type": "plan",
            "stage": "plan_created",
            "message": f"执行计划已制定，共 {len(plan)} 个步骤",
            "plan": plan
        }

    def _format_executor_event(self, state: dict | None, completed_steps: int) -> dict:
        """格式化 Executor 节点事件"""
        if not state:
            return {
                "type": "status",
                "stage": "executor",
                "message": "执行节点运行中"
            }

        plan = state.get("plan", [])
        past_steps = state.get("past_steps", [])

        if past_steps:
            last_step, _ = past_steps[-1]
            return {
                "type": "step_complete",
                "stage": "step_executed",
                "message": f"步骤执行完成 ({completed_steps}/{completed_steps + len(plan)})",
                "current_step": last_step,
                "remaining_steps": len(plan)
            }
        else:
            return {
                "type": "status",
                "stage": "executor",
                "message": "开始执行步骤"
            }

    def _format_replanner_event(self, state: dict | None) -> dict:
        """格式化 Replanner 节点事件"""
        if not state:
            return {
                "type": "status",
                "stage": "replanner",
                "message": "评估节点运行中"
            }

        response = state.get("response", "")
        plan = state.get("plan", [])

        if response:
            # 已生成最终响应
            return {
                "type": "report",
                "stage": "final_report",
                "message": "最终报告已生成",
                "report": response
            }
        else:
            # 重新规划
            return {
                "type": "status",
                "stage": "replanner",
                "message": f"评估完成，{'继续执行剩余步骤' if plan else '准备生成最终响应'}",
                "remaining_steps": len(plan)
            }


# 全局单例
aiops_service = AIOpsService()
