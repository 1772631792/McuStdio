# AI 接入（本机 HTTP + MCP）

V2.5.6 起，Mcu Studio 可以开启一个仅监听 `127.0.0.1` 的控制接口，其他 AI（Claude Desktop、Cursor、Codex、脚本、curl）可以直接读取变量、写值、控制采样、导出 CSV、烧录、复位、清空历史甚至关闭程序。

## 开启方式

1. 启动 Mcu Studio，在登录/配置页勾选 **“开启 AI 接入（本机 HTTP + MCP，自动选端口）”**（每套配置档独立保存，下次自动恢复）。
2. 点击“连接并进入工作站”。窗口创建后自动启动桥接服务。
3. 服务端口规则：
   - 默认 `127.0.0.1:8765`；
   - 8765 被占用时依次尝试 8766–8784，仍失败则由系统分配空闲端口；
   - 实际端口、访问令牌、PID、版本写入发现文件 `%TEMP%\mcu_studio_bridge.json`。
4. 退出/返回配置/关闭窗口时自动停止服务并删除发现文件。

发现文件示例：

```json
{
  "url": "http://127.0.0.1:8765",
  "port": 8765,
  "token": "3f2a...",
  "pid": 12345,
  "version": "2.5.6",
  "protocol": 1,
  "discovery_file": "C:\\Users\\..\\AppData\\Local\\Temp\\mcu_studio_bridge.json",
  "client": "python tools/mcu_agent.py <command>",
  "mcp": "python tools/mcp_mcu_studio.py"
}
```

## 权限与安全

- 勾选后 **AI 拥有与本软件完全相同的权限**（无操作限制）：读写变量、读写内存、启动/停止采样、切换频率、连接/断开后端、烧录、复位、清空历史、导出、关闭程序。
- 只绑定回环地址 `127.0.0.1`，外部网络不可达。
- 所有请求必须携带 `X-MCU-Token`（或 `Authorization: Bearer`、`?token=`），令牌来自发现文件；缺少或错误返回 HTTP 401。
- 可以在不同配置档分别控制是否开启；未勾选时零监听、零开销。
- 发现文件按进程写入，进程退出时清理；若旧文件残留，客户端会得到连接失败提示。

## HTTP API

响应格式统一：

```json
{"ok": true, "data": { ... }}
{"ok": false, "error": "..."}
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/doc` | 返回本接口的机器可读说明（端点清单） |
| GET | `/status` | 版本、后端模式、连接/采样状态、采样率、CH1–3 变量、最新值 |
| GET | `/variables` | 监视列表：名称、类型、地址、调试窗口、绑定通道 |
| GET | `/values?names=a,b` | 每个变量最新值与最后采样时间；省略 names 返回全部 |
| GET | `/samples?names=a,b&since_ms=&until_ms=` | 时间戳对齐的多列采样表（内存 + SQLite 历史） |
| POST | `/watch` | `{name}` 或 `{names:[...], tab?}`：把 ELF 变量加入监视窗口 |
| POST | `/channel/bind` | `{name, channel: 1..3}`：绑定到 CH1–CH3（无地址或未在监视列表会报错） |
| POST | `/channel/unbind` | `{name, channel?}`：从指定或全部通道移除 |
| POST | `/write` | `{name, value}` 走类型感知写队列；或 `{address, value, size?, type?}` 直接写内存 |
| POST | `/memory/read` | `{address, size}` 返回字节与十六进制 |
| POST | `/memory/write` | `{address, data}`，data 为十六进制字符串或字节数组 |
| POST | `/sampling/start` | 启动/恢复采样 |
| POST | `/sampling/stop` | 停止采样 |
| POST | `/sampling/rate` | `{hz}`，1–8000 |
| POST | `/session/connect` | 连接/重连调试后端（后台线程） |
| POST | `/session/disconnect` | 断开后端并释放探针 |
| POST | `/flash` | `{elf_path?}`：按当前后端烧录（内部预检查文件/JLink/OpenOCD 配置） |
| POST | `/reset` | 复位运行并重连后端 |
| POST | `/export/csv` | `{all?, names?, path?}`：生成 `time_ms` + 每变量一列的 CSV |
| POST | `/history/clear` | 删除当前配置档的波形/采样历史并 VACUUM 压缩数据库 |
| POST | `/app/close` | 关闭程序（先返回响应，再退出） |

示例：

```bash
TOKEN=$(python -c "import json,tempfile,os;print(json.load(open(os.path.join(tempfile.gettempdir(),'mcu_studio_bridge.json')))['token'])")

curl -H "X-MCU-Token: $TOKEN" "http://127.0.0.1:8765/status"
curl -H "X-MCU-Token: $TOKEN" "http://127.0.0.1:8765/values?names=g_cnt_val"
curl -X POST -H "X-MCU-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"g_cnt_val","value":1.25}' "http://127.0.0.1:8765/write"
curl -X POST -H "X-MCU-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"all":true,"path":"D:/data/run.csv"}' "http://127.0.0.1:8765/export/csv"
```

## 命令行客户端

```powershell
python tools/mcu_agent.py status
python tools/mcu_agent.py variables
python tools/mcu_agent.py values --names g_cnt_val,g_cnt
python tools/mcu_agent.py samples --names g_cnt_val --since-ms 1000
python tools/mcu_agent.py watch g_cnt_val --tab 0
python tools/mcu_agent.py bind g_cnt_val 1
python tools/mcu_agent.py write g_cnt_val 1.25
python tools/mcu_agent.py write-address 0x20000000 1234 --size 4 --type int
python tools/mcu_agent.py memory-read 0x20000000 16
python tools/mcu_agent.py rate 1000
python tools/mcu_agent.py sampling-start
python tools/mcu_agent.py flash D:/app/build/firmware.elf
python tools/mcu_agent.py reset
python tools/mcu_agent.py export-csv --all --path D:/data/run.csv
python tools/mcu_agent.py clear-history
python tools/mcu_agent.py close
python tools/mcu_agent.py request POST /reset {}
```

可用环境变量 `MCU_BRIDGE_DISCOVERY` 指向非默认发现文件。

## MCP 服务器

`tools/mcp_mcu_studio.py` 是一个零依赖的 stdio MCP 服务器，转发到本机 HTTP 桥接服务。
在 MCP 客户端（如 Claude Desktop）中配置：

```json
{
  "mcpServers": {
    "mcu-studio": {
      "command": "python",
      "args": ["D:/path/to/McuStdio/tools/mcp_mcu_studio.py"]
    }
  }
}
```

支持的工具（20 个）：
`mcu_status`、`mcu_list_variables`、`mcu_read_values`、`mcu_read_samples`、`mcu_write_variable`、`mcu_write_memory`、`mcu_read_memory`、`mcu_add_watch`、`mcu_bind_channel`、`mcu_unbind_channel`、`mcu_start_sampling`、`mcu_stop_sampling`、`mcu_set_sample_rate`、`mcu_connect`、`mcu_disconnect`、`mcu_flash`、`mcu_reset`、`mcu_export_csv`、`mcu_clear_history`、`mcu_close_app`。

MCP 客户端每次工具调用时都会重新读取发现文件，因此程序重启、端口变化后无需重启 MCP 进程。

## 实现说明（供维护者/AI 阅读）

- 新模块 `mcu_studio/ai_bridge.py`：`AiBridge` 在 GUI 线程创建，监听的每个请求都通过 `_Dispatcher` 的 queued 信号切回 GUI 线程执行，复用现有窗口方法与线程模型（不直接跨线程操作 Qt 对象或数据库）。
- 窗口入口：`ui_parts/window/lifecycle.py` 的 `start_ai_bridge()/stop_ai_bridge()`；配置键 `ai_bridge_enabled` 存在既有 `config_cache` 表（按配置档保存）。
- 关闭路径（`_force_close_from_titlebar` 与优雅关闭）都会先调用 `stop_ai_bridge()`，停止服务并清理发现文件。
- 数据与数据库：不新增表、不改列，“清空历史”只删除 `sample_history` 中当前配置档的行并 `VACUUM`；V2.5.5 及更早保存的 `live_watch_history.db` 可直接打开使用。
- 超时：普通操作 10 秒，读采样/导出/清空历史 30 秒；请求在 GUI 线程排队，界面阻塞时返回超时错误。
- 不支持：流式推送（SSE/WebSocket）；需要持续数据时轮询 `/values` 或 `/samples`。
