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
- 继承 V2.5.8 的 C++/STL 运行期展开、RTTI 动态类型、ELF/AXF 符号提取增强、烧录提速/降速回退、5 Hz 表格刷新、异步 CSV 导出、界面布局与右键菜单修复等全部改进。

## 兼容性

- 数据库结构未变化：V2.5.8 及更早版本的 `live_watch_history.db` 可直接使用。
- 配置项未新增必填项；已有配置数据库、变量、滑条、波形布局保持不变。
- 采样目标档位保留原选项（自定义 / 500 Hz / 1 kHz / 2 kHz / 4 kHz / 8 kHz），实际频率以顶部“实际 xx Hz”显示为准。

## 构建状态

- 本轮代码修改已通过无硬件自动化和 J-Link 实物只读采样/性能验证；正式发布前需执行 `python build.py`、`python build_portable.py` 重新生成本版本 EXE 与便携版 zip。
- `tools/validate_project.py`、MCP 测试、`main.py --self-test` 通过。

## SHA256

- `Mcu_Studio.exe`: `待发布时由 release.py 回填`
- `Mcu_Studio_Portable_v2.5.9.zip`: `待发布时由 release.py 回填`
- `OpenOCD.zip`: `待发布时由 release.py 回填`
