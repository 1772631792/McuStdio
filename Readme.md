# MCU Live Watch Studio V2.5.9

用于 Cortex-M 的实时变量监视、在线调参、波形分析和固件烧录工具。

软件读取 ELF/AXF 中的符号和 DWARF 调试信息，通过 SEGGER J-Link DLL 或 OpenOCD 读写 MCU 内存。固件不需要增加串口协议，普通变量监视也不依赖断点。适用于电机控制、数字电源、PID 调参、传感器和现场测试。

![MCU Live Watch Studio V2.5.9 多变量滑动调参与实时波形](assets/screenshots/v2-workspace-sliders.png)

| 需求 | 对应功能 |
| --- | --- |
| 查看运行中的变量 | ELF/AXF 变量浏览器、三个调试窗口、结构体和数组展开 |
| 在线调整参数 | 多变量滑动条、直接写值、步进与范围保存 |
| 查看动态变化 | CH1～CH3 多变量波形、暂停、缩放、光标和两点测量 |
| 分析频率和谐波 | 独立 FFT 视图、基波、谐波、THD、线性幅值和 dBc |
| 保存测试结果 | SQLite 历史、CSV 导出、多套项目配置 |
| 使用不同探针 | J-Link 原生、ST-Link、CMSIS-DAP/DAPLink、OpenOCD |
| 烧录和切换固件 | ELF/AXF 烧录、校验、复位、烧录后地址同步 |

## 目录

- [V2.5.9 重点更新](#v259-重点更新)
- [下载与版本选择](#下载与版本选择)
- [五分钟开始使用](#五分钟开始使用)
- [功能说明](#功能说明)
- [调试后端与探针](#调试后端与探针)
- [数据保存与多项目配置](#数据保存与多项目配置)
- [连接、烧录与退出安全](#连接烧录与退出安全)
- [AI 接入教程（HTTP + MCP）](#ai-接入教程http--mcp)
- [源码运行、校验与打包](#源码运行校验与打包)

## V2.5.9 重点更新

- **全档位节拍与低速多变量**：J-Link 快路径按固定时间网格推进，偶发延迟自动补拍；4/16/64 路在 200/500/1000/2000/8000 Hz 目标下 p50 精确到目标周期，4 路闭环 1000/2000 Hz 可达；硬件极限受探针单次读限制（本机旧 J-Link V9 @4 MHz：单变量≈3.8 kHz、4 路连续≈3.2 kHz、16 路连续≈1.8 kHz、64 路连续≈0.65 kHz、16 路分散≈252 Hz；更新探针/更高 SWD 时钟按 LiveDebug 指标更高）。
- **导出尾部 GIL 卡顿修复**：导出内存快照改为 2048 点分块复制并让出 GIL；冻结版 Python 回退子进程改用 `--fast-sampler`。导出末尾 3 点约 5 ms 间隔来自导出瞬间 GUI 线程长时间持 GIL 的兼容路径（正常独立采样子进程不受影响）；如仍见可等停止后 100 ms 导出。
- **首启表格初值保证**：表格字段首次出现/启动时必读一次（无采样余量也补读，最多 8 个小字段），取得初值后高采样饱和时保持严格波形优先（仅空闲余量刷新），不再出现只读表格变量长期“读取中…”。
- **原生 C 子进程私有 DLL 隔离**：与 pylink 相同，每个 C/Python 采样子进程使用独立的临时 J-Link DLL 副本和独立临时目录（退出/强杀后清理），消除与主进程共享 DLL 状态导致的重连/超时；默认使用 C 路径（`MCU_STUDIO_NATIVE_SAMPLER=0` 可强制 Python 回退），保留看门狗/立即回收/严格波形优先。
- **长时间运行/关闭卡死修复**：采样子进程 1.2 s 无帧看门狗自动终止并报链路丢失；停止/强制关闭/退出立即回收原生子进程与 socket，stderr 落临时文件避免管道阻塞；关闭等待与重试缩短，DB `busy_timeout=250 ms`，J-Link 超时不再弹窗；探针若已底层无响应需重新插拔 USB/上电。
- **原生 C 高速采样进程 + 严格优先波形**：`runtime/fast_sampler.exe`（`tools/native_fast_sampler.c`）直接调用 J-Link DLL，QPC 时间戳、预分配内存统一释放、固定网格节拍；采样子进程优先使用原生程序，缺失回退 Python。常规采样父进程不访问 J-Link，表格在子进程空闲余量读取；饱和时表格暂停；适配器速度仅 4 MHz（推荐）/8 MHz。
- **12 MHz 选项移除与严格优先波形**：适配器速度仅保留 4 MHz（推荐）/8 MHz；采样优先保证波形，饱和时表格只在采样空闲余量刷新（不强制插入表格读取）；采样子进程提升为 High 优先级。8 kHz 请求实机复测 p50≈0.265 ms、p99≈0.462 ms、≥3 ms=0。
- **消除周期性 3 ms 采样间隔与长期偶发尖峰**：原生 J-Link 快路径改为独立子进程轮询（本机 TCP 传帧 + 高精度时间戳），隔离 GUI 重绘/Python GIL；子进程关闭 GC 并提高优先级，5 Hz 表格读取也迁入子进程并用空闲余量执行。完整应用 3.5 s 实测 ≥3 ms 间隔 0 次（p99≈0.63 ms）；所有档位按固定时间网格推进，低速多变量（如 16/64 路 200/500 Hz）可达目标周期。
- **采样实际频率透明化**：顶部采样区显示“实际 Hz / 目标 Hz”；SWD 轮询达不到 8 kHz 等目标时以橙色提示实际降速结果，并在 CSV 中保留真实采样时间戳。原生 J-Link 已改走 `JLINKARM_ReadMem` 快路径并改用高精度时间戳（单变量 4B @4 MHz 旧固件实测约 3.8 kHz；4 路连续目标 1/2 kHz 约 975/1957 Hz）。
- **可选固件 RAM 环形缓冲 8 kHz 模式**：提供 `firmware/mcu_hs_capture.h/.c` 通用接口；固件集成后在采样区勾选“高速缓存”，工具批量读取环形缓冲并按固件采样率输出确定性 0.125 ms 采样点（最多 4 路，未集成时回退 SWD 轮询）。
- **采样节拍稳定与表格解耦**：自适应周期改为中位数成本 + 迟滞控制，不再长时间降到 143 Hz 或频繁在 1–3 ms 间抖动；5 Hz 表格读取增加每周期预算上限（额外 1024 B / 8 命令），大结构体展开时波形采样间隔更稳定。
- **CSV 导出容错**：历史数据库损坏（`database disk image is malformed`）、被占用或缺少表时不再弹出一串英文并中止，改为中文说明并回退到仅导出当前内存数据；历史正常时仍合并 SQLite 历史与内存数据。
- **V2.5.8 内容**：C++/STL 容器与智能指针运行期展开、`vector<bool>`、RTTI 动态类型、ELF/AXF 符号/DWARF5 `addrx`/函数行表/诊断、烧录提速与降速回退、烧录后复位选项、5 Hz 表格刷新、异步 CSV 导出、登录/主窗口布局与右键菜单修复、实物烧录与性能测试报告等，详见 [V2.5.9 发布说明](docs/releases/RELEASE_NOTES_V2.5.9.md)。
- 数据库结构未变化，V2.5.8 及更早版本保存的配置数据库可直接使用。

完整版本变化见 [V2.5.9 发布说明](docs/releases/RELEASE_NOTES_V2.5.9.md)和[更新记录](docs/releases/CHANGELOG.md)。

## 下载与版本选择

[MCU Live Watch Studio V2.5.9 Release](https://github.com/1772631792/McuStdio/releases/tag/v2.5.9) 提供以下附件：

| 附件 | 适合谁 | 是否包含 OpenOCD | 使用方式 |
| --- | --- | --- | --- |
| [Mcu_Studio.exe](https://github.com/1772631792/McuStdio/releases/download/v2.5.9/Mcu_Studio.exe) | 已安装 SEGGER J-Link Software，或希望自行配置 OpenOCD 的用户 | 否 | 下载后直接运行 |
| [Mcu_Studio_Portable_v2.5.9.zip](https://github.com/1772631792/McuStdio/releases/download/v2.5.9/Mcu_Studio_Portable_v2.5.9.zip) | 希望解压即用，或使用 ST-Link、CMSIS-DAP/DAPLink 的用户 | 是 | 完整解压后运行目录中的 EXE |
| [OpenOCD.zip](https://github.com/1772631792/McuStdio/releases/download/v2.5.9/OpenOCD.zip) | 给单文件版补充 OpenOCD 运行环境（已包含 scatter 补丁） | 仅 OpenOCD | 放到单文件版旁边解压 |
| [SHA256SUMS.txt](https://github.com/1772631792/McuStdio/releases/download/v2.5.9/SHA256SUMS.txt) | 校验下载文件完整性 | — | 用 `Get-FileHash` 对比校验值 |

### 便携版怎么用

1. 下载 `Mcu_Studio_Portable_v2.5.9.zip`。
2. 完整解压到一个可写目录，不要只从压缩包中单独拖出 EXE。
3. 运行 `Mcu_Studio/Mcu_Studio.exe`。
4. 如需桌面图标，双击同目录的 `Create_Desktop_Shortcut.cmd`，它会创建名为 `Mcu_Studio` 的快捷方式。

便携版已经包含：

```text
Mcu_Studio/
├─ Mcu_Studio.exe
├─ Create_Desktop_Shortcut.cmd
├─ portable-mode.flag
├─ data/                         # 数据库和本地配置
└─ runtime/OpenOCD/              # 完整 OpenOCD 运行环境与 cfg
```

快捷方式只指向解压目录中的程序，不会复制或移动 EXE。以后移动整个便携目录后，需要重新运行脚本生成快捷方式。

### 单文件版怎么用

1. 下载 `Mcu_Studio.exe`，放到一个可写目录后运行。
2. 使用 **J-Link 原生模式**时，电脑需要安装与程序位数匹配的 SEGGER J-Link Software；在启动页选择 J-Link 安装目录或点击“扫描电脑”。
3. 使用 **OpenOCD 模式**时，可以下载独立的 `OpenOCD.zip`，放到 `Mcu_Studio.exe` 同级并解压，形成下面的结构：

```text
工作目录/
├─ Mcu_Studio.exe
└─ OpenOCD/
   ├─ bin/openocd.exe
   └─ share/openocd/scripts/
```

软件会自动识别同级的 `OpenOCD/bin/openocd.exe`；也可以在启动页手动浏览到其他 OpenOCD。

### 三个附件之间的关系

- 只使用 SEGGER J-Link：下载 `Mcu_Studio.exe` 即可，但电脑需要安装 SEGGER 官方驱动和 DLL。
- 使用 ST-Link 或 CMSIS-DAP：优先下载便携版，它已经带好 OpenOCD。
- 已经下载单文件版但之后需要 OpenOCD：再下载 `OpenOCD.zip` 并解压到 EXE 旁边。
- 便携版已经包含 OpenOCD，不需要再下载 `OpenOCD.zip`。

## 五分钟开始使用

### 1. 准备固件

选择与 MCU 当前固件匹配的 `.elf` 或 `.axf` 文件。固件编译时必须保留调试信息，例如 GCC 工程使用 `-g`；如果文件被完全剥离，软件只能看到有限符号，无法正确解析结构体与类型。

### 2. 选择调试后端

- SEGGER J-Link 探针优先选择“J-Link 原生驱动”。
- ST-Link、CMSIS-DAP/DAPLink 或需要自定义 cfg 时选择“OpenOCD”。
- 配置页不会立即占用探针，点击“连接并进入工作站”后才开始后台连接。

### 3. 添加变量

进入工作站后，可以使用顶部输入框添加变量，也可以打开 ELF 变量浏览器：

- 按源文件筛选全局变量和文件内 `static` 变量。
- 搜索变量、结构体、数组和枚举。
- 右键选择添加到主调试窗口、调试窗口 2 或调试窗口 3。

### 4. 观察波形和在线调参

- 在变量上右键，将标量绑定到 CH1、CH2 或 CH3。
- 每个 CH 可以同时显示多条变量曲线。
- 在数值变量上右键打开滑动调节，修改参数后立即观察波形变化。
- 使用暂停、适配、两点测量或 FFT 分析当前数据。

### 5. 保存数据

在波形或变量菜单中导出 CSV。导出会合并 SQLite 中的历史数据和当前内存中尚未落盘的最新高速数据。

## 功能说明

### ELF/AXF 变量浏览器

![ELF 变量浏览器](assets/screenshots/elf-variable-browser.png)

- 解析 ELF/AXF 符号表和 DWARF，支持全局变量、文件内 `static`、结构体、数组和枚举。
- 源文件筛选和变量搜索都支持模糊匹配；“全部文件”优先显示最近使用的变量。
- 结构体与数组按需展开，大型固件单次最多渲染 2000 个结果，避免一次创建过多界面项。
- 添加变量后浏览器保持打开，可以连续加入多个变量。
- 支持按变量名或物理地址添加监视项。
- 磁盘上的 ELF/AXF 变化后先标记为“待烧录”，不会在 MCU 仍运行旧固件时提前替换地址映射。
- 烧录成功后按变量名同步新地址、类型和成员偏移；已经不存在的变量会从监视、滑条和波形绑定中移除。

### 三个可拆分调试窗口

- 固定提供三个逻辑调试窗口，分别保存变量和界面状态。
- 调试页可以拖出成为悬浮窗口，关闭悬浮窗口后按原顺序回到主界面。
- 顶层变量可以在主窗口和悬浮窗口之间拖放。
- 结构体成员可以拖到其他调试窗口，成为独立顶层调试项，同时保留原结构中的成员显示。
- 双击普通数值可直接写回 MCU；右键可绑定波形、导出数据或打开滑动调节。
- 大量变量只按当前可见区域刷新；折叠结构体后不读取隐藏成员，展开后再按轮询批次读取。

### 多变量滑动调参

- 多个变量可以同时展开整行宽滑动条，每个变量的范围、步进和写入方式互相独立。
- 支持拖动滑块、点击滑轨、键盘左右方向键和减号/加号按钮。
- 方向键与减号/加号支持长按连续调节，到达当前边界时自动扩展范围。
- 默认在松开滑块后写入；也可以启用拖动实时写入。
- 实时写入按约 100 ms 合并同一变量的请求，只保留最新待写值，避免拖动时堆积大量旧命令。
- MCU 回读不会覆盖正在进行的滑动手势。
- 滑条设置按项目配置和调试窗口保存，重新打开后自动恢复。

### 多变量实时波形

![双图与波形右键菜单](assets/screenshots/waveform-context-menu.png)

- CH1、CH2、CH3 是三个显示分组，每个 CH 都可以绑定多条变量曲线。
- 同一变量出现在多个调试窗口或多个 CH 时，底层只采样一次，再分发到不同视图。
- 支持单图、双图和三图布局，以及 300、500、1000、2000、4000、8000 Hz 和自定义采样频率。
- 曲线自动分配高辨识度颜色，也可以逐条修改颜色、线型（实线/虚线/点线）并保存。
- 每个视图带紧凑图例，自动适配时会把图例移动到曲线较少的角落。
- 长时间运行使用有上限的历史缓存和峰值保留降采样，限制绘图点数的同时保留尖峰。
- 暂停/继续统一使用空格键或“暂停/继续”按钮；暂停后可通过鼠标光标查看该时刻读数，单击波形不会改变暂停状态（测量模式下单击仍为选点）。
- 滚轮以鼠标位置为中心缩放，绘图区缩放两轴、底部坐标区只缩放时间轴、左侧坐标区只缩放纵轴；左键拖动平移，中键拖动只平移时间轴，轻微抖动和纯水平拖动不会关闭自动 Y。
- 波形底部新增时间轴总览条：拖动高亮窗口平移时间范围，拖动两端把手调整范围；**双击总览条任意位置立即跟随最新数据**（保持当前时间跨度，不改变暂停状态）；右键“时间窗口”仍可选 5/10/30/60 秒或全部历史。
- `Ctrl+Z`（或右键“撤销上一视图”）撤销最近的平移、缩放、时间范围、适配等操作，最多 20 步；连续滚轮/拖动合并为一步，切换冻结/归一化/清空历史会清空撤销记录。
- 纵轴适配支持四态：单次居中留白、单次全屏适配、自动居中留白、自动全屏适配（右键波形→纵轴适配切换）；按当前可见曲线计算、不改时间窗；顶部状态标签显示 跟随/历史/冻结 与当前纵轴模式。
- “归一化”开关将各曲线按当前可见范围映射到 0~1 便于比较量级；右键变量可改波形显示进制（DEC/HEX/BIN）、临时增益（如 ×2、−0.1 步进）和线型，只影响波形显示/读数，不修改原始采样、测量统计和 CSV 导出。冻结或暂停查看期间仍可拖动、缩放、适配和切换视图，状态会保留并继续查询历史数据。

### FFT、谐波和 THD

每个波形视图都能独立切换为频域分析，其他 CH 可以继续显示时域波形。

- 显示实际采样率、FFT 点数、频率分辨率、基波频率和幅值。
- 标记整数次谐波，显示各次谐波相对基波百分比和 THD。
- 纵轴支持相对基波百分比、线性幅值和 dBc。
- 支持 Hann、Flat Top、Hamming、Blackman 和矩形窗，并按窗函数相干增益校正幅值。
- 支持自动或固定 FFT 点数、去直流、最高显示频率、基波搜索范围、谐波次数和峰值搜索宽度。
- 采样时间存在轻微抖动时，会先按时间戳重采样为等间隔序列。
- 暂停后鼠标可吸附频谱点，显示 H1/H2 等标记、频率、相对百分比和线性幅值。

> FFT 适合近似稳态信号。采样率应高于目标最高频率的两倍，并保留足够长的采样时间。

### 冻结回看、光标和两点测量

![两点差值测量](assets/screenshots/waveform-measurement.png)

- 空格键全局暂停或继续波形，不会误触当前获得焦点的按钮。
- 空格键仍是唯一的波形暂停/继续快捷键（或点击暂停按钮）；在任意波形视图双击会恢复实时、跟随最新曲线并适配纵轴范围。
- 冻结后十字光标和数据标签吸附最近的真实采样点。
- 点击“测量”只进入两点测量模式，不会自动暂停波形；需要静止选点时按空格暂停（也可实时直接点击）。依次点击曲线上的两个点，两处会显示彩色圆点标记，两点之间显示测量连线，底部给出时间差 `Δt` 和数值差 `ΔY`。
- 测量结果固定在底部状态栏，不遮挡曲线。
- 波形右键可打开非模态“测量分析”面板，顶部两个选项卡：默认“区间测量”用宽表列出所有通道勾选显示的变量（每行一个变量，标注所属 CH，按曲线颜色区分），方便横向对比均值、标准差、方差、最小/最大值、峰峰值、首/末值；“阶跃响应”页可按自定义设定初值/终值计算上升时间、延迟时间、峰值时间、超调量、调节时间、稳态误差。切换测量点或通道勾选时自动重算；两个测量点始终按时间左→右排序，面板打开时仍可继续在波形上选点。

![测量分析面板（区间统计与阶跃响应）](assets/screenshots/v2-measurement-step.png)

![测量分析面板（全部变量区间统计）](assets/screenshots/v2-measurement-stats.png)
- 暂停后仍可切换时域/频域、修改 FFT 参数和检查当前缓存。

![冻结后的光标读数](assets/screenshots/waveform-cursor.png)

### 历史记录与 CSV

- 高频原始波形保存在内存，用于当前视图和即时分析。
- 后台线程把每个变量最高约 200 Hz 的长期历史批量写入 SQLite，不会逐点阻塞界面。
- 历史总量自动限制在约 100 万行，避免数据库无限增长。
- CSV 导出会合并数据库历史和内存中的最新尾部，并按时间去重。
- 多个绑定变量可以一次合并导出到一个 CSV：第一列是 `time_ms`，之后每列对应一个变量，按时间戳对齐，缺失值留空。
- 波形/变量树右键“清空历史采样数据…”会删除当前配置档数据库中的波形/采样历史，同时清空当前屏幕与内存中已采样的波形并重置时间基准；删除与数据库压缩在后台线程执行，界面不会卡顿。清空后相当于重新开始记录：时间从 0 重新计数，后续采样继续保存，多变量合并导出仍按时间戳对齐，不会出现某列有值、某列为空或列错位。配置档、变量绑定、滑条设置和调试连接保留；V2.5.5 及更早版本保存的配置数据库结构不变，可直接沿用。
- 正常关闭数据库后会清理 SQLite WAL/SHM 边车文件，持久状态保持为一个主数据库。

### 工作区自动恢复

软件会保存并恢复：

- ELF/AXF 路径、调试后端、探针与 cfg；
- 三个调试窗口中的变量、结构体成员和滑动条参数；
- 每个 CH 的变量绑定、曲线颜色和时域/频域设置；
- 单图/双图/三图布局与分割比例；
- 采样频率、当前调试页、悬浮窗口和主窗口尺寸；
- ELF 浏览器最近使用排序与长期采样历史。

### 后台任务

低速变量读取、高速采样、变量写入、ELF/AXF 解析、烧录、重连、历史保存和调试工具扫描都在后台执行。J-Link 会合并连续地址读取，但不会跨越地址空洞。OpenOCD 高速采样会合并 TCL 请求，并在地址范围安全时使用块读取。

## 调试后端与探针

| 后端 | 支持的探针 | 特点 |
| --- | --- | --- |
| J-Link 原生 | SEGGER J-Link | 使用 SEGGER 官方 DLL，Windows 下兼容性和速度优先 |
| OpenOCD | ST-Link | 使用对应 adapter/interface 与 target cfg |
| OpenOCD | CMSIS-DAP / DAPLink | 使用 CMSIS-DAP adapter cfg |
| OpenOCD | J-Link adapter | 依赖 libusb，与 SEGGER 官方驱动不是同一链路 |

两种后端都支持变量读取、写值、波形、ELF/AXF 烧录、校验、复位和连接恢复。OpenOCD 可以选择内置配置，也可以浏览自定义 adapter/interface 和 target cfg；软件会自动把 cfg 所在目录加入脚本搜索路径。

### 调试工具发现

- 启动配置页只加载已保存路径和随程序提供的 OpenOCD，不会自动扫描整个磁盘。
- 点击“扫描电脑”后先检查 PATH、注册表、各本地固定盘（含 D 盘等非系统盘）的常见 SEGGER/OpenOCD 位置，再在后台遍历全部固定盘。
- 全盘扫描会先在每个盘的浅层常见目录找一遍，再深度遍历，避免系统盘扫描耗时导致其他盘还没扫到就结束。
- 扫描在后台进行，不遍历网络磁盘、回收站和明显的依赖/系统目录（如 AppData、临时目录）。
- 找到的 `openocd.exe` 和匹配当前程序位数的 J-Link DLL 会加入可编辑下拉框并保存。

> Windows 使用 SEGGER J-Link 时，优先选择 J-Link 原生模式。遇到 `LIBUSB_ERROR_NOT_SUPPORTED` 不要随意替换 SEGGER 官方 USB 驱动。

## 数据保存与多项目配置

![MCU Live Watch Studio 多项目配置启动页](assets/screenshots/project-config-profiles.png)

一个 `live_watch_history.db` 可以保存多套互相隔离的项目配置，不需要为每个工程复制数据库：

- 固定的“主配置”始终存在且不能删除。
- 使用 `+` 创建新配置，使用 `×` 删除当前非主配置。
- 切换配置会恢复各自的 ELF/AXF、后端、监视变量、波形、滑动条、布局和历史。
- “清空配置”保留配置名称，但删除该配置保存的 UI 状态、后端设置、变量、波形绑定和历史采样。
- 清空后，旧历史不再参与 CSV 导出；已经导出到磁盘的 CSV 文件不会被删除。

### 数据库保存位置

| 运行方式 | 默认数据库位置 |
| --- | --- |
| 便携目录版 | `Mcu_Studio/data/live_watch_history.db` |
| 单文件版，EXE 同级已有数据库 | 继续使用 EXE 同级的 `live_watch_history.db` |
| 单文件版，全新安装 | `%LOCALAPPDATA%\McuStudio\live_watch_history.db` |
| 源码运行 | 项目启动目录 |

也可以通过环境变量 `MCU_STUDIO_DATA_DIR` 指定数据目录。

## 连接、烧录与退出安全

### 探针占用和手动重连

- 运行中检测到 J-Link/OpenOCD 被其他下载或调试程序占用，或连接丢失时，软件会停止采样和写值并释放当前后端。
- 不会自动循环重连或不断抢回探针；关闭外部程序后点击“重连”即可。
- 手动重连成功后先重新解析当前路径上的最新 ELF/AXF，再恢复采样。
- 配置页不会占用探针，只有进入工作站后才启动后端。

### ELF/AXF 烧录

- J-Link 和 OpenOCD 烧录都在后台执行，提供进度、校验和结果提示。
- 烧录期间会暂停变量读写，成功后再同步新 ELF/AXF 地址并恢复调试后端。
- 如果磁盘固件已重新编译但尚未烧录，软件继续使用旧映射监视正在运行的旧固件，避免提前使用错误地址。

### 返回配置和关闭程序

- “返回配置”采用正常释放流程：停止采样和写入、等待受管线程、关闭 TCL socket、终止本软件启动的 OpenOCD，并释放 J-Link。
- 返回配置不会主动发送 `reset`、`halt` 或 `program`。
- 标题栏 X 是紧急退出路径：不写数据库、不等待任何线程，先停止采样、关闭 TCL socket、终止本软件启动的 OpenOCD，并在后台线程最多 350 ms 内尝试关闭 J-Link，然后结束进程；DLL 卡住或探针被其他程序占用时也不会阻塞退出，由 Windows 回收剩余句柄。
- OpenOCD target cfg 的初始化事件仍可能在重新连接时复位目标，这是 cfg 和探针行为，不属于窗口关闭操作。

> 电机、功率设备和其他不能随意复位或写错参数的系统，必须先断开执行机构并在安全环境验证。在线写值会直接修改 MCU RAM，使用前应确认变量类型、范围和固件状态。

## 配合现有开发工具使用

软件不负责代码编辑、编译和源码单步调试。建议这样分工：

- 使用原有 IDE 完成编辑、编译、断点、单步、调用栈和复杂故障定位。
- 使用 MCU Live Watch Studio 做运行中的连续变量观察、在线参数整定、波形/FFT、CSV 留存和现场复测。
- 工程不需要迁移，也不需要增加专用通信协议；只需提供匹配固件的 ELF/AXF 和可访问目标的探针。

## AI 接入教程（HTTP + MCP）

开启后，其他 AI（Claude Desktop、Cursor、Codex、脚本或 curl）可以直接操作正在运行的工作站，与本机界面共享同一份变量、波形和数据库，无需额外的串口或插件。

![登录页 AI 接入开关](assets/screenshots/v2-ai-bridge-login.png)

### 第 1 步：在登录页勾选开关

1. 启动程序，在登录/配置页找到 **AI 接入** 下的复选框 **“开启 AI 接入（本机 HTTP + MCP，自动选端口）”**；
2. 勾选后照常点击“连接并进入工作站”。该状态按配置档保存到配置表（`ai_bridge_enabled`），下次打开自动生效；
3. 进入工作站后程序自动在 `127.0.0.1` 上启动控制接口：
   - 默认端口 `8765`，被占用时自动尝试 `8766–8784`，仍占用则使用系统空闲端口；
   - 实际端口、访问令牌（token）、进程号写入当前用户实例注册表 `%LOCALAPPDATA%\McuStudio\agent-bridges\<pid>.json`，并兼容写入旧版 `%TEMP%\mcu_studio_bridge.json`；
   - 退出或“返回配置”时自动停止接口并删除本进程的注册表与发现文件。

### 第 2 步：一键配置 MCP 客户端（推荐）

1. 点击登录页的 **“MCP 客户端配置…”**（或进入工作站后点击顶部 **“AI 接入”**）；
2. 在窗口中点击对应客户端的 **写入/更新**，或点击 **复制配置** 粘贴到任意 MCP 客户端：
   - CodeBuddy、Cursor、Claude Desktop、Claude Code、VS Code (Copilot)、Codex、WorkBuddy；
   - 写入只合并 `mcu-studio` 条目，保留其他服务器和设置；不覆盖项目文件；
   - 客户端配置中不保存端口和令牌，程序重启后无需重配；
   - 打包版自动写入 `Mcu_Studio.exe --mcp`（不依赖系统 Python）；源码运行写入 `python <仓库>/mcp/server.py`；
3. 点击 **“检测 MCP 连通性”** 可验证 `initialize` 与 `tools/list` 握手。

登录页也提供 **“复制 MCP 配置”** 快捷按钮，复制通用 `mcpServers` JSON 片段。

### 第 3 步：选择接入方式

**方式 A：命令行客户端（推荐，自动读取实例注册表和令牌）**

```powershell
python .\mcp\cli.py status
python .\mcp\cli.py variables
python .\mcp\cli.py values --names g_cnt_val,g_cnt
python .\mcp\cli.py samples --names g_cnt_val --since-ms 1000 --until-ms 5000
python .\mcp\cli.py config list        # 查看各客户端配置状态/路径
python .\mcp\cli.py config check       # 检测 MCP 握手
```

**方式 B：HTTP 直接调用（PowerShell，兼容旧版发现文件）**

```powershell
$info = Get-Content (Join-Path $env:TEMP "mcu_studio_bridge.json") | ConvertFrom-Json
$headers = @{ "X-MCU-Token" = $info.token }

Invoke-RestMethod -Headers $headers "$($info.url)/status"
Invoke-RestMethod -Headers $headers "$($info.url)/values?names=g_cnt_val"
Invoke-RestMethod -Method Post -Headers $headers -ContentType "application/json" `
  -Body '{"name":"g_cnt_val","value":1.25}' "$($info.url)/write"
```

**方式 C：MCP 服务器（Claude Desktop / Cursor / CodeBuddy 等直接作为工具调用）**

在 MCP 客户端配置中加入（打包版；源码见 [MCP 说明](mcp/README.md)）：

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

协议为 stdio JSON-RPC，共 20 个工具：`mcu_status`、`mcu_list_variables`、`mcu_read_values`、`mcu_read_samples`、`mcu_write_variable`、`mcu_write_memory`、`mcu_read_memory`、`mcu_add_watch`、`mcu_bind_channel`、`mcu_unbind_channel`、`mcu_start_sampling`、`mcu_stop_sampling`、`mcu_set_sample_rate`、`mcu_connect`、`mcu_disconnect`、`mcu_flash`、`mcu_reset`、`mcu_export_csv`、`mcu_clear_history`、`mcu_close_app`。MCP 进程每次调用都会重新读取实例注册表/发现文件，程序重启或端口变化后无需重启 MCP；读工具带 `readOnlyHint`，写值/烧录/复位/清空/关闭带 `destructiveHint`，长调用每 5 秒发送进度通知。

### 第 4 步：常用操作示例

| 想做什么 | 命令行 | HTTP 端点 |
| --- | --- | --- |
| 查看状态、通道和最新值 | `python mcp\cli.py status` | `GET /status` |
| 读取变量最新值 | `values --names a,b` | `GET /values?names=a,b` |
| 读取采样表（可限时间/行数） | `samples --names a --since-ms 0 --limit 20000` | `GET /samples?names=a&since_ms=&until_ms=&limit=` |
| 写入调试值 | `write g_cnt_val 1.25` | `POST /write` |
| 按地址读写内存 | `memory-read 0x20000000 16`、`memory-write ...` | `POST /memory/read`、`POST /memory/write` |
| 添加监视变量/绑定通道 | `watch g_cnt_val`、`bind g_cnt_val 1` | `POST /watch`、`POST /channel/bind` |
| 启动/停止采样、调频率 | `sampling-start`、`sampling-stop`、`rate 1000` | `POST /sampling/*` |
| 连接/断开调试后端 | `connect`、`disconnect` | `POST /session/*` |
| 烧录固件 | `flash D:\app\build\app.elf` | `POST /flash` |
| 复位运行并重连 | `reset` | `POST /reset` |
| 合并导出多变量 CSV（可按时间范围） | `export-csv --all --path D:\data\run.csv` | `POST /export/csv` |
| 清空历史采样数据（后台执行） | `clear-history` | `POST /history/clear` |
| 关闭程序 | `close` | `POST /app/close` |

一次典型的 AI 调试流程：

```powershell
python .\mcp\cli.py status                         # 确认后端已连接
python .\mcp\cli.py values --names g_cnt_val       # 读取当前值
python .\mcp\cli.py write g_cnt_val 1.25           # 写入测试值
python .\mcp\cli.py samples --names g_cnt_val --since-ms 0
python .\mcp\cli.py export-csv --all --path D:\data\step_test.csv
```

### 第 5 步：权限与注意事项

- **只需登录页的“开启 AI 接入”一个开关**；勾选后 **AI 拥有与本软件完全相同的权限**，不设操作限制：可写值、烧录、复位、清空历史、关闭程序；MCP 工具注解仅用于提示读取/破坏性操作；
- 接口只绑定 `127.0.0.1`，所有请求必须携带 `X-MCU-Token`（或 `?token=` / `Authorization: Bearer`），令牌来自实例注册表/发现文件，其他机器无法访问；
- 未勾选时零监听；可以在不同配置档分别控制；
- 同时运行多个窗口时，设置环境变量 `MCU_BRIDGE_INSTANCE=<pid 或配置档 ID>` 指定要操作的实例；
- 需要改变界面/硬件的操作经 GUI 线程执行；`/samples`、`/export/csv`、`/history/clear` 的数据库查询/合并/压缩在后台线程完成，不占 GUI 线程；超时后尚未开始的 GUI 任务会被取消，不会迟到执行；
- 长时间高压保护：`/samples` 默认最新 20000 行（`limit` 最大 100000）、`/export/csv` 最多 100000 行 / 32 变量、HTTP/MCP/GUI 队列与后台重任务均有并发上限（超限返回明确繁忙/超限错误），具体见文档；
- 全部端点、请求/响应格式、MCP 工具 schema 见 [AI 接入文档](docs/8-AI接入与MCP.md)。

## 源码运行、校验与打包

### 从源码运行

需要 Python 3.10 或更高版本：

```powershell
python -m pip install PyQt6 pyqtgraph numpy pyelftools pylink-square
python .\main.py
```

源码仓库中的 OpenOCD 默认位于：

```text
runtime/OpenOCD/bin/openocd.exe
```

### 无硬件回归校验

```powershell
python .\tools\validate_project.py
```

校验不连接探针、不读写 MCU，覆盖 500 组用户与组件组合、PyQt6 单一绑定检查、数据库迁移、线程退出、后端协议、FFT、滑动调节、打包入口和 Git 空白错误。详细维度见[回归测试矩阵](docs/4-回归测试矩阵.md)。

### 构建单文件版

```powershell
python -m pip install pyinstaller
python .\build.py
```

输出：`dist/Mcu_Studio.exe`。构建完成后会检查是否混入第二套 Qt，并执行打包程序启动自检。

### 构建内置 OpenOCD 的便携版

```powershell
python .\build_portable.py
```

输出：`dist/Mcu_Studio/`。该目录包含程序运行库、`runtime/OpenOCD`、`data`、便携标记和桌面快捷方式脚本，发布时必须整体打包。

### 上传 GitHub Release

推荐使用根目录的 `release.py`（直接调用 GitHub API 上传 `dist/` 产物并生成/更新 `SHA256SUMS.txt`）：

```powershell
python .\release.py --dry-run   # 检查令牌、产物与连通性
python .\release.py             # 创建/更新 v2.5.9 Release 并上传附件
```

旧的可视化上传工具仍然可用：

```powershell
python .\tools\upload_github_release.py
```

两者都会从 `origin` 自动识别仓库；同名附件默认替换，凭据优先读取 `GH_TOKEN`、`GITHUB_TOKEN` 或 Git Credential Manager，不会把 Token 写入仓库。

## 项目结构与文档

```text
McuStdio/
├─ main.py                       # 应用入口
├─ build.py                      # 单文件版构建入口
├─ build_portable.py             # 内置 OpenOCD 的便携版构建入口
├─ release.py                    # 一键创建/更新 GitHub Release 并上传产物
├─ mcu_studio/                   # 程序实现
│  ├─ core.py                    # ELF/DWARF、数据库、配置、探针发现
│  ├─ workers.py                 # 全部后台线程
│  ├─ spectrum.py                # FFT 计算
│  ├─ ai_bridge.py               # 本机 HTTP 控制接口（AI 接入）
│  ├─ ui.py                      # UI 门面（re-export）
│  └─ ui_parts/                  # UI 实现：主题、控件、对话框、窗口 Mixin
├─ assets/                       # 图标与 README 截图
├─ mcp/                          # 全部 MCP/Agent 接入代码（服务器、工具、客户端配置、CLI、测试）
├─ runtime/OpenOCD/              # 内置 OpenOCD 与 cfg
├─ tools/                        # 无硬件校验、回归矩阵与 Release 上传工具
└─ docs/                          # 文档目录：README.md 索引、1–9 专题、releases/ 版本记录
```

- [精简文档目录](docs/README.md)
- [连接与后端](docs/1-连接与后端.md)
- [变量监视与波形](docs/2-变量监视与波形.md)
- [构建与发布](docs/3-构建与发布.md)
- [回归测试矩阵](docs/4-回归测试矩阵.md)
- [采样毛刺问题分析与修复](docs/5-采样毛刺问题分析与修复.md)
- [AI 协作入口](docs/6-AI协作入口.md)
- [AI 代码地图](docs/7-AI代码地图.md)
- [AI 接入（HTTP + MCP）](docs/8-AI接入与MCP.md)
- [UI 功能与调试性能测试报告](docs/10-UI功能与调试性能测试报告.md)
- [固件高速缓存采集接口](firmware/README.md)
- [MCP 目录与手动接入说明](mcp/README.md)
- [V2.5.9 发布说明](docs/releases/RELEASE_NOTES_V2.5.9.md)
- [V2.5.8 发布说明](docs/releases/RELEASE_NOTES_V2.5.8.md)
- [V2.5.7 发布说明](docs/releases/RELEASE_NOTES_V2.5.7.md)
- [V2.5.6 发布说明](docs/releases/RELEASE_NOTES_V2.5.6.md)
- [更新记录](docs/releases/CHANGELOG.md)
- [版本更新规范](docs/9-版本更新规范.md)

第三方运行库和工具保留各自许可证。
