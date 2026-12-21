#include "mcu_hs_capture.h"

#if defined(__GNUC__) || defined(__clang__)
#define MCU_HS_COMPILER_BARRIER() __asm volatile("" ::: "memory")
#else
#define MCU_HS_COMPILER_BARRIER() ((void)0)
#endif

void mcu_hs_capture_init(volatile mcu_hs_capture_t *cap,
                         uint32_t *ring_buffer,
                         uint32_t ring_buffer_words,
                         uint32_t sample_rate_hz)
{
    uint32_t i;
    if (cap == 0)
        return;
    cap->magic = MCU_HS_CAPTURE_MAGIC;
    cap->version = (uint16_t)MCU_HS_CAPTURE_VERSION;
    cap->header_size = (uint16_t)sizeof(mcu_hs_capture_t);
    cap->control = 0u;
    cap->sample_rate_hz = sample_rate_hz;
    cap->capacity = 0u;
    cap->write_seq = 0u;
    cap->dropped = 0u;
    cap->channel_count = 0u;
    for (i = 0u; i < MCU_HS_CAPTURE_MAX_CHANNELS; ++i) {
        cap->channel_addr[i] = 0u;
        cap->channel_width[i] = 4u;
    }
    cap->data_address = (uint32_t)(uintptr_t)ring_buffer;
    cap->buffer_words = ring_buffer_words;
    cap->reserved[0] = 0u;
    cap->reserved[1] = 0u;
    MCU_HS_COMPILER_BARRIER();
}

void mcu_hs_capture_isr(volatile mcu_hs_capture_t *cap)
{
    uint32_t control, channels, capacity, seq, slot, i;
    volatile uint32_t *words;

    if (cap == 0)
        return;
    control = cap->control;
    if ((control & MCU_HS_CAPTURE_CTRL_ENABLE) == 0u)
        return;
    channels = cap->channel_count;
    capacity = cap->capacity;
    if (channels == 0u || channels > MCU_HS_CAPTURE_MAX_CHANNELS || capacity == 0u)
        return;
    seq = cap->write_seq;
    slot = seq % capacity;
    words = (volatile uint32_t *)(uintptr_t)cap->data_address;
    if (words == 0)
        return;
    words += slot * channels;
    for (i = 0u; i < channels; ++i) {
        uint32_t address = cap->channel_addr[i];
        uint32_t width = cap->channel_width[i];
        uint32_t value;
        if (address == 0u) {
            value = 0u;
        } else if (width == 1u) {
            value = (uint32_t)(*(volatile uint8_t *)(uintptr_t)address);
        } else if (width == 2u) {
            value = (uint32_t)(*(volatile uint16_t *)(uintptr_t)address);
        } else {
            value = *(volatile uint32_t *)(uintptr_t)address;
        }
        words[i] = value;
    }
    MCU_HS_COMPILER_BARRIER();
    cap->write_seq = seq + 1u;
}
