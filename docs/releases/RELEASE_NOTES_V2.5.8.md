# MCU Live Watch Studio V2.5.8

V2.5.8 增强 C++ 对象调试能力，支持继承成员、位域、`std::array`、`std::vector` 运行期展开和多层指针链；烧录流程新增自动提速与失败降速回退。数据库结构未变化，V2.5.7 及更早版本保存的配置数据库可直接使用。

## 主要更新

- **登录页“烧录配置”独立分区**：烧录相关设置归入独立 sectionTitle 分区（含“烧录后复位并运行 MCU”开关）；不使用滚动条，紧凑行距并按内容自适应窗口尺寸，所有行完整显示、文字不重叠。
- **启动窗口与工作区布局**：登录窗口按屏幕比例水平居中、偏上约 6% 显示；主窗口保存最大化状态，接近全屏的历史尺寸或最大化状态自动最大化，否则限制在可用屏幕内；分隔条尺寸按当前窗口宽度/高度缩放，进入工作站不再出现比例怪异、需要手动放大的情况。
- **J-Link 读取优化与烧录复位选项**：原生 J-Link 合并相邻段、跨段合并窗口 128 B、单块 1024 B 并缓存读取计划（实测 16 路分散变量 1 kHz 目标由约 143 Hz 升至约 496 Hz）；登录页新增“烧录后复位并运行 MCU”复选框（默认勾选，`reset_after_flash=1`），取消后 J-Link/OpenOCD 烧录校验完成不复位目标；C++ 支持 `DW_AT_alignment`、匿名 struct/union 成员提升和多继承同名成员区分；AI 接口新增 `/elf/lookup` 函数/行号/诊断查询。
- **5 Hz 表刷新与烧录后恢复修复**：变量表固定约 5 Hz 刷新（0.2 s 对齐调度），波形仍使用独立高速档位；修复烧录或重新提取 ELF 后变量停留在“读取中...”以及内联滑条消失的问题（重建树前释放旧滑条控件、清理上下文并恢复滑条）。
- **ELF 符号表提取回退**：变量列表改为以符号表为权威来源（STT_OBJECT + 本地可写 STT_NOTYPE 数据符号），DWARF 仅用于补类型；支持编译器改名后的 static/static volatile 变量（`name.4`、`_ZL...`）、DWARF 位置缺失时按地址/名称匹配、无 DWARF 时按符号大小推断基础类型，解决 `static volatile` 时有时无/漏提取。
- **C++ / STL 类型解析增强**：支持 C++ `class`、基类继承成员、引用类型、位域、`std::array`（按 `T[N]` 下标展开）、`std::tuple/pair/optional/variant` 以及 `std::string`、`std::vector`（含 `vector<bool>`）、`std::vector/list/map/set/multimap/multiset/unordered_*/deque`、`unique_ptr/shared_ptr/weak_ptr` 的 DWARF 布局识别；位域按位宽/位偏移解码显示（只读）。
- **多态对象 RTTI 动态类型**：解析 ELF 符号表中的 typeinfo 与 DWARF 类类型，运行期从虚表指针读取 RTTI，将基类指针/智能指针自动解析为实际派生类并显示其字段，识别失败自动回退静态类型；为基础 libc++ `std::vector` 增加 `__begin_/__end_` 布局识别。
- **运行期容器/对象展开与性能优化**：STL 容器与智能指针右键只读展开，由采样 worker 在后台限时按预算扫描运行期布局（vector/string 描述符、list 链表、map/set 红黑树中序遍历、unordered 哈希链、deque 块、optional/variant 活动值、智能指针目标）；布局结果按描述符签名缓存，未变化时只做头部快速校验、不重复遍历；子成员值继续走现有批量/预算/截止时间读取，并支持容器内嵌套结构体、动态子对象继续展开；带循环引用/越界/行数/超时保护。
- **多层指针只读展开**：在原有单层指针展开基础上继续展开指向指针的成员，支持 `ptr->next->next` 这类链式/链表结构；每一层保留描述符复验，父指针变化时丢弃过期目标数据并自动重试，避免读到错地址或撕裂数据。
- **`std::vector` 只读运行期展开**：变量树右键新增“展开容器内容（只读）”，从对象地址读取 `_M_start` / `_M_finish` 描述符，计算实际元素数量并列出元素及其结构体标量字段（如 `vec[0].speed`）；容器扩容、指针移动或描述符变化时自动复验、丢弃旧值并重建行；同时检查 ELF 可读地址范围并限制显示行数，避免异常描述符拖慢界面。
- **烧录自动提速与降速回退**：
  - OpenOCD 烧录前按探针类型尝试提高适配器时钟：ST-Link 默认尝试 24 MHz、J-Link 15 MHz、CMSIS-DAP/DAPLink 10 MHz；配置页选择过适配器速度时以该速度作为目标。提速前读取 CPUID 校验探针通信，失败自动保持原速度；烧录/校验失败时自动恢复基础速度并重新烧录。
  - J-Link 原生烧录先尝试高速档（默认最高 15 MHz；配置了适配器速度时按配置值，且需高于正常连接速度），失败自动使用正常连接速度重试；识别 J-Link 输出中的自动降速信息并在结果中提示。
- **兼容与安全**：C++ 对象、指针和容器展开均为只读，不改变原有标量写入的可写范围校验与固件指纹确认；旧配置数据库无需迁移。

## 兼容性

- 数据库表结构未变化，V2.5.7 及更早版本的 `live_watch_history.db` 可直接使用。
- 新增能力全部基于现有 ELF/DWARF 调试信息，不需要修改固件或增加镜像变量；缺少调试信息或未实例化模板类型会以“不可用/空容器”等占位状态显示，不影响旧变量。
- STL 运行期布局以 ARM GCC/libstdc++ 常见 C++11 ABI 为准；`std::vector<bool>` 已支持按位展开；多态对象支持基于 Itanium ABI 的 RTTI 动态类型识别（需 ELF 保留 `_ZTI`/typeinfo 符号）；libc++ 仅补充常见 `std::vector` 布局回退，其余 libc++/特殊 ABI 容器仍可能显示不可用占位。
- 烧录提速使用原有的适配器速度配置作为目标/上限；默认档（0）时按探针类型尝试，失败自动降速回退，不会改变实时连接速度。

## 构建状态

- 本轮代码修改已通过无硬件自检与模拟烧录测试；正式发布前需要重新执行 `python build.py`、`python build_portable.py` 生成 V2.5.8 的 `Mcu_Studio.exe`、便携目录和 `Mcu_Studio_Portable_v2.5.8.zip`。
- 已验证：`tools/validate_project.py` 148 项通过、`mcp/tests` 42 项测试通过、`main.py --self-test` 通过；未连接真实调试器/目标板。
- 内置 OpenOCD 运行库与 `runtime/OpenOCD.zip` 沿用 V2.5.7 的 scatter 补丁构建（本版本未再改动）。

## SHA256

- `Mcu_Studio.exe`: `待发布时由 release.py 回填`
- `Mcu_Studio_Portable_v2.5.8.zip`: `待发布时由 release.py 回填`
- `OpenOCD.zip`: `待发布时由 release.py 回填`
