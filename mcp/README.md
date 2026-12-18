# McuStdio MCP / Agent 接入代码

本目录集中放置所有与 AI 客户端接入相关的代码（纯 Python 标准库，无第三方依赖）：

| 文件 | 说明 |
| --- | --- |
| `server.py` | 零依赖 stdio MCP 服务器（JSON-RPC 逐行协议），转发到本机 HTTP 桥接服务 |
| `tools.py` | 20 个 MCP 工具的单一真源：名称、描述、schema、注解、HTTP 路由与参数转换 |
| `bridge_client.py` | 实例注册表/旧版发现文件定位、PID 存活过滤与失效条目清理、多实例选择、可中断的环回 HTTP 调用（取消时关闭连接）、带进度的原子写入 |
| `configs.py` | 常见 MCP 客户端配置生成、合并、移除、预览校验与 `initialize + tools/list` 连通性检测 |
| `cli.py` | 命令行客户端（桥接 API 调用、`instances`、`config` 管理等；`samples` 支持 `--limit`，`export-csv` 支持 `--since-ms/--until-ms`） |
| `__main__.py` | 支持 `python -m mcp` |
| `tests/test_mcp.py` | 协议、工具、配置合并/移除、发现、握手、并发忙/取消测试 |
| `tests/test_bridge_stability.py` | 长时间/高压稳定性测试：队列取消、采样行数上限、后台导出、后台清空历史 |

## 快速接入

1. 启动 MCU Studio，在登录页勾选“开启 AI 接入”并进入工作站（也可以先在登录页配置客户端）。
2. 点击登录页或工作站顶部的 **“AI 接入” / “MCP 客户端配置…”**：
   - 一键 **写入/更新** 常见客户端（CodeBuddy、Cursor、Claude Desktop、Claude Code、VS Code、Codex、WorkBuddy），只合并 `mcu-studio` 条目；
   - **复制配置**（或复制通用 JSON），可粘贴到任意 MCP 客户端；
   - **检测 MCP 连通性** 完成一次真实的 stdio 握手。
3. 也可以使用命令行管理配置：

```powershell
python mcp/cli.py config list
python mcp/cli.py config install codebuddy
python mcp/cli.py config remove codebuddy
python mcp/cli.py config copy
python mcp/cli.py config check
```

## 启动命令

- **打包版**：`Mcu_Studio.exe --mcp`（`main.py` 处理 `--mcp`，使用打包在内的 Python 运行时，不依赖系统 Python）。
- **源码运行**：`python <仓库路径>/mcp/server.py`，或 `python -m mcp`。
- 客户端配置里只保存启动命令，不保存端口和令牌；每次调用都会重新读取注册表/发现文件。

手动配置示例：

```json
{
  "mcpServers": {
    "mcu-studio": {
      "command": "D:\\path\\to\\Mcu_Studio.exe",
      "args": ["--mcp"]
    }
  }
}
```

## 权限

登录页的“开启 AI 接入”是唯一开关；开启后 AI 拥有与界面相同的权限。工具注解仅作提示：
读取类工具带 `readOnlyHint: true`，写值/写内存/烧录/复位/清空历史/关闭程序带 `destructiveHint: true`，全部工具 `openWorldHint: false`。

## 多实例

- 运行窗口在 `%LOCALAPPDATA%\McuStudio\agent-bridges\<pid>.json` 登记（可用 `MCU_BRIDGE_REGISTRY` 覆盖），同时兼容旧版 `%TEMP%\mcu_studio_bridge.json`。
- 同时运行多个窗口时设置 `MCU_BRIDGE_INSTANCE=<pid 或配置档 ID>` 指定实例；否则返回 `BRIDGE_AMBIGUOUS` 并列出候选。
- `MCU_BRIDGE_DISCOVERY` 可强制读取单个自定义实例文件。

## 稳定性与背压（长时间运行）

- 桥接端 `/samples`、`/export/csv`、`/history/clear` 的查询、合并、CSV 写入和 `DELETE + VACUUM` 在 HTTP 工作线程执行，不占 GUI 线程；GUI 只做有上限的内存切片复制、停止/恢复历史写入。
- 上限：`/samples` 默认 20000 行、`limit` 最大 100000、最多 32 个变量；`/export/csv` 最多 100000 行 / 32 个变量；请求体 1 MiB；HTTP 并发 32（超出 503）；后台重任务并发 4；待处理 GUI 请求 32（超出立即提示积压/繁忙）。
- MCP 服务器并发工具调用默认 8，可用 `MCU_MCP_MAX_CONCURRENCY` 调整（1–64），超限立即返回 `SERVER_BUSY`；取消工具调用会关闭对应 HTTP 连接并释放线程。
- 超时后尚未在 GUI 线程开始的请求会被标记取消并跳过，不会延迟执行；桥接停止时取消所有未开始任务。
- 读取注册表时会清理已退出进程的 `*.json` 残留条目。
- 提示：长时间连续采集建议用 `/sampling/*` 控制并用 `since_ms`/`until_ms`/`limit` 分批读取，或清空历史后继续。

## 测试

```powershell
python -m unittest discover -s mcp/tests -v
```
