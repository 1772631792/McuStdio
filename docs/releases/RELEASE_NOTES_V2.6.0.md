# MCU Live Watch Studio V2.6.0

V2.6.0 是采样稳定性、调试性能和关闭可靠性的大版本：在保留原生 C 高速采样吞吐的同时，把多进程 J-Link 隔离方式做到与 Python `pylink` 一致，并修复首次启动表格“读取中…”、导出末尾成簇 5 ms、长时间卡住与关闭卡死等问题。数据库结构未变化，V2.5.9 及更早版本保存的配置数据库可直接使用。

## 核心更新

### 1. 原生 C 采样子进程：C 的速度 + Python 级稳定性

- **零依赖 Rust 采样进程（新增，默认优先）**：`mcu_studio/native/rust/fast_sampler.rs`，仅标准库 + `extern "system"` Windows/J-Link FFI，无第三方 crate；预分配全部 Vec/缓冲、RAII Drop 释放私有 DLL/临时副本/TCP/timer，协议与 C/Python 一致（`FSMP` 帧、独立临时目录、表格首读后严格波形优先）。`mcu_studio/native/c/fast_sampler.c` 同步迁入；默认顺序 Rust→C→Python，`MCU_STUDIO_NATIVE_SAMPLER=0` 强制 Python、`=c` 强制 C。构建脚本自动编译两个原生程序。本轮仅改代码未重新打包。

- **私有 J-Link DLL 隔离**：C 子进程不再直接 `LoadLibraryA` 原 DLL，而是复制到 `%TEMP%\mcu_jlink_<pid>_<tick>_<n>.dll` 后加载，退出时删除；父进程为每个子进程分配独立 `TEMP/TMP/TMPDIR` 目录，结束或强杀后递归清理，避免多进程共享 J-Link DLL 全局状态造成断连/重连/探针卡死。
- **默认原生 C，Python 回退**：优先运行 `runtime/fast_sampler.exe`；设置 `MCU_STUDIO_NATIVE_SAMPLER=0` 可强制 Python `fast_sampler.py` 回退；冻结版 Python 回退命令已改为 `Mcu_Studio.exe --fast-sampler`。
- **高精度节拍**：`QueryPerformanceCounter` 时间戳、固定网格 pacing、1.5 ms 尾部自旋；实测完整应用 4 MHz 下单变量约 **3,000–3,200 Hz**，p50≈0.31 ms、p99≈0.59 ms，接近 J-Link V9 @4 MHz 底层 `ReadMem` 上限（无竞争裸读取约 0.23–0.24 ms/4 B）。J-Link V9.70/更高 SWD 时钟下按 LiveDebug 基准可更高。
- **表格读取**：首次启动/新出现字段必读初值（无空闲余量也最多补读 8 个小字段），拿到值后高采样饱和时严格波形优先，仅利用网格空闲余量刷新；5 Hz 表格读取在子进程完成，不再与父进程争抢 J-Link。

### 2. 长时间运行与关闭

- 1.2 s 无帧看门狗：子进程阻塞时立即终止并报告链路丢失，不冻结界面。
- `stop()`、标题栏强制关闭、`atexit` 统一立即 kill 子进程并关闭 socket；`stderr` 改临时文件并限制输出，J-Link 错误回调不再弹模态框。
- 关闭等待缩短（采样 120 ms、历史 150 ms），重试上限 4；关闭前 SQLite `busy_timeout=250 ms`，防止数据库锁导致“Python 未响应”。
- 模拟卡死 worker 关闭测试约 454 ms 完成并发出 `session_closed`。

### 3. 导出收尾与绘图

- 导出内存快照按 2048 点分块拷贝并让出 GIL；修复长时间运行后导出末尾连续 3 点约 5 ms 的尾簇。最新 28.2 s / 85,068 行 CSV 实测末尾 50 点最大间隔 0.42 ms，p50=0.313 ms、p99=0.591 ms、p99.9=0.841 ms。
- 高采样率绘图经 30,000 点 + 2 ms 尖峰测试，envelope 每列保留首/最小/最大/末值，峰值与时间单调性保持。
- CSV 导出：SQLite/内存合并、流式写盘、错误容错（损坏库/占用/缺表时回退仅导出内存数据并中文提示）。

### 4. 适配器速度

- 仅保留 **4 MHz（推荐）** / **8 MHz** 两档；移除 0/默认、1 MHz、2 MHz、12 MHz 动态档位，旧配置自动回退 4 MHz。
- 8 MHz 在旧款 J-Link/长排线可能因 SWD 信号余量不足产生重试反而变慢，默认保持 4 MHz。

### 5. 可选固件 RAM 环形缓冲 8 kHz 模式

- `firmware/mcu_hs_capture.h/.c` + `firmware/README.md`：固件定时器采样写入 RAM 环形缓冲，工具按 `sample_seq / sample_rate_hz` 输出确定性 0.125 ms / 0.25 ms / 0.5 ms 时间网格。
- PY32F002A 4 KB SRAM 建议 512 槽单通道（2 KB）：2 kHz 约 256 ms、4 kHz 约 128 ms、8 kHz 约 64 ms 主机停顿缓冲；模拟 8 kHz 实测间隔 min/median/max ≈0.12493/0.12500/0.12517 ms。
- 工具检测 ELF 符号 `mcu_hs_capture` 后显示“高速缓存”按钮，最高 4 路对齐标量；未集成固件时自动保持 SWD 轮询。

### 6. 继承 2.5.8 / 2.5.9 的能力

- C++/STL 容器与智能指针运行期展开、`vector<bool>`、RTTI 动态类型、ELF/AXF 符号/DWARF5 `addrx`/函数行表/诊断、烧录提速与降速回退、烧录后复位选项、变量表 5 Hz 刷新、异步 CSV 导出与历史容错、实物烧录/性能测试脚本与报告等。

- **Rust 采样频率跳动修复（与 C 对齐）**：移除 Rust 独有的 `timeBeginPeriod(1)`/winmm，等待循环逐字对齐 C（Sleep 毫秒截断 + 1.5 ms 自旋 + 20 ms 心跳）；30/200/500/1000 Hz 上报与 C 一样严格稳定；未重新打包。

## 兼容性

- 数据库结构未变化：V2.5.9 / V2.5.8 及更早版本 `live_watch_history.db` 可直接使用。
- 旧配置保存的 0/1/2/12 MHz 适配器速度自动回退 4 MHz。
- 工程配置和变量绑定/波形布局保持不变。

## 验证

- `tools/validate_project.py`：148 / 148 通过
- `mcp/tests`：42 / 42 通过
- `main.py --self-test`：通过
- 实物 J-Link V9 @4 MHz + PY32F002Ax5：原生 C 采样约 3,007 Hz、p99≈0.586 ms、链路在线无重连，关闭约 289 ms；烧录/复位/同固件跳过 5 / 5 通过；固件 C 模块 `arm-none-eabi-gcc -mcpu=cortex-m0plus` 编译通过。

## 构建产物

- `Mcu_Studio.exe`
- `Mcu_Studio_Portable_v2.6.0.zip`
- `OpenOCD.zip`（沿用）
- `SHA256SUMS.txt`

## SHA256

- `Mcu_Studio.exe`: `e60ab6fb6f74a7e1bd9f3a2d6ade48bc20dbd5b985ed7d34f7841b366121bc85`
- `Mcu_Studio_Portable_v2.6.0.zip`: `668234c5e22e0b61ffaca0e0a7db314251d79fd89c7fa2749d8f0187451dbf69`
- `OpenOCD.zip`: `3a97a6f6e763ea2302fc83dd7d36822d44fd1199537364f12ec4925b8be1d264`
