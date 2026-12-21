# MCU Live Watch Studio V2.5.9

V2.5.9 修复 CSV 导出在历史数据库异常时直接报英文错误的问题，并提升采样节拍透明度与稳定性，明确 SWD 轮询采样上限。数据库结构未变化，V2.5.8 及更早版本保存的配置数据库可直接使用。

## 主要更新

- **采样实际频率可见**：顶部采样区域新增“实际采样频率 / 目标采样频率”实时标签；目标无法达到时以橙色显示实际值并在 tooltip 解释 SWD 轮询限制。8 kHz 档位是请求目标，实际由探针吞吐决定（单路约 1 kHz），不再让用户误以为按 8 kHz 采样。
- **节拍更稳定**：自适应降速改用中位数成本 + 迟滞收敛，避免偶发 USB/探针延迟造成长时间低速率或 2–10 ms 周期抖动；波形采样与 5 Hz 表格读取共存时限制单周期表格读取预算（额外 1024 B / 8 条命令），展开超大结构体时不再明显拉长波形采样间隔。
- **CSV 导出容错与中文错误提示**：历史数据库损坏（`database disk image is malformed`）、被占用、缺少 `sample_history` 表或不是 SQLite 文件时，会弹出中文说明并自动回退为仅导出当前内存中的采样数据；写文件失败也显示中文原因，不再出现一串英文直接导出失败。
- **关于 2 ms 级 PID 超调**：SWD 轮询受 J-Link 内存读延迟限制，单路最高约 1 kHz（约 1 ms/点），无法可靠捕捉 2 ms 超调；CSV 中是实际采样时间戳。需要真正 8 kHz/亚毫秒级观测时，应在固件用定时器/ADC DMA 写入 RAM 环形缓冲，工具通过批量读取缓冲区获取数据（后续可选高速采集模式）。
- **原生 J-Link 快路径**：直接调用 `JLINKARM_ReadMem`，无表格轮询/自适应安全等待时按底层极限跑；4 路连续标量目标 1 kHz/2 kHz 实测约 975/1957 Hz；单变量 4B 目标 8 kHz 本机实测约 3.8 kHz（4 路连续约 3.2 kHz、16 路连续约 1.8 kHz、64 路连续约 0.65 kHz；16 路每个隔 224 B 分散约 252 Hz，受本机旧固件 J-Link V9 @4 MHz 单次 `ReadMem` ≈0.23 ms 限制）。完整应用内单变量 8 kHz 请求导出 CSV 实测 p50≈0.246 ms、p90≈0.349 ms（仍有少量表格/UI 导致的毫秒级尖峰）。
- **可选固件 RAM 环形缓冲模式（真正 8 kHz 确定性采样）**：新增 `firmware/mcu_hs_capture.h/.c`、`firmware/README.md`；在固件中放置全局 `mcu_hs_capture` 控制块并在 8 kHz 定时器中断调用 `mcu_hs_capture_isr()`，工具加载 ELF 后采样区出现“高速缓存”按钮，配置最多 4 路 1/2/4 字节标量地址并批量读取环形缓冲，按 `seq / sample_rate_hz` 生成确定性时间戳。模拟 8 kHz 固件实测样本间隔 min/median/max ≈0.12493/0.12500/0.12517 ms；未集成时自动保持/回退 SWD 轮询。固件模块已用 `arm-none-eabi-gcc -mcpu=cortex-m0plus` 编译通过；未修改你的外部 PY32 固件工程，需按 README 接入后再用实物验证。
- **全档位与低速多变量节拍优化**：快路径采用固定网格累计截止时间（偶发延迟补拍），等待尾部自旋 1.5 ms，低速多变量可稳定达到目标周期。合成链接验证（`tools/benchmark_jlink_fast.py --synthetic-memory`）13 个场景全部达标：4/16/64 路连续及 16 路分散在 200/500/1000/2000/8000 Hz 目标下 p50 精确为目标间隔（5.000/2.000/1.000/0.500/0.125 ms），4 路闭环 1000/2000 Hz 实测 p50=1.000/0.500 ms；真实硬件可达上限受探针单次 `ReadMem` 限制（本机旧 J-Link V9 @4 MHz：单变量≈3.8 kHz、4 路连续≈3.2 kHz、16 路连续≈1.8 kHz、64 路连续≈0.65 kHz、16 路分散≈252 Hz，更新款 V9.70/更高 SWD 时钟按 LiveDebug 指标更高）。
- **消除 GUI 引起的 3 ms 采样间隔**：排查发现 J-Link 直读循环本身无周期性尖峰，3 ms 间隔来自波形重绘/表格刷新定时器占用 Python GIL。轮询循环现在运行在独立子进程 `mcu_studio/fast_sampler.py`（冻结版由 `Mcu_Studio.exe --fast-sampler` 启动），通过本机 TCP 发送带高精度时间戳的帧；主进程仍处理表格/布局/写值。应用内实测≥3 ms 间隔占比由约 4.3% 降至约 0.12%，p99 约 1.1 ms；真 8 kHz 无抖动仍推荐固件环形缓冲模式。打包脚本已将 `fast_sampler.py` 纳入必需文件和 PyInstaller hiddenimports。
- **清除长期运行残余尖峰**：独立采样子进程关闭 GC、提高进程优先级；5 Hz 表格读取迁入子进程并利用固定网格空闲余量执行，饱和时每个表格节拍仅读 1 个小字段，不再与父进程同时抢占 J-Link。完整应用 3.5 s 实测 7,195 点，p50≈0.329 ms、p99≈0.628 ms、max≈2.48 ms，≥3 ms 间隔 0 次；表格回调正常，停止采样 24 ms。剩余极少数 ~1.5–2.5 ms 长尾属 OS/调度或表格强制单字段读取。
- **适配器速度与严格波形优先调整**：适配器速度仅保留 4 MHz（推荐）/8 MHz 两档，默认 4 MHz，旧配置自动回退 4 MHz；采样子进程优先级提高到 High（失败回退 AboveNormal）并固定 `ReadMem` ctypes 原型；目标频率饱和且无采样余量时不再强制读取表格字段，表格只在空闲余量读取，避免额外周期毛刺（高采样饱和期间表格可能暂停更新，500/1000 Hz 或固件环形缓冲模式下表格正常利用空闲刷新）。实机 8 kHz 严格模式 2.2 s：6,733 点、p50≈0.265 ms、p99≈0.462 ms、max≈2.84 ms、≥3 ms 为 0。原生 C 整进程替换评估：当前已直调 `JLINKARM_ReadMem`，Python 侧开销很小，暂不重写。
- **原生 C 采样循环**：`mcu_studio/native/c/fast_sampler.c` → `runtime/fast_sampler.exe`；导出 J-Link DLL 函数直调，QPC 时间戳、固定网格、表格空闲余量读取、预分配缓冲区（按配置通道/块动态分配，统一 cleanup 释放），TCP 二进制帧（通道解码在父进程）；构建脚本/打包 spec 已纳入。源码缺失 native exe 时仍回退 Python `fast_sampler.py`。实机验证 8 kHz/500 Hz 正常（500 Hz 表格约 4.7 Hz 更新，波形间隔 2.000 ms）。
- 独占 J-Link 现状：5 Hz 表格读取已迁入采样子进程；父进程在常规波形采样期间不访问 J-Link，只有用户展开运行期容器布局扫描或写值/滑条时才短暂使用父连接（尚未做跨进程暂停协调，极端交互瞬间仍可能与子进程产生一次总线争用）。
- **长时间运行与关闭稳定性修复**：
  - 原生/Python 采样子进程加 1.2 s 帧看门狗：若探针通信阻塞不再无限等，自动终止子进程、报告链路丢失并停止采样，不冻结界面。
  - `HighSpeedSamplingWorker.stop()`、标题栏强制关闭与 `atexit` 均立即 kill 子进程并关闭 socket，避免遗留 `fast_sampler.exe` 占用 J-Link 导致托盘/下次启动异常；`stderr` 改临时文件防止管道满阻塞，错误输出每种进程限 5 行。
  - 关闭重试上限 8→4，采样等待 300→120 ms、历史写入等待 500→150 ms；关闭前 `PRAGMA busy_timeout=250 ms`，避免数据库锁让关闭界面未响应；无响应 worker 关闭后约 0.5 s 内退出。
  - 实机无响应探针需物理重新插拔 J-Link USB 或重新上电恢复；软件侧不再弹模态超时框。
- **默认恢复 Python 采样进程（稳定性优先）**：实测原生 C 子进程与主进程并发打开 J-Link 时，在部分驱动/探针上会 destabilize 主连接造成开局反复重连；现已将默认路径切回 Python `fast_sampler.py`（仍保留独立进程、严格波形优先、表格空闲读取、1.2 s 看门狗、立即关闭回收、静默 J-Link 回调）。原生 C `runtime/fast_sampler.exe` 改为可选，需设置 `MCU_STUDIO_NATIVE_SAMPLER=1` 才启用。若探针此前已因驱动超时卡死，请重新插拔 J-Link USB 一次。
- **原生 C 子进程改用私有 J-Link DLL 副本（稳定性与 Python 一致，保留 C 速度）**：比对 `pylink.library.Library.load()` 发现其通过临时 DLL 副本隔离多进程 J-Link DLL 全局状态；C 子进程此前直接加载原始 `JLink_x64.dll` 与主进程冲突导致重连/探针超时。现在 C 启动时复制私有 DLL（`mcu_jlink_*.dll`）加载并在退出时删除，父进程给每个子进程独立临时目录并在结束/强杀后整体清理；Python 回退路径同样隔离。默认启用原生 C，`MCU_STUDIO_NATIVE_SAMPLER=0` 可强制 Python。实机完整应用复测：6,616 点/2.2 s，约 3,007 Hz，p50≈0.313 ms，p99≈0.586 ms，水平在线无重连，关闭约 289 ms，无残留进程/临时 DLL。
- **首次启动表格先给初值，随后严格波形优先**：C/Python 子进程为表格请求跟踪 `done` 状态；新出现/启动时的可见字段必读一次（无空闲余量时每节拍最多补读 8 个小字段，实际仅初始少数几项），有值后高采样饱和时不再强制读表，只在空闲余量刷新。解决了首次启动 `g_cnt_A` 等未绑定波形的表格变量长期显示“读取中…”的问题（取消波形显示才出现）。
- **导出尾部成簇（最后 3 点 ~5 ms）解释与修复**：典型为 GUI 线程导出时一次性深拷贝 6 万+内存采样对，持续占用 GIL，采样线程（特别是进程内兼容路径）在文件末尾被以 5 ms GIL 切片停住；现在快照每 2048 点让出 GIL 一次。另修复冻结版 Python 回退子进程命令应为 `--fast-sampler`。原生 C/Python 独立子进程正常时其时间戳不受 GUI 拷贝影响；若仍见尾簇，确认运行最新代码重启，或在停止后等 100 ms/截尾 20 ms。
- 继承 V2.5.8 的 C++/STL 运行期展开、RTTI 动态类型、ELF/AXF 符号提取增强、烧录提速/降速回退、5 Hz 表格刷新、异步 CSV 导出、界面布局与右键菜单修复等全部改进。

## 兼容性

- 数据库结构未变化：V2.5.8 及更早版本的 `live_watch_history.db` 可直接使用。
- 配置项未新增必填项；已有配置数据库、变量、滑条、波形布局保持不变。
- 采样目标档位保留原选项（自定义 / 500 Hz / 1 kHz / 2 kHz / 4 kHz / 8 kHz），实际频率以顶部“实际 xx Hz”显示为准。

## 构建状态

- 已执行 `python build.py`、`python build_portable.py` 并生成最新含挂起/关闭修复的 `dist/Mcu_Studio.exe` 与 `dist/Mcu_Studio_Portable_v2.5.9.zip`；单文件 EXE 内已包含 `runtime/fast_sampler.exe`，便携版已包含 `runtime/fast_sampler.exe` 与 OpenOCD。
- `tools/validate_project.py`、MCP 测试、`main.py --self-test` 通过。

## SHA256

- `Mcu_Studio.exe`: `待发布时由 release.py 回填`
- `Mcu_Studio_Portable_v2.5.9.zip`: `待发布时由 release.py 回填`
- `OpenOCD.zip`: `待发布时由 release.py 回填`
