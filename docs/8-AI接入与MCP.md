# AI 接入（本机 HTTP + MCP）

V2.5.6 起，Mcu Studio 可以开启一个仅监听 `127.0.0.1` 的控制接口，其他 AI（Claude Desktop、Cursor、CodeBuddy、Codex、脚本、curl）可以直接读取变量、写值、控制采样、导出 CSV、烧录、复位、清空历史甚至关闭程序。MCP 相关代码统一放在仓库的 [`mcp/`](../mcp/README.md) 目录。

![配置页的 AI 接入开关](../assets/screenshots/v2-ai-bridge-login.png)

*配置页底部的“AI 接入”区域：勾选“开启 AI 接入（本机 HTTP + MCP，自动选端口）”后，进入工作站会自动启动仅监听 `127.0.0.1` 的控制接口。*

## 开启方式

1. 启动 Mcu Studio，在登录/配置页勾选 **“开启 AI 接入（本机 HTTP + MCP，自动选端口）”**（每套配置档独立保存，下次自动恢复）。
2. 点击“连接并进入工作站”。窗口创建后自动启动桥接服务；登录页和进入工作站后的顶部“AI 接入”按钮都可以打开 MCP 客户端配置窗口。
3. 服务端口规则：
   - 默认 `127.0.0.1:8765`；
   - 8765 被占用时依次尝试 8766–8784，仍失败则由系统分配空闲端口；
   - 每个运行窗口把实际端口、访问令牌（token）、PID、版本、配置档写入用户级实例注册表 `%LOCALAPPDATA%\McuStudio\agent-bridges\<PID>.json`，同时继续写旧版发现文件 `%TEMP%\mcu_studio_bridge.json` 以兼容旧脚本。
4. 退出/返回配置/关闭窗口时自动停止服务并删除本进程的注册表文件与发现文件。

### 它是怎么连起来的？

```text
Claude Desktop / Cursor / CodeBuddy / Codex / 脚本 / curl
        │  MCP (stdio)           │ CLI 或 HTTP
        ▼                        ▼
   mcp/server.py            mcp/cli.py
        └───────────┬────────────┘
                    ▼
  读取实例注册表 %LOCALAPPDATA%\McuStudio\agent-bridges\<pid>.json
  （兼容旧版 %TEMP%\mcu_studio_bridge.json；多实例时用 MCU_BRIDGE_INSTANCE 指定）
                    ▼
  http://127.0.0.1:<port>  +  X-MCU-Token
                    ▼
  mcu_studio/ai_bridge.py：经 Qt queued 信号切回 GUI 线程
                    ▼
  MCUStudioWindow 现有方法（读写变量、采样、烧录、导出、关闭）
```

关键点：MCP 客户端配置里只保存启动命令，**不保存端口和 token**；每次工具调用都会重新读取实例注册表/发现文件，所以程序重启、端口变化后不需要重新配置或重启客户端。

实例文件示例：

```json
{
  "url": "http://127.0.0.1:8765",
  "port": 8765,
  "token": "3f2a...",
  "pid": 12345,
  "version": "2.5.6",
  "protocol": 1,
  "profile_id": 1,
  "started_at": 1760000000,
  "discovery_file": "C:\\Users\\..\\AppData\\Local\\Temp\\mcu_studio_bridge.json",
  "registry_file": "C:\\Users\\..\\AppData\\Local\\McuStudio\\agent-bridges\\12345.json",
  "client": "python mcp/cli.py <command>",
  "mcp": "Mcu_Studio.exe --mcp"
}
```

### 多实例选择

- 注册表目录默认 `%LOCALAPPDATA%\McuStudio\agent-bridges\`，可用环境变量 `MCU_BRIDGE_REGISTRY` 覆盖。
- 只运行一个窗口时，MCP/CLI 自动连接它。
- 同时运行多个窗口时，`mcp`/CLI 不会自动挑选，而是返回 `BRIDGE_AMBIGUOUS` 并列出 `instances`（`pid`、`url`、`profile_id`）。设置环境变量 `MCU_BRIDGE_INSTANCE=<pid 或配置档 ID>` 后即可指定实例；已退出进程的残留条目会被自动忽略。
- `MCU_BRIDGE_DISCOVERY` 可指向单个自定义实例文件（测试或受控环境使用），设置后优先于注册表。

## 权限与安全

- **只需登录页一个“开启 AI 接入”开关**，不再要求逐工具授权或额外的客户端权限设置。
- 开启后 **AI 拥有与本软件完全相同的权限**（无操作限制）：读写变量、读写内存、启动/停止采样、切换频率、连接/断开后端、烧录、复位、清空历史、导出、关闭程序。MCP 工具上的 `readOnlyHint` / `destructiveHint` 注解只用于提示客户端区分读取与有副作用的操作，不改变实际能力。
- 只绑定回环地址 `127.0.0.1`，外部网络不可达。
- 所有请求必须携带 `X-MCU-Token`（或 `Authorization: Bearer`、`?token=`），令牌来自实例注册表/发现文件；缺少或错误返回 HTTP 401。
- 可以在不同配置档分别控制是否开启；未勾选时零监听、零开销。
- 实例注册表放在当前用户目录并按进程写入，进程退出时清理；若旧文件残留，客户端会得到 `BRIDGE_UNAVAILABLE` / `BRIDGE_UNREACHABLE` 提示与下一步建议。

## MCP 客户端接入（推荐）

1. 启动 Mcu Studio，登录页勾选“开启 AI 接入”并进入工作站（也可以先在登录页配置客户端，再进入工作站）。
2. 点击登录页的 **“MCP 客户端配置…”** 或工作站顶部的 **“AI 接入”** 按钮（登录页同时提供“复制 MCP 配置”按钮）。
3. 在对话框中选择客户端执行 **写入/更新**、**移除** 或 **复制配置**；支持：
   - **CodeBuddy**：`~/.codebuddy/mcp.json`（`mcpServers`）
   - **Cursor**：`~/.cursor/mcp.json`（`mcpServers`）
   - **Claude Desktop**：`%APPDATA%\Claude\claude_desktop_config.json`（`mcpServers`）
   - **Claude Code**：`~/.claude.json`（`mcpServers`）
   - **VS Code (Copilot)**：`%APPDATA%\Code\User\mcp.json`（`servers`，自动带 `type: "stdio"`）
   - **Codex**：`~/.codex/config.toml` 的 `[mcp_servers.mcu-studio]` 段
   - **WorkBuddy**：`%WORKBUDDY_CONFIG_DIR%`（默认 `~/.workbuddy`）下已有 `.mcp.json` 优先，否则 `mcp.json`（`mcpServers`）
4. 写入规则：只写用户级配置，不写项目文件；预览确认后才写入；合并时保留其他服务器、设置和注释（仅支持纯 JSON，遇到注释/损坏/非 UTF-8 会拒绝自动合并并提示改用“复制配置”）；移除时只删除 `mcu-studio` 条目；写入使用同目录临时文件原子替换；写入前若文件被其他程序修改会中止并提示刷新。
5. 点击 **“检测 MCP 连通性”** 会按当前启动命令启动一次 stdio 服务器并完成 `initialize` + `tools/list` 握手（约 0.3 秒，10 秒超时）。
6. 客户端配置中不保存端口和 token，启动命令也是稳定路径：打包版写入 `Mcu_Studio.exe --mcp`（由应用的 `--mcp` 子命令直接运行打包在内的 stdio 服务器，不依赖系统 Python）；源码运行写入 `python <仓库>/mcp/server.py`。程序重启、端口变化后无需重新配置或重启客户端。
7. 未检测到配置目录的客户端（例如未创建 `.codex` / `.cursor` 目录）仍可复制配置片段手动添加。

手动配置示例（打包版）：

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

源码运行示例：

```json
{
  "mcpServers": {
    "mcu-studio": {
      "command": "python",
      "args": ["D:/path/to/McuStdio/mcp/server.py"]
    }
  }
}
```

命令行配置管理（无需 GUI，供脚本/自动化使用）：

```powershell
python mcp/cli.py config list
python mcp/cli.py config copy [client_id]
python mcp/cli.py config install codebuddy
python mcp/cli.py config remove codebuddy
python mcp/cli.py config check
```

## HTTP API

响应格式统一：

```json
{"ok": true, "data": { ... }}
{"ok": false, "error": "..."}
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/doc` | 返回本接口的机器可读说明（端点清单；根路径 `/` 同样返回） |
| GET | `/status` | 版本、后端模式、连接/采样状态、采样率、CH1–3 变量、最新值 |
| GET | `/variables` | 监视列表：名称、类型、地址、调试窗口、绑定通道 |
| GET | `/values?names=a,b` | 每个变量最新值与最后采样时间；省略 names 返回全部 |
| GET | `/samples?names=a,b&since_ms=&until_ms=&limit=` | 时间戳对齐的多列采样表（内存 + SQLite 历史）；默认返回最新 20000 行，`limit` 最大 100000，一次最多 32 个变量；结果含 `truncated` 与 `limit` 字段 |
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
| POST | `/export/csv` | `{all?, names?, since_ms?, until_ms?, path?}`：生成 `time_ms` + 每变量一列的 CSV；后台线程查询/合并/原子写入，单次最多 100000 行、32 个变量 |
| POST | `/history/clear` | 停止历史写入、清空内存波形并在后台线程删除当前配置档历史并 VACUUM；完成后恢复历史写入，GUI 线程只做快速快照/恢复 |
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
python mcp/cli.py instances
python mcp/cli.py doc
python mcp/cli.py status
python mcp/cli.py variables
python mcp/cli.py values --names g_cnt_val,g_cnt
python mcp/cli.py samples --names g_cnt_val --since-ms 1000
python mcp/cli.py watch g_cnt_val --tab 0
python mcp/cli.py bind g_cnt_val 1
python mcp/cli.py unbind g_cnt_val --channel 1
python mcp/cli.py write g_cnt_val 1.25
python mcp/cli.py write-address 0x20000000 1234 --size 4 --type int
python mcp/cli.py memory-read 0x20000000 16
python mcp/cli.py memory-write 0x20000000 01,02,03,04
python mcp/cli.py rate 1000
python mcp/cli.py sampling-start
python mcp/cli.py sampling-stop
python mcp/cli.py connect
python mcp/cli.py disconnect
python mcp/cli.py flash D:/app/build/firmware.elf
python mcp/cli.py reset
python mcp/cli.py export-csv --all --path D:/data/run.csv
python mcp/cli.py clear-history
python mcp/cli.py close
python mcp/cli.py --instance 12345 status
python mcp/cli.py request POST /reset {}
```

## MCP 服务器

`mcp/server.py` 是一个零依赖的 stdio MCP 服务器，转发到本机 HTTP 桥接服务：

```powershell
python mcp/server.py        # 开发环境直接运行
python -m mcp               # 以模块方式运行
Mcu_Studio.exe --mcp        # 打包版运行入口（由 main.py 处理）
```

支持的工具（20 个）与桥接路由集中在 `mcp/tools.py`：

- 只读（`readOnlyHint: true`）：`mcu_status`、`mcu_list_variables`、`mcu_read_values`、`mcu_read_samples`、`mcu_read_memory`
- 有副作用/破坏性（`destructiveHint: true`）：`mcu_write_variable`、`mcu_write_memory`、`mcu_flash`、`mcu_reset`、`mcu_clear_history`、`mcu_close_app`
- 其他（可能改变界面/采样状态）：`mcu_add_watch`、`mcu_bind_channel`、`mcu_unbind_channel`、`mcu_start_sampling`、`mcu_stop_sampling`、`mcu_set_sample_rate`、`mcu_connect`、`mcu_disconnect`、`mcu_export_csv`

其他行为：

- 所有工具 schema 带 `additionalProperties: false`，并带 `openWorldHint: false`。
- 每次工具调用都会重新读取注册表/发现文件，因此程序重启、端口变化后无需重启 MCP 进程。
- 长调用（带 `progressToken` 时）每 5 秒发送一次 `notifications/progress`，避免客户端误判无响应；支持 `notifications/cancelled`：取消时会关闭当前 HTTP 连接并让传输线程及时退出（桥接端已开始执行的写操作可能仍会完成，请查询状态确认）。
- 失败结果返回 `isError: true`，并附带 `code`、`details` 与 `nextStep`（如启动程序、勾选 AI 接入、多实例选择、并发繁忙等）。
- MCP 服务器限制同时进行的 `tools/call` 数量（默认 8，可用环境变量 `MCU_MCP_MAX_CONCURRENCY` 调整 1–64）；超出时立即返回 `isError: true` 与 `code: "SERVER_BUSY"`，不无限创建线程。
- `mcu_read_samples` 支持可选 `limit`、`since_ms`、`until_ms`；`mcu_export_csv` 支持可选 `since_ms`、`until_ms`。读取大段历史时建议带时间范围或使用导出。

## 长时间 / 高压运行限制

桥接层专门为长时间无人值守和高频脚本调用做了背压与隔离，普通单次操作行为不变：

- **采样查询/导出不占用 GUI 线程**：`/samples` 只在 GUI 线程复制有上限的内存切片，SQLite 查询、合并和 CSV 写入在 HTTP 工作线程完成；`/samples` 默认限制 20000 行（`limit` 最大 100000），`/export/csv` 单次最多 100000 行 / 32 个变量，超限返回明确错误并提示用 `since_ms/until_ms` 缩小范围。
- **清空历史后台化**：`/history/clear` 只快速停止写入并清空内存，然后 `DELETE + VACUUM` 在后台线程执行；完成后通过 GUI 线程恢复历史写入并更新状态栏，GUI 不会卡住。
- **GUI 调度队列有界且可取消**：待处理 GUI 任务最多 32 个；超时仍未开始的请求会被标记取消，不会在界面恢复后“迟到执行”；停止桥接时未开始的任务全部取消。
- **HTTP 并发有界**：最多 32 个 HTTP 工作线程，超出返回 HTTP 503 JSON；监听 backlog 64、请求体上限 1 MiB、响应统一 `Connection: close`、连接空闲超时 20 秒，避免长连接/突发请求累积线程和内存。
- **后台重任务有界**：`/samples`、`/export/csv`、`/history/clear` 的计算阶段最多 4 个并发，超出立即提示稍后重试。
- **实例注册表自清理**：工具调用读取注册表时会删除已退出进程的残留 `*.json`，防止多日运行后目录和每次调用扫描变慢。
- 仍有上限保护；若脚本需要极长时间的连续采集，建议使用采样控制/清空或分批按时间窗读取，而不是一次拉取全部历史。

## 常见问题

- **同时开了多个 Mcu Studio 窗口怎么办？** 用 `MCU_BRIDGE_INSTANCE=<pid 或配置档 ID>`（CLI 也支持 `--instance <pid>`）指定实例；未指定时会返回 `BRIDGE_AMBIGUOUS` 并列出候选实例。
- **重启程序或端口变了要重新配置 MCP 客户端吗？** 不需要。客户端只配置启动命令，每次调用都会重新读取实例注册表/发现文件。
- **界面正在忙或被弹窗挡住？** 请求在 GUI 线程排队，普通操作超时 10 秒、复位 15 秒；超时且尚未开始的请求会被取消，不会延迟执行；积压超过上限会返回“AI 请求积压过多”。采样/导出/清空历史的重计算不占 GUI 线程。
- **高频调用很稳但偶尔报并发错误？** 这是背压保护：HTTP 并发上限 32、后台重任务 4、MCP 工具调用默认 8；稍后重试或减少并行即可，普通单客户端不受影响。
- **报 `BRIDGE_UNAVAILABLE` / `BRIDGE_UNREACHABLE`？** 先确认 Mcu Studio 已启动、登录页已勾选“开启 AI 接入”并进入工作站；如果刚重启过，直接重试即可。
- **端口和 token 在哪里看？** 在 `%LOCALAPPDATA%\McuStudio\agent-bridges\<pid>.json`（兼容旧版 `%TEMP%\mcu_studio_bridge.json`）；`python mcp/cli.py instances` 可查看不含 token 的实例描述。
- **操作会绕过界面直接改数据吗？** 不会。除 `/doc`（直接返回说明）外，同步操作经 `_Dispatcher` 切回 GUI 线程复用窗口现有方法，遵循同一套写入队列、采样线程和数据库访问规则；`/samples`、`/export/csv`、`/history/clear` 的计算阶段在 HTTP 工作线程用独立只读连接完成（见上文“长时间 / 高压运行限制”），不直接改动 GUI 状态。

## 实现说明（供维护者/AI 阅读）

- `mcp/bridge_client.py`：实例注册表/旧版发现文件定位、PID 存活过滤、多实例选择、带进度/取消的环回 HTTP 调用与结构化异常；同时提供应用侧共用的原子写入和注册表路径函数。
- `mcp/tools.py`：工具清单、schema、注解与路由的单一真源；`mcp/server.py` 只做 JSON-RPC 协议与工具调用分发；`mcp/cli.py` 是命令行客户端；`mcp/configs.py` 负责客户端配置生成/合并/移除和连通性握手；`mcp/__main__.py` 支持 `python -m mcp`。
- 新模块 `mcu_studio/ai_bridge.py`：`AiBridge` 在 GUI 线程创建，监听的每个请求都通过 `_Dispatcher` 的 queued 信号切回 GUI 线程执行，复用现有窗口方法与线程模型（不直接跨线程操作 Qt 对象或数据库）。启动时写入用户级实例注册表和旧版发现文件，停止时清理本进程条目。
- 窗口入口：`ui_parts/window/lifecycle.py` 的 `start_ai_bridge()/stop_ai_bridge()` 与 `open_ai_access_dialog()`；配置键 `ai_bridge_enabled` 存在既有 `config_cache` 表（按配置档保存）。
- UI：`mcu_studio/ui_parts/mcp_dialog.py` 的 `McpAccessDialog` 由登录页和顶部工具栏“AI 接入”按钮打开；按钮只负责界面展示，配置逻辑全部在 `mcp/configs.py`。
- 关闭路径（`_force_close_from_titlebar` 与优雅关闭）都会先调用 `stop_ai_bridge()`，停止服务并清理发现文件与注册表条目。
- 数据与数据库：不新增表、不改列，“清空历史”只删除 `sample_history` 中当前配置档的行并 `VACUUM`；V2.5.5 及更早保存的 `live_watch_history.db` 可直接打开使用。桥接端的清空历史在后台线程执行 `DELETE/VACUUM`，完成后通过 GUI 线程重启 `SampleHistoryWriter`。
- 性能隔离：`/samples` 与 `/export/csv` 在 GUI 线程只复制有上限的内存切片（采样缓冲区有 32 MB 预算），随后在 HTTP 工作线程用自己的只读 SQLite 连接按时间范围/条数限制查询并合并；导出使用同目录临时文件 + `os.replace` 原子落盘。同步请求超时后未开始的 GUI 任务会被跳过（`_Dispatcher` 的取消标志），停止桥接会取消全部未开始任务。
- 超时：普通操作/内存切片快照 10 秒，复位 15 秒；HTTP 连接读超时 20 秒；采样/导出/清空历史的重计算不在 GUI 线程排队，受并发上限与行数上限约束。
- 不支持：流式推送（SSE/WebSocket）；需要持续数据时轮询 `/values` 或 `/samples`（建议带 `since_ms`/`limit`）。
- 构建：`build.py` 的 `REQUIRED_SOURCE_FILES` 已校验 `mcp` 包关键文件，`packaging/Mcu_Studio.spec` 的 `hiddenimports` 包含 `mcp` 包和 `mcu_studio.ui_parts.mcp_dialog`，打包后的 `Mcu_Studio.exe --mcp` 与桌面界面共用同一份代码。
- 测试：`python -m unittest discover -s mcp/tests -v`。
