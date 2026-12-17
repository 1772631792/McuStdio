# MCU Live Watch Studio 精简文档

产品能力、快速开始、界面截图、数据库和常见使用方法已经集中在仓库根目录 [Readme.md](../Readme.md)，此处只保留不适合继续堆入 README 的专题内容：

- [连接与后端](02-连接与后端.md)：J-Link、OpenOCD、探针和自定义 cfg。
- [变量监视与波形](03-变量监视与波形.md)：ELF/AXF、结构体、在线调节、波形、FFT 与 CSV。
- [构建与发布](06-构建与发布.md)：依赖、校验、单文件版和内置 OpenOCD 便携版。
- [回归测试矩阵](09-回归测试矩阵.md)：500 组自动组合场景和无硬件验证范围。
- [AI 代码地图](AI_ARCHITECTURE.md)：模块分层、Mixin 组合、线程模型、数据流与改动约束，供 AI 协作者快速定位代码。
- [AI 接入（HTTP + MCP）](AI_BRIDGE.md)：配置页开关、本机 HTTP API、命令行客户端、MCP 服务器与权限说明。
- [更新记录](releases/CHANGELOG.md)：各版本的简要变更。
- [V2.5.6 发布说明](releases/RELEASE_NOTES_V2.5.6.md)：当前版本附件、校验值和重点更新。

旧版发布说明及重复的快速开始、数据库、故障排查、项目结构文档已从当前分支移除；需要追溯时请查看 Git 历史，避免误用过期内容。
