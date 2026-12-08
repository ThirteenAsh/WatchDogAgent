# Watch Dog Ops Agent

支持文档索引和知识库问答，结合日志、监控指标与历史工单排查告警，生成诊断报告。

FastAPI、LangChain、LangGraph、Multi-Agent、Milvus、FastMCP

## 功能

- **知识库问答**。上传 Markdown 或 TXT 文件后，应用对文档分块、生成向量并写入 Milvus，问答时检索相关内容。Web 界面支持流式回答。
- **AIOps 告警诊断**。LangGraph 编排诊断计划、工具调用和重新规划，通过 MCP 查询日志、监控指标和历史工单。
- **其余功能正在积极开发**，，当前已完成agent骨架
