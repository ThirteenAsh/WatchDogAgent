# MCP Servers

为 AIOps 智能诊断提供日志查询和监控数据工具。

## 📚 服务列表

### CLS Server (`cls_server.py`)
**日志查询服务** - 端口 8003

**核心工具：**
- `get_current_timestamp` - 获取当前时间戳
- `get_region_code_by_name` - 把地区名称解析为地区代码
- `list_services()` - 枚举 CLS 主题目录中有记录的标准服务名
- `get_topic_info_by_name` - 查询日志主题
- `search_topic_by_service_name` - 按服务名查找日志主题及其 ID
- `search_log` - 日志搜索

### Monitor Server (`monitor_server.py`)
**监控数据服务** - 端口 8004

**核心工具：**
- `query_cpu_metrics` - CPU 使用率查询
- `query_memory_metrics` - 内存使用查询

## 🚀 快速开始

### 安装依赖
```bash
pip install fastmcp
```

### 启动服务

**方式一：使用 Makefile（推荐）**
```bash
make mcp-start   # 启动所有 MCP 服务
make mcp-stop    # 停止所有 MCP 服务
make mcp-status  # 查看服务状态
```

**方式二：手动启动**
```bash
python mcp_servers/cls_server.py
python mcp_servers/monitor_server.py
```

## 💡 使用示例

### AIOps 诊断场景

1. 全量排查时调用 `list_services()`，逐个查询返回的 `services`。已知服务名时可直接使用。
2. 用 `query_cpu_metrics` 和 `query_memory_metrics` 查询目标服务的指标。
3. 用 `search_topic_by_service_name` 查询目标服务的日志主题，取返回的 `topic_id`，再调用 `search_log`。主题列表为空时记录日志缺口，指标仍可按服务名查询。

内置演示目录的 `list_services()` 返回 `{"services": ["api-gateway-service", "data-sync-service"], "total": 2}`。清单范围是 CLS 主题目录中登记的服务。演示日志只为 `topic-001` 提供样例。

### 工具参数示例

**查询 CPU 指标：**
```python
query_cpu_metrics(
    service_name="data-sync-service",
    start_time="2024-02-14 02:00:00",
    interval="1m"
)
```

**按服务查找日志主题**

```python
search_topic_by_service_name(
    service_name="data-sync-service",
    fuzzy=False
)
```

**查询日志**

以下为 `search_log` 的 JSON 入参示例，假设主题查询返回了 `topic-001`。实际调用应使用当次返回的 ID，并先算好起止时间的整数毫秒值。指标工具的起止时间用 `YYYY-MM-DD HH:MM:SS` 格式。

```json
{
    "topic_id": "topic-001",
    "start_time": 1708010545000,
    "end_time": 1708012345000,
    "limit": 100
}
```

## 🔧 高级配置

### 接入真实 API

当前返回模拟数据。接入真实 API 步骤：

**腾讯云 CLS：**
```bash
# 安装 SDK
pip install tencentcloud-sdk-python

# 配置环境变量
export TENCENTCLOUD_SECRET_ID="your-id"
export TENCENTCLOUD_SECRET_KEY="your-key"

# 在 cls_server.py 中集成
from tencentcloud.cls.v20201016 import cls_client
```

**其他监控系统：**
- Prometheus
- Grafana
- 云监控（腾讯云/阿里云/AWS）
- 自建监控平台

### 自定义 Mock 数据

修改各 Server 文件中的数据生成逻辑，模拟实际场景。

## 📚 参考资料

- [FastMCP 文档](https://github.com/jlowin/fastmcp)
- [MCP 协议](https://modelcontextprotocol.io/)
- [LangGraph 文档](https://langchain-ai.github.io/langgraph/)
- [主项目 README](../README.md)

---

**注意**: 当前版本返回模拟数据，生产环境需配置真实 API。
