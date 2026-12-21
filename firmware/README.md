# 固件 RAM 环形缓冲高速采集接口（可选）

用于在 V2.5.9 中提供确定性 8 kHz（或更高定时器频率）采样，避免 SWD 轮询
0.5–1 ms 的采样间隔和抖动。未集成此模块的固件继续使用普通 SWD 轮询，
不影响现有功能。

## 接入步骤

1. 将 `mcu_hs_capture.c` 和 `mcu_hs_capture.h` 加入固件工程。
2. 定义一个**非 static、编译器不会优化掉**的全局控制块，变量名必须为
   `mcu_hs_capture`，并且放在 RAM 中：

   ```c
   #include "mcu_hs_capture.h"

   volatile mcu_hs_capture_t mcu_hs_capture __attribute__((used));
   static uint32_t hs_capture_ring[512];  /* 2 KB in RAM */
   ```

3. 启动时初始化（采样率需与后续定时器中断频率一致）：

   ```c
   mcu_hs_capture_init(&mcu_hs_capture, hs_capture_ring,
                       sizeof(hs_capture_ring) / sizeof(hs_capture_ring[0]),
                       2000u);
   ```

4. 在 8 kHz 硬件定时器中断里调用：

   ```c
   void TIMx_IRQHandler(void)
   {
       /* 清除定时器更新中断标志 */
       mcu_hs_capture_isr(&mcu_hs_capture);
   }
   ```

   具体定时器配置按芯片实现（PY32F0/STM32 可用 TIM1/TIM14/TIM16/TIM17 等）。

5. 编译烧录后，工具加载 ELF 会看到 `mcu_hs_capture` 符号，主界面采样区
   出现可勾选的 **“高速缓存”** 按钮。勾选后工具通过 SWD 配置通道地址、
   位宽、环形容量和速率，按固定 `sample_seq / sample_rate_hz` 时间轴读取
   完整采样序列；取消勾选或固件不支持时回退普通 SWD 轮询。

## 约束

- 最多 4 个同步采样通道，每通道只支持 1/2/4 字节的对齐标量（`uint8/16/32`、
  `int8/16/32`、`float`）；位域、结构体成员可先拆成标量变量或使用轮询模式。
- 环形缓冲必须使用 `uint32_t` 数组，32 位对齐。
- **RAM 容量估算（PY32F002A 只有 4 KB SRAM）**：
  - 单通道 `512` 个 `uint32_t` = 2 KB，缓存时长 = 512 / 采样率：
    - 2 kHz（间隔 0.5 ms）→ 256 ms
    - 4 kHz（间隔 0.25 ms）→ 128 ms
    - 8 kHz（间隔 0.125 ms）→ 64 ms
  - 4 通道时每个样本占 4 个字，容量 512 字仅 128 个采样点（2 kHz 为 64 ms），想减少溢出就降通道数/采样率或换更大 RAM 的芯片。示例默认用 512 字 + 2 kHz，适配小 RAM 且时间间隔稳定 0.5 ms。
- 工具会检测环形溢出（`write_seq` 超过容量）并跳过已被覆盖的旧样本，优先
  保证时间轴正确；建议容量至少覆盖 100–200 ms（8 kHz 单通道约 800–1600 槽）。
- 中断里只做变量读取和写环形区，避免浮点运算、阻塞和打印。
