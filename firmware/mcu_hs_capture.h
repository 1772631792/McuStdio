/*
 * MCU Live Watch Studio - optional firmware RAM ring-buffer capture interface.
 *
 * Integrate this module in firmware, place a non-static global named exactly
 * `mcu_hs_capture` of type `mcu_hs_capture_t` in RAM (not optimized away), call
 * mcu_hs_capture_init() once at startup, and call mcu_hs_capture_isr() from a
 * hardware timer interrupt running at sample_rate_hz (for example 8000 Hz).
 *
 * The desktop application detects the `mcu_hs_capture` ELF symbol and exposes
 * the optional "高速缓存" sampling mode. Channel addresses, widths, capacity
 * and the enable bit are configured over SWD/JTAG by the desktop tool. No
 * firmware changes are required for normal SWD polling mode.
 */
#ifndef MCU_HS_CAPTURE_H
#define MCU_HS_CAPTURE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define MCU_HS_CAPTURE_MAGIC       0x4D485343u /* 'MHC1' little endian */
#define MCU_HS_CAPTURE_VERSION     1u
#define MCU_HS_CAPTURE_HEADER_SIZE 80u
#define MCU_HS_CAPTURE_MAX_CHANNELS 4u
#define MCU_HS_CAPTURE_CTRL_ENABLE 0x00000001u

/*
 * Layout is fixed (80 bytes, all multi-byte fields naturally aligned):
 *   0  magic           u32  'MHC1'
 *   4  version         u16
 *   6  header_size     u16  sizeof(mcu_hs_capture_t) == 80
 *   8  control         u32  bit0 enable
 *  12  sample_rate_hz  u32  actual timer/ISR sampling rate (set by firmware)
 *  16  capacity        u32  ring slots, set by tool (<= buffer_words/channels)
 *  20  write_seq       u32  total samples written by ISR (tool resets to 0)
 *  24  dropped         u32  reserved / host-side dropped counter
 *  28  channel_count   u32  active channels 1..4 (set by tool)
 *  32  channel_addr[4] u32  raw target variable addresses (set by tool)
 *  48  channel_width[4]u32  read width in bytes: 1, 2 or 4 (set by tool)
 *  64  data_address    u32  absolute RAM address of ring buffer (set by firmware)
 *  68  buffer_words    u32  ring buffer size in 32-bit words (set by firmware)
 *  72  reserved[2]     u32
 *
 * Ring sample slot layout (little endian):
 *   slot = write_seq % capacity
 *   words[slot * channel_count + i] = raw value of channel i
 * Each active sample always occupies channel_count uint32 words. Width 1/2
 * values are zero-extended; float32 bits are stored unchanged.
 */
typedef struct {
    volatile uint32_t magic;
    volatile uint16_t version;
    volatile uint16_t header_size;
    volatile uint32_t control;
    volatile uint32_t sample_rate_hz;
    volatile uint32_t capacity;
    volatile uint32_t write_seq;
    volatile uint32_t dropped;
    volatile uint32_t channel_count;
    volatile uint32_t channel_addr[MCU_HS_CAPTURE_MAX_CHANNELS];
    volatile uint32_t channel_width[MCU_HS_CAPTURE_MAX_CHANNELS];
    volatile uint32_t data_address;
    volatile uint32_t buffer_words;
    volatile uint32_t reserved[2];
} mcu_hs_capture_t;

/* Initialize the control block and bind a uint32_t ring buffer. */
void mcu_hs_capture_init(volatile mcu_hs_capture_t *cap,
                         uint32_t *ring_buffer,
                         uint32_t ring_buffer_words,
                         uint32_t sample_rate_hz);

/* Call from the timer interrupt running at sample_rate_hz. */
void mcu_hs_capture_isr(volatile mcu_hs_capture_t *cap);

#ifdef __cplusplus
}
#endif

#endif /* MCU_HS_CAPTURE_H */
