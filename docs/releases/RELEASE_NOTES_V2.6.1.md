# MCU Live Watch Studio V2.6.1

V2.6.1 在 V2.6.0 的稳定性基础上，将 PC 侧高速采样默认切换为**无第三方依赖的 Rust 子进程**（保留 C / Python 回退），并完成 Rust 与 C 的逐字节拍对齐，修复 Rust 独有采样频率跳动。数据库结构与配置格式不变，V2.6.0 及更早版本保存的数据可直接使用。

## 主要更新

- **默认 Rust 高速采样子进程**：新增 `mcu_studio/native/rust/fast_sampler.rs`，仅使用 Rust `std` + `kernel32` FFI，无任何 Cargo/第三方 crate；C 源码同步迁入 `mcu_studio/native/c/fast_sampler.c`。
- **路径优先级**：`runtime/fast_sampler_rs.exe` → `runtime/fast_sampler.exe` → Python `fast_sampler.py`；`MCU_STUDIO_NATIVE_SAMPLER=0` 强制 Python，`=c` 强制 C。
- **安全与资源管理**：所有采样/表格缓冲启动时预分配、解码带边界检查；`Drop` 自动释放私有 J-Link DLL 副本、临时目录、TCP、进程句柄；复制私有 DLL（`mcu_jlink_rs_*.dll`）隔离 J-Link 多进程全局状态，异常/强杀后由父进程清理独立临时目录。
- **节拍与稳定性**：与 C 相同 QPC 时间戳、High 优先级、固定网格节拍；移除 Rust 独有的 `timeBeginPeriod(1)`，等待循环与 C 完全一致（`Sleep` 毫秒截断 + 1.5 ms 自旋 + 20 ms 心跳）；协议保持 `FSMP` 二进制帧、严格波形优先、首次启动表格字段必读初值。
- **打包同步**：`build.py` 的 `build_native_samplers()` 自动编译 C 与 Rust；`build_portable.py` 复制两者；PyInstaller spec 同时打包 `fast_sampler.exe` 与 `fast_sampler_rs.exe`。
- **继承 V2.6.0**：私有 DLL 隔离消除双进程断连、1.2 s 看门狗、停止/强制关闭/`atexit` 立即回收、首次启动表格初值、导出末尾 5 ms 成簇修复、适配器速度仅 4 MHz（推荐）/8 MHz、固件 RAM 环形缓冲 8 kHz 可选模式等。

## 实测

- 同硬件直接对比 C/Rust：目标 30/200/500/1000 Hz 上报均稳定为 30.0/200.0/500.0/1000.0，无频率跳动；4 kHz 目标实际约 3.9 kHz（探针吞吐上限）。
- 完整应用 4 kHz 目标：约 3,000–3,200 Hz，p50≈0.31 ms，p99≈0.59 ms；`g_cnt_A` 首次表格值正常、波形值正常，停止采样约 10–11 ms。
- 导出 28.2 s / 85,068 行 CSV：末尾 50 点最大间隔 0.423 ms；p50=0.313 ms、p99=0.591 ms、p99.9=0.841 ms。


## 采样期间单一 J-Link 物理会话（后续优化）

- 新增 `JLinkSession`：高速采样期间窗口保留逻辑连接对象但关闭父物理句柄，只有采样子进程持有 J-Link；父端硬件访问（变量写入/读内存/布局扫描/复位等）经门锁暂停子进程、等待退出确认、重连父端执行、完成后关闭父端并恢复子采样，所有切换按代次串行。
- 实测 4 MHz 60 s：持续 4066.8 Hz（旧双连接基线约 3170 Hz，提升 28.3%），p50=0.229 ms、p99=0.446 ms、max=3.246 ms；≥1 ms 20 次/分钟（基线 61，下降 67%），≥3 ms 1 次、≥7 ms 0 次；采样期间父连接 `opened()==False`，无重连/残留进程。

- **父端突发窗口**：父操作释放后保留 300 ms burst grace，连续滑条写/读复用已打开的父会话不重复暂停重连；超时自动关闭父句柄并恢复子采样。

- **布局查询转发到子进程**：Rust 子进程支持控制文件只读请求，采样期间结构化容器布局扫描由 `_RemoteChildLink` 转发给持有 J-Link 的子进程执行，不再暂停采样/重连父端；C/Python 回退保留串行路径。

- **第三轮验收**：4 MHz 60 s×2 双达标（3941.6/3981.4 Hz，≥1 ms 34/37 每分钟）；4 MHz 120 s 吞吐达标但长间隔降幅未达 30%；8 MHz 三轮吞吐均值 +17.8% 达标但 ≥1 ms 未下降。控制文件固定复用 + 自适应轮询后远程布局读 p50≈4.6 ms。ETW/WPR 未完成。

## 兼容性

- 数据库结构未变化：V2.6.0 / V2.5.9 及更早配置数据库可直接使用。
- 采样子进程默认变为 Rust，但协议、时间戳语义、CSV 格式与 C/Python 完全一致。
- 旧配置保存的非 4/8 MHz 适配器速度自动回退 4 MHz。

## 验证

- `tools/validate_project.py`：148 / 148 通过
- `mcp/tests`：42 / 42 通过
- `main.py --self-test`：通过
- `firmware/mcu_hs_capture.c` Cortex-M0+ 编译通过

## 构建产物

- `Mcu_Studio.exe`
- `Mcu_Studio_Portable_v2.6.1.zip`
- `OpenOCD.zip`（沿用）
- `SHA256SUMS.txt`

## SHA256

- `Mcu_Studio.exe`: `60319ea5869e4bfa892ca2a8df79c3fdced874cdda34d2d2c559475bda53f78e`
- `Mcu_Studio_Portable_v2.6.1.zip`: `dd7355bf654989b129ad5644e392bebd8307898b1d9de93592149dfdee281cb0`
- `OpenOCD.zip`: `3a97a6f6e763ea2302fc83dd7d36822d44fd1199537364f12ec4925b8be1d264`
