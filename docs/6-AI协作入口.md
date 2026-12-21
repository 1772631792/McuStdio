# AI 协作入口（McuStudio V2.6.1）

> 给 AI 助手和新协作者的入口文档。需要完整细节时读 [`7-AI代码地图.md`](7-AI代码地图.md)。
> 本文只讲**代码在哪、谁调谁、什么不能改**，不重复用户功能说明（那部分在 [`Readme.md`](../Readme.md)）。

## 30 秒速读

| 想找什么 | 先看这里 |
| --- | --- |
| 程序从哪启动 | `main.py` → `mcu_studio/__init__.py` → `mcu_studio.ui.run_application()` → `ui_parts/window/window.py` |
| 主窗口为什么拆成多个文件 | `window.py` 只做 Mixin 组合，职责按 `lifecycle / elf / backend / workspace / sampling / variables / plot / close` 拆分 |
| 采样到波形怎么走 | `HighSpeedSamplingWorker` → `data_received` → `handle_high_speed_data` → `update_plot_canvas` |
| 关窗口为什么用 `os._exit` | 标题栏 X 走强制退出路径，避免卡在 J-Link DLL 或 SQLite 写锁（见 5.5 节） |
| AI / MCP 在哪里 | `mcu_studio/ai_bridge.py`（HTTP 桥）+ `mcp/`（服务器/客户端/配置/CLI）+ `ui_parts/mcp_dialog.py` |

## 1. 项目一句话

Cortex-M 实时变量监视/在线调参工具：解析 ELF/AXF 的符号与 DWARF，通过 SEGGER J-Link DLL 或 OpenOCD 直接读写 MCU 内存，提供波形、FFT、滑条写值和烧录。

## 2. 入口与构建边界

```
main.py                         # 唯一进程入口（--self-test 离屏自检；--mcp 运行 stdio MCP 服务器）
└─ mcu_studio.run_application() # 包级延迟导入
   └─ mcu_studio.ui.run_application()          # 门面
      └─ mcu_studio.ui_parts.window.window.run_application()
```

| 文件 | 约束 |
| --- | --- |
| `mcu_studio/ui.py` | **门面**：只做 re-export。`build.py` 强制要求它存在，不能删除/改名/改成包 |
| `build.py` / `build_portable.py` | 外部构建脚本；`packaging/Mcu_Studio.spec` 用静态 `Analysis` 追踪 import，`hiddenimports` 另含 `pylink`、`elftools`、`mcu_studio.ai_bridge` 与 `mcp.*`、`mcu_studio.ui_parts.mcp_dialog` |
| `tools/validate_project.py` | 无硬件回归校验；通过 `ui.<name>` 访问公开名字。500 组组合场景的实现在 `tools/regression_matrix.py`，由它调用 |
| `tools/regression_matrix.py` | 500 组组合场景（工作流/数值/队列/发现四张矩阵）的真正实现处 |

`main.py` 三分支：`--mcp` → `mcp.server.main()`（stdio MCP）；`--self-test [报告路径]` → 离屏自检（含校验 MCP 工具数为 20、跑一次 MCP stdio 握手）；无参数 → GUI。`--mcp` 判断优先于 `--self-test`。

**新增模块必须用静态 `from .x import y`**，否则 PyInstaller 收集不到。

## 3. 目录结构

```
mcu_studio/
├─ __init__.py          # __version__、延迟导入 run_application
├─ core.py              # ELF/DWARF、数据库、配置、探针发现、OpenOCD 进程
├─ spectrum.py          # FFT 纯计算
├─ workers.py           # 全部 QThread 后台任务
├─ ai_bridge.py         # 本机 HTTP 控制接口（AI 接入，见 8-AI接入与MCP.md）
├─ ui.py                # 门面（re-export + __all__）
└─ ui_parts/
   ├─ common.py         # 统一导入层（标准库/Qt/core/workers/spectrum）+ 常量
   ├─ theme.py          # QSS 样式
   ├─ widgets.py        # 主题化控件 + QMessageBox/QComboBox/QCheckBox 别名
   ├─ dialogs.py        # ELF 变量、J-Link 器件、解析器对话框
   ├─ sliders.py        # 滑条辅助函数与控件
   ├─ login.py          # 登录/配置窗口
   ├─ mcp_dialog.py     # AI 接入：MCP 客户端配置与连通性检测对话框
   ├─ titlebar.py       # 系统标题栏 DWM 深色着色与主题跟随（事件过滤器）
   └─ window/
      ├─ window.py      # MCUStudioWindow（组合 Mixin + 信号 + 类常量）
      ├─ lifecycle.py   # __init__ / init_ui / 标签页 / 键盘
      ├─ elf.py         # ELF 解析、符号解析、内存/TCL 访问
      ├─ backend.py     # 连接/重连/烧录/心跳
      ├─ workspace.py   # 布局持久化、变量与 ELF 同步
      ├─ sampling.py    # 采样线程、历史落库、表格刷新
      ├─ variables.py   # 变量树、通道绑定、滑条、写值
      ├─ plot.py        # 波形/FFT/测量/绘图菜单
      └─ close.py       # 关闭路径
mcp/                    # 全部 MCP/Agent 接入代码（纯标准库）：
                        #   server.py / tools.py / bridge_client.py / configs.py / cli.py / tests/
```

依赖只能向下：`ui.py → window/window.py → window/*.py → {login,dialogs,sliders} → widgets → {theme,common} → core/workers/spectrum`。

## 4. 主窗口的组合规则（最容易踩坑）

```python
class MCUStudioWindow(
    _WindowLifecycleMixin, ..., _WindowCloseMixin,   # Mixin 在前
    QMainWindow,                                     # 必须最后
):
    SLIDER_CONTROL_ROLE = ...
    POINTER_CHILD_ROLE = ...                  # 变量树指针子节点 DataRole
    variable_write_result = pyqtSignal(...)   # 信号只能定义在最终类
    session_closed = pyqtSignal(str)
```

1. `QMainWindow` 必须在 MRO 最后，否则 `closeEvent`/`eventFilter`/`keyPressEvent` 重写失效。
2. `pyqtSignal` 只能放在 QObject 子类（最终类），Mixin 里不行。
3. Mixin 之间只用 `self.xxx` 调用，**禁止跨文件 import `MCUStudioWindow`**（循环导入）。
4. Mixin 不定义 `__init__`；`super().__init__()` 会沿 MRO 走到 `QMainWindow.__init__`。

## 5. 五条关键调用链

### 5.1 启动

```
main.py → run_application()
  → QApplication + DARK_STYLE + LiveWatchDB
  → LoginConfigDialog.exec()
  → MCUStudioWindow.__init__（lifecycle.py）
     → init_ui → 定时器 → singleShot 初始 ELF 解析 → singleShot 初始后端连接
```

### 5.2 采样到波形

```
restart_sampling_thread（sampling.py）
└─ HighSpeedSamplingWorker（workers.py）  [持 jlink_lock 读内存，512 点或 25ms 刷一次]
   ├─ data_received → _handle_sampling_batch（源校验 + worker.ack_batch 流控）
   │  └─ handle_high_speed_data（sampling.py）
   │     ├─ buffer_mutex 内写 latest_values / ch_buffers / ch_time_stamps
   │     ├─ 每 5ms 采样一行 → history_writer.submit（SQLite 后台）
   │     └─ 缓冲区按 32MB 预算裁剪：capacity = max(40000, 32MB/(通道数*16)),
   │        keep = max(40000, capacity*4/5)（不是固定 25000）
   ├─ table_signal → _handle_sampling_table → _apply_table_results（表格可见行读）
   ├─ rate_signal / pacing_signal → 状态栏采样率/节拍
   └─ warning_signal / link_lost → 告警与断链处理
timer_plot(30ms) → update_plot_canvas（plot.py）
   └─ _combine_plot_series → _plot_envelope（实时 1600–6000 点/通道，按画布宽度自适应）
      注：_display_plot_data 是遗留死代码，新路径不再调用
timer_table(50ms) → low_speed_tree_refresh（sampling.py）
   └─ 主路径：worker.set_table_requests(..., 0.05) → table_signal
      （rotating_batch 每轮 512 个；LowSpeedReadWorker 仅无统一 worker 时回退）
HistoryQueryWorker（plot.py 历史回看）→ result_ready → _plot_history_finished（max_points=4096）
```

### 5.3 变量写值

```
滑条/双击 → queue_variable_write（variables.py）
├─ variable_write_spec（SHF_WRITE 段检查）→ 固件一致性确认 → 按类型编码
└─ VariableWriteWorker.submit(key, address, data, value=None)（workers.py，按 key 合并）
   └─ _jlink_write_fast / _jlink_write_safe（持 jlink_lock，memory_write32 快写或 halt 读改写 + 回读校验）
      └─ finished_signal(str,int,bool,str,object) → _variable_write_finished → variable_write_result
```

### 5.4 烧录（J-Link / OpenOCD）

```
flash_elf_by_user（backend.py）
├─ OpenOCD 模式 → _flash_elf_with_openocd → OpenOcdFlashWorker → handle_openocd_flash_finished
└─ J-Link 模式：
   ├─ 校验 ELF/JLink.exe/Flash loader + cancel_pending() + 停采样 + 释放句柄
   ├─ _close_native_link_async(old_link, next_action="flash") → _native_link_closed
   ├─ _start_pending_flash → ElfFlashWorker（JLink.exe）
   └─ handle_flash_finished → reload_elf_symbols(source="flash")（elf.py）→ restart_sampling_thread（sampling.py）
```

### 5.5 关闭

```
closeEvent（close.py）
├─ _closing_for_config=False（X / Alt+F4 / 任务栏 / 任何内部 close）
│  └─ _force_close_from_titlebar(event)
│     ├─ stop_ai_bridge()
│     ├─ 停 5 个定时器（timer_table/plot/heartbeat、elf_watch、workspace_save）
│     ├─ 标记采样/低速/写值线程 running=False（不 join）
│     ├─ 关 TCL socket、终止本软件启动的 OpenOCD
│     ├─ daemon 线程持 jlink_lock 关 J-Link（acquire 0.3s + join 0.35s）
│     ├─ app.quit() → os._exit(0)（离屏自检时跳过 os._exit）
│     └─ 系统回收句柄，探针随进程释放
└─ _closing_for_config=True（仅“返回配置”）
   ├─ save_workspace_state()（可能等 SQLite 写锁）
   └─ 停线程 → 异步关句柄 → 8 次×250ms 上限 → stop_ai_bridge → 回配置页
```

诊断：`%TEMP%\mcu_shutdown_trace.log`。没有 `closeEvent` 行说明 GUI 线程在事件到达前已被阻塞；有行但停在某步说明该步阻塞。

## 6. 硬约束（改代码前必读）

- 拆分/重构只搬代码，不改行为；行为变更单独提交。
- `mcu_studio/ui.py` 必须保留并继续 re-export 外部用到的名字（`MCUStudioWindow`、`LoginConfigDialog`、`QMessageBox`、`FIRMWARE_FILE_FILTER`、`SilentMessageBox`、`DebugVariableTree`、`ElfVariableDialog`、`InlineVariableSlider`、`automatic_slider_profile`、`rotating_batch`）。
- 不在 GUI 线程新增 `pylink`/socket/串口调用；所有硬件访问进 `QThread` 并遵守 `jlink_lock`。
- 标题栏关闭路径禁止写数据库、`join()` 线程或直接调用 `JLink.close()`；J-Link 关闭必须放 daemon 线程并有时限（当前 350 ms）。
- 不要删除 `retired_workers` / `backend_close_workers` 的引用管理。
- `ui_parts/theme.py` 的 QSS 字符串不要被格式化工具重排。
- `workers.py` 的信号名（`data_received`、`link_lost`、`finished_signal`、`error_signal`）被按名字连接，改名会静默断链。

## 7. 验证

```bash
python -m compileall -q mcu_studio
python tools/validate_project.py      # 含 500 组组合场景（实现在 tools/regression_matrix.py）
python -m unittest discover -s mcp/tests -v   # MCP 协议、工具与客户端配置
python main.py --self-test report.json
```

不要用"显示窗口 + processEvents"的临时脚本做验证：离屏模式下 pyqtgraph 布局会让进程长时间无响应。

## 8. 常见改动定位

| 想改 | 文件 |
| --- | --- |
| 样式/颜色 | `ui_parts/theme.py` |
| 系统标题栏深色着色/主题跟随 | `ui_parts/titlebar.py` |
| 基础控件、消息框 | `ui_parts/widgets.py` |
| 登录/探针扫描 | `ui_parts/login.py`、`workers.DebuggerDiscoveryWorker` |
| 主界面布局 | `ui_parts/window/lifecycle.py::init_ui` |
| 变量树/滑条/写值 | `ui_parts/window/variables.py`、`ui_parts/sliders.py` |
| 采样/历史 | `ui_parts/window/sampling.py`、`workers.HighSpeedSamplingWorker` |
| 波形/FFT | `ui_parts/window/plot.py`、`spectrum.py` |
| 烧录/重连/心跳 | `ui_parts/window/backend.py`、`workers.py` |
| ELF 解析 | `ui_parts/window/elf.py`、`core.ElfDatabase` |
| 布局持久化 | `ui_parts/window/workspace.py`、`core.LiveWatchDB` |
| 关闭/退出 | `ui_parts/window/close.py` |

## 9. AI 接入（本机 HTTP + MCP）

- 登录页勾选“开启 AI 接入”后，配置键 `ai_bridge_enabled=1` 存入 `config_cache`；`MCUStudioWindow.__init__` 末尾通过 `QTimer.singleShot(0, self.start_ai_bridge)` 启动 `mcu_studio/ai_bridge.py` 的 `AiBridge`；关闭路径（`_force_close_from_titlebar` 和优雅关闭）都会调用 `stop_ai_bridge()`。
- 默认监听 `127.0.0.1:8765`，占用时自动换端口；端口、令牌、PID、版本、配置档写入用户级实例注册表 `%LOCALAPPDATA%\McuStudio\agent-bridges\<pid>.json`（`mcp/bridge_client.py` 提供路径与原子写入），并兼容写入旧版 `%TEMP%\mcu_studio_bridge.json`。停止时清理本进程条目。
- 每个 HTTP 请求经 `_Dispatcher` 的 queued 信号切回 GUI 线程执行，复用现有窗口方法；数据库和 Qt 对象只从 GUI 线程访问。
- `mcp/` 是唯一 MCP 代码目录：`tools.py` 工具清单/schema/注解/路由单一真源；`server.py` stdio 协议、进度通知与取消；`bridge_client.py` 注册表/发现文件定位、多实例选择与 HTTP 调用；`configs.py` 客户端配置合并/移除/连通性检测；`cli.py` 命令行客户端。不从 `tools/` 复制旧脚本。
- 界面：登录页“MCP 客户端配置…”/“复制 MCP 配置”，工作站顶部“AI 接入”按钮，对话框 `ui_parts/mcp_dialog.py`。写入只合并 `mcu-studio` 条目并保留其他服务器/设置；客户端配置不含端口/token；打包版启动命令 `Mcu_Studio.exe --mcp`。
- 权限不设逐工具限制（只需登录页一个开关；可写值、烧录、复位、清空历史、关闭程序），工具注解仅提示读取/破坏性；安全依靠回环绑定与实例文件中的令牌。修改关闭/启动逻辑时保持 `start_ai_bridge()/stop_ai_bridge()` 的配对调用。
- 详细端点、工具清单与客户端路径见 [`8-AI接入与MCP.md`](8-AI接入与MCP.md) 与 [`mcp/README.md`](../mcp/README.md)。新增或修改 `mcp/` 代码后运行 `python -m unittest discover -s mcp/tests -v`。
