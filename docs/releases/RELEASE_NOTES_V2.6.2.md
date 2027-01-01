# MCU Live Watch Studio V2.6.2

V2.6.2 以**全速原始录波与可靠历史回看**为核心：Rust 采样子进程按实际采样率把每个采样组完整写入 `.mcraw` 二进制录波文件，解除历史数据约 200 Hz 的保存限制；同时合入第二轮采样引擎优化（无阻塞队列、64 位序列号与完整性统计、严格 ReadMem 校验、低 CPU 定速等待、按速度自适应读块规划）和长间隔定位/调度修复。旧配置、旧 SQLite 历史与操作方式保持兼容。

## 主要更新

- **全速原始录波**：`mcu_studio/native/rust/fast_sampler.rs` 新增独立记录线程与分块 `.mcraw` 写入（`MCRW` 头、`CHK1` 块、`END1` footer、CRC32、64 位序列号、QPC 真实时间戳）；停止时排空队列并 `sync_data`，异常中断可读完整块并标记不完整。
- **全速回看与导出**：新增 `mcu_studio/history_recording.py`、`mcu_studio/ui_parts/recording_browser.py` 与录波索引表；右键“全速录波历史…”支持录波选择、变量切换、缩放拖动、刷新与 CSV 导出；历史查询/CSV 导出优先使用原始录波，旧 SQLite 200 Hz 数据回退兼容。暂停显示时采样与录波继续，恢复后跟随最新数据。
- **完整性统计**：区分硬件采样组、变量值、显示、提交队列与最终落盘；记录队列满/文件缺口/重复/读取错误均显式计数并可追踪，正常停止后重新打开文件逐项核验。
- **第二轮采样优化**：有界无阻塞帧队列与 `FSM2` 帧（64 位序列号 + 累计计数）；`JLINKARM_ReadMem/ReadMemEx` 严格返回字节数校验；按周期固定 150/350 us 自旋窗口（200 Hz CPU 约 4–12%，1000 Hz 约 8.6%）；按 4000/8000 kHz 实测成本表做 DP 读块规划；原生子进程启动失败自动重试。
- **长间隔定位与显示**：采样阶段追踪（可输出 `.gaps.csv`）定位延迟主要发生在读取阶段；采样线程相对辅助线程提高一级优先级、超半周期后从实际起点重排、满负载下表格新字段每轮最多强制读一项；实时/历史波形按原始采样间隔断线显示，不推断丢失点数、不修改原始数据与 CSV。
- **实机验证**：4000/8000 kHz 每档 6 场景各 180 s，全部 100% 保存、CRC 正确、无缺口/重复/丢弃，CSV 与原始文件一致；4000 kHz 约 4.35/2.66/1.24/1.00 kHz（1ch/8ch/4ch/16ch），8000 kHz 约 4.51/2.80/1.36/1.00 kHz。周期长尾仍存在（Windows/USB 偶发），已在原始时间戳保留并在波形中显示断口。

## 兼容性

- 数据库自动新增 `raw_recordings` 索引表（`CREATE TABLE IF NOT EXISTS`），旧数据库可直接沿用；SQLite 原有 `sample_history` 与变量/配置表不变。
- 现有配置档、变量绑定、滑条设置、CSV 格式与旧 SQLite 历史回看保持兼容。
- Rust 仍是默认高速采样引擎，C（`fast_sampler.exe`）与 Python 回退保留；仅 Rust 路径写入 `.mcraw`。
- 适配器速度仍支持 4000 kHz（默认）/8000 kHz，不自动更改用户配置。

## 验证

- `python tools/validate_project.py`：500 组组合场景与组件校验通过
- `python -m unittest discover -s mcp/tests`：42 / 42 通过
- `python tools/validate_history_recording.py`：25 / 25 通过
- `python tools/validate_recording_ui.py`：全部通过
- `python main.py --self-test`：通过

## 构建产物

- `Mcu_Studio.exe`
- `Mcu_Studio_Portable_v2.6.2.zip`
- `OpenOCD.zip`（沿用）
- `SHA256SUMS.txt`

## SHA256

- `Mcu_Studio.exe`: `ed4a3517f0e10601d35aee51bc0b140ec57a159db028c272004aa71b3cb9d815`
- `Mcu_Studio_Portable_v2.6.2.zip`: `dd50aedef388ae18c687f3e6f684b65557de92379df86f618240f537e1f2a51c`
- `OpenOCD.zip`: `3a97a6f6e763ea2302fc83dd7d36822d44fd1199537364f12ec4925b8be1d264`
