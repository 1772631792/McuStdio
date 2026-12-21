/*
 * Native C fast J-Link sampler (optional, standalone child process).
 *
 * Protocol:
 *   stdin : text lines "key=value" (port, dll, device, speed, interval,
 *           table_path, pause_path, nch, ch=..., nblocks, block=..., member=...)
 *   TCP   : localhost connection to parent; length-prefixed binary frames.
 *
 * Frame payload (little endian):
 *   u32 magic 'FSMP' (0x46534D50), f64 rate_hz (0 = no update),
 *   u32 sample_count, u32 channel_count,
 *   sample_count * (f64 timestamp_seconds, f64 value[channel_count]),
 *   u32 table_count, table_count * (u32 id, u32 len, u8 data[len]).
 *
 * The loop pre-allocates every buffer, disables nothing needed (native code),
 * uses QueryPerformanceCounter timestamps and fixed-grid pacing with a short
 * final spin, and reads the optional 5 Hz watch table only during pacing slack
 * (strict waveform-first).  Memory is released on every exit path.
 */
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

#define MAX_CHANNELS 64
#define MAX_BLOCKS 128
#define MAX_MEMBERS_PER_BLOCK 64
#define MAX_TABLE 512
#define FRAME_MAX_SAMPLES 512
#define TABLE_DATA_MAX 16

typedef struct {
    uint32_t ch_idx;
    uint32_t addr;
    uint32_t width;
    int is_float;
    int is_signed;
    int bit_size;
    int bit_shift;
} Channel;

typedef struct {
    uint32_t offset;
    uint32_t channel_index;
} Member;

typedef struct {
    uint32_t start;
    uint32_t size;
    uint8_t *buffer;
    uint32_t member_count;
    Member *members;
} Block;

typedef struct {
    uint32_t id;
    uint32_t address;
    uint32_t size;
    uint8_t done;
} TableRequest;

typedef struct {
    uint32_t id;
    uint32_t size;
    uint8_t data[TABLE_DATA_MAX];
} TableResult;

typedef void (*JLinkLogCallback)(const char *);
typedef const char *(*JLinkOpenEx)(JLinkLogCallback, JLinkLogCallback);
typedef int (*JLinkSelectUSB)(int);
typedef int (*JLinkTifSelect)(int);
typedef int (*JLinkExecCommand)(const char *, char *, int);
typedef int (*JLinkSetSpeed)(uint32_t);
typedef int (*JLinkConnect)(void);
typedef int (*JLinkIsConnected)(void);
typedef int (*JLinkReadMem)(uint32_t, uint32_t, void *);
typedef int (*JLinkClose)(void);

typedef struct {
    HMODULE module;
    JLinkOpenEx open_ex;
    JLinkSelectUSB select_usb;
    JLinkTifSelect tif_select;
    JLinkExecCommand exec_cmd;
    JLinkSetSpeed set_speed;
    JLinkConnect connect;
    JLinkIsConnected is_connected;
    JLinkReadMem read_mem;
    JLinkClose close;
} JLinkDll;

static JLinkDll g_jlink;
static char g_temp_dll_path[1024] = "";

/* Never let the SEGGER DLL pop modal error dialogs in the background child. */
static void jlink_log_callback(const char *message)
{
    (void)message;
}

static void jlink_error_callback(const char *message)
{
    static int emitted = 0;
    if (message != NULL && message[0] != '\0' && emitted < 5) {
        ++emitted;
        fprintf(stderr, "J-Link: %s\n", message);
        fflush(stderr);
    }
}

static uint64_t g_qpc_freq = 0;

static double perf_now(void)
{
    LARGE_INTEGER counter;
    QueryPerformanceCounter(&counter);
    return (double)counter.QuadPart / (double)g_qpc_freq;
}

static double wall_epoch(void)
{
    FILETIME ft;
    ULARGE_INTEGER value;
    GetSystemTimePreciseAsFileTime(&ft);
    value.LowPart = ft.dwLowDateTime;
    value.HighPart = ft.dwHighDateTime;
    /* 100 ns ticks since 1601-01-01; convert to Unix epoch seconds. */
    return ((double)value.QuadPart / 10000000.0) - 11644473600.0;
}

static void close_library(void)
{
    if (g_jlink.module != NULL) {
        if (g_jlink.close != NULL) {
            g_jlink.close();
        }
        FreeLibrary(g_jlink.module);
    }
    if (g_temp_dll_path[0] != '\0') {
        DeleteFileA(g_temp_dll_path);
        g_temp_dll_path[0] = '\0';
    }
    memset(&g_jlink, 0, sizeof(g_jlink));
}

static int load_library(const char *dll_path)
{
    char temp_dir[1024];
    char temp_name[1024];
    DWORD temp_len;
    HMODULE module;
    int copied = 0;
    int attempt;
    temp_dir[0] = '\0';
    temp_name[0] = '\0';
    /* Multi-session isolation: SEGGER/pylink loads a private DLL copy so two
       processes do not share global J-Link DLL connection state. */
    temp_len = GetTempPathA((DWORD)sizeof(temp_dir), temp_dir);
    if (temp_len > 0 && temp_len < sizeof(temp_dir)) {
        DWORD pid = GetCurrentProcessId();
        DWORD tick = GetTickCount();
        for (attempt = 0; attempt < 100; ++attempt) {
            snprintf(temp_name, sizeof(temp_name), "%smcu_jlink_%lu_%lu_%d.dll",
                     temp_dir, (unsigned long)pid, (unsigned long)tick, attempt);
            if (CopyFileA(dll_path, temp_name, TRUE)) {
                copied = 1;
                break;
            }
            if (GetLastError() != ERROR_FILE_EXISTS && GetLastError() != ERROR_ALREADY_EXISTS) {
                break;
            }
        }
    }
    if (!copied) {
        fprintf(stderr, "fast_sampler: cannot create private J-Link DLL copy\n");
        return 0;
    }
    snprintf(g_temp_dll_path, sizeof(g_temp_dll_path), "%s", temp_name);
    module = LoadLibraryA(g_temp_dll_path);
    if (module == NULL) {
        fprintf(stderr, "fast_sampler: cannot load private J-Link DLL: %s\n", g_temp_dll_path);
        DeleteFileA(g_temp_dll_path);
        g_temp_dll_path[0] = '\0';
        return 0;
    }
    g_jlink.module = module;
    g_jlink.open_ex = (JLinkOpenEx)GetProcAddress(module, "JLINKARM_OpenEx");
    g_jlink.select_usb = (JLinkSelectUSB)GetProcAddress(module, "JLINKARM_SelectUSB");
    g_jlink.tif_select = (JLinkTifSelect)GetProcAddress(module, "JLINKARM_TIF_Select");
    g_jlink.exec_cmd = (JLinkExecCommand)GetProcAddress(module, "JLINKARM_ExecCommand");
    g_jlink.set_speed = (JLinkSetSpeed)GetProcAddress(module, "JLINKARM_SetSpeed");
    g_jlink.connect = (JLinkConnect)GetProcAddress(module, "JLINKARM_Connect");
    g_jlink.is_connected = (JLinkIsConnected)GetProcAddress(module, "JLINKARM_IsConnected");
    g_jlink.read_mem = (JLinkReadMem)GetProcAddress(module, "JLINKARM_ReadMem");
    g_jlink.close = (JLinkClose)GetProcAddress(module, "JLINKARM_Close");
    if (!g_jlink.open_ex || !g_jlink.select_usb || !g_jlink.tif_select ||
        !g_jlink.exec_cmd || !g_jlink.set_speed || !g_jlink.connect ||
        !g_jlink.is_connected || !g_jlink.read_mem || !g_jlink.close) {
        fprintf(stderr, "fast_sampler: J-Link DLL is missing required exports\n");
        close_library();
        return 0;
    }
    return 1;
}

static int connect_jlink(const char *device, uint32_t speed_khz)
{
    char command[256];
    char error[256];
    const char *open_error;
    g_jlink.close();
    g_jlink.select_usb(0);
    open_error = g_jlink.open_ex(jlink_log_callback, jlink_error_callback);
    if (open_error != NULL) {
        fprintf(stderr, "fast_sampler: J-Link open failed: %s\n", open_error);
        return 0;
    }
    if (g_jlink.tif_select(1) != 0) { /* 1 = SWD */
        fprintf(stderr, "fast_sampler: J-Link SWD select failed\n");
        return 0;
    }
    snprintf(command, sizeof(command), "Device = %s", device);
    error[0] = 0;
    g_jlink.exec_cmd(command, error, (int)sizeof(error));
    g_jlink.set_speed(speed_khz);
    if (!g_jlink.is_connected()) {
        int result = g_jlink.connect();
        if (result < 0) {
            fprintf(stderr, "fast_sampler: J-Link connect failed: %d\n", result);
            return 0;
        }
    }
    if (!g_jlink.is_connected()) {
        fprintf(stderr, "fast_sampler: J-Link target not connected\n");
        return 0;
    }
    return 1;
}

static void trim_line(char *line)
{
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
        line[--len] = '\0';
    }
}

static int send_all(SOCKET sock, const uint8_t *data, size_t length)
{
    while (length > 0) {
        int sent = send(sock, (const char *)data, (int)(length > 0x7fffffff ? 0x7fffffff : length), 0);
        if (sent <= 0) {
            return 0;
        }
        data += sent;
        length -= (size_t)sent;
    }
    return 1;
}

static double decode_channel(const Channel *channel, const uint8_t *bytes)
{
    uint64_t raw = 0;
    uint32_t i;
    for (i = 0; i < channel->width && i < 8; ++i) {
        raw |= ((uint64_t)bytes[i]) << (8u * i);
    }
    if (channel->bit_size > 0) {
        uint64_t mask = (channel->bit_size >= 64) ? ~(uint64_t)0 : ((1ULL << channel->bit_size) - 1ULL);
        int64_t value = (int64_t)((raw >> channel->bit_shift) & mask);
        if (channel->is_signed && channel->bit_size < 64 &&
            (value & (1LL << (channel->bit_size - 1)))) {
            value -= (1LL << channel->bit_size);
        }
        return (double)value;
    }
    if (channel->is_float) {
        if (channel->width == 8) {
            double value;
            uint64_t bits = raw;
            memcpy(&value, &bits, sizeof(value));
            return value;
        } else {
            float value;
            uint32_t bits = (uint32_t)raw;
            memcpy(&value, &bits, sizeof(value));
            return (double)value;
        }
    }
    if (channel->is_signed) {
        uint64_t bits = raw;
        int bits_width = (int)(channel->width * 8u);
        if (bits_width > 0 && bits_width < 64 && (bits & (1ULL << (bits_width - 1)))) {
            bits |= (~0ULL) << bits_width;
        }
        return (double)(int64_t)bits;
    }
    return (double)raw;
}

static int parse_table_file(const char *path, TableRequest *requests, uint32_t *request_count, double *interval)
{
    FILE *file;
    char line[256];
    uint32_t count = 0;
    double read_interval = *interval;
    if (path == NULL || path[0] == '\0') {
        *request_count = 0;
        return 1;
    }
    file = fopen(path, "rb");
    if (file == NULL) {
        return 0;
    }
    for (;;) {
        if (fgets(line, sizeof(line), file) == NULL) {
            break;
        }
        trim_line(line);
        if (line[0] == '\0') {
            continue;
        }
        if (strncmp(line, "interval ", 9) == 0) {
            double value = atof(line + 9);
            if (value > 0.02 && value < 10.0) {
                read_interval = value;
            }
            continue;
        }
        unsigned int id = 0, address = 0, size = 0;
        if (sscanf(line, "%u %u %u", &id, &address, &size) == 3) {
            if (count < MAX_TABLE && size > 0 && size <= TABLE_DATA_MAX) {
                requests[count].id = id;
                requests[count].address = address;
                requests[count].size = size;
                requests[count].done = 0;
                ++count;
            }
        } else {
            /* line 1 may be bare interval value */
            double value = atof(line);
            if (value > 0.02 && value < 10.0) {
                read_interval = value;
            }
        }
    }
    fclose(file);
    *request_count = count;
    *interval = read_interval;
    return 1;
}

static int send_frame(SOCKET sock, uint8_t *frame, size_t capacity,
                      double rate_hz, uint32_t sample_count, uint32_t channel_count,
                      const double *timestamps, const double *values,
                      uint32_t table_count, const TableResult *tables,
                      uint32_t *frame_counter)
{
    uint8_t *cursor = frame + 4;
    uint8_t *limit = frame + capacity;
    uint32_t i;
    uint32_t j;
    uint32_t magic = 0x46534D50u; /* 'FSMP' */
    size_t need = 4 + 8 + 4 + 4 + (size_t)sample_count * (8 + (size_t)channel_count * 8) + 4;
    for (i = 0; i < table_count; ++i) {
        need += 8 + tables[i].size;
    }
    if (need > capacity || cursor + 4 + 8 + 4 + 4 > limit) {
        return 0;
    }
    memcpy(cursor, &magic, 4); cursor += 4;
    memcpy(cursor, &rate_hz, 8); cursor += 8;
    memcpy(cursor, &sample_count, 4); cursor += 4;
    memcpy(cursor, &channel_count, 4); cursor += 4;
    for (i = 0; i < sample_count; ++i) {
        double timestamp = timestamps[i];
        memcpy(cursor, &timestamp, 8); cursor += 8;
        for (j = 0; j < channel_count; ++j) {
            double value = values[(size_t)i * channel_count + j];
            memcpy(cursor, &value, 8); cursor += 8;
        }
    }
    memcpy(cursor, &table_count, 4); cursor += 4;
    for (i = 0; i < table_count; ++i) {
        uint32_t id = tables[i].id;
        uint32_t size = tables[i].size;
        memcpy(cursor, &id, 4); cursor += 4;
        memcpy(cursor, &size, 4); cursor += 4;
        if (size > 0) {
            memcpy(cursor, tables[i].data, size);
            cursor += size;
        }
    }
    {
        uint32_t payload_length = (uint32_t)(cursor - (frame + 4));
        memcpy(frame, &payload_length, 4);
    }
    if (!send_all(sock, frame, (size_t)(cursor - frame))) {
        return 0;
    }
    ++(*frame_counter);
    return 1;
}

static uint32_t read_u32_value(const uint8_t *data)
{
    uint32_t value;
    memcpy(&value, data, 4);
    return value;
}

int main(void)
{
    char line[512];
    char dll_path[512] = "";
    char device[128] = "Cortex-M0";
    char table_path[512] = "";
    char pause_path[512] = "";
    int port = 0;
    uint32_t speed_khz = 4000;
    double target_interval = 0.0;
    uint32_t channel_count = 0;
    uint32_t block_count = 0;
    Channel *channels = NULL;
    Block *blocks = NULL;
    uint32_t current_block = 0;
    uint32_t current_block_members = 0;
    SOCKET sock = INVALID_SOCKET;
    WSADATA wsa;
    uint8_t *frame = NULL;
    double *timestamps = NULL;
    double *values = NULL;
    TableRequest *table_requests = NULL;
    TableResult *table_results = NULL;
    TableRequest *active_requests = NULL;
    uint8_t *table_scratch = NULL;
    int exit_code = 1;
    uint32_t i;

    QueryPerformanceFrequency((LARGE_INTEGER *)&g_qpc_freq);
    if (g_qpc_freq == 0) {
        return 1;
    }
    /* Read config text from stdin (one "key=value" per line). */
    while (fgets(line, sizeof(line), stdin) != NULL) {
        trim_line(line);
        if (line[0] == '\0') {
            break;
        }
        if (strncmp(line, "port=", 5) == 0) {
            port = atoi(line + 5);
        } else if (strncmp(line, "dll=", 4) == 0) {
            snprintf(dll_path, sizeof(dll_path), "%s", line + 4);
        } else if (strncmp(line, "device=", 7) == 0) {
            snprintf(device, sizeof(device), "%s", line + 7);
        } else if (strncmp(line, "speed=", 6) == 0) {
            speed_khz = (uint32_t)atoi(line + 6);
        } else if (strncmp(line, "interval=", 9) == 0) {
            target_interval = atof(line + 9);
        } else if (strncmp(line, "table_path=", 11) == 0) {
            snprintf(table_path, sizeof(table_path), "%s", line + 11);
        } else if (strncmp(line, "pause_path=", 11) == 0) {
            snprintf(pause_path, sizeof(pause_path), "%s", line + 11);
        } else if (strncmp(line, "nch=", 4) == 0) {
            channel_count = (uint32_t)atoi(line + 4);
            if (channel_count == 0 || channel_count > MAX_CHANNELS) {
                goto cleanup;
            }
            channels = (Channel *)calloc(channel_count, sizeof(Channel));
            if (channels == NULL) {
                goto cleanup;
            }
        } else if (strncmp(line, "ch=", 3) == 0 && channels != NULL) {
            static uint32_t channel_index = 0;
            unsigned int idx = 0, addr = 0, width = 0;
            int is_float = 0, is_signed = 0, bit_size = 0, bit_shift = 0;
            if (channel_index < channel_count &&
                sscanf(line + 3, "%u,%u,%u,%d,%d,%d,%d",
                       &idx, &addr, &width, &is_float, &is_signed, &bit_size, &bit_shift) == 7) {
                channels[channel_index].ch_idx = idx;
                channels[channel_index].addr = addr;
                channels[channel_index].width = width;
                channels[channel_index].is_float = is_float;
                channels[channel_index].is_signed = is_signed;
                channels[channel_index].bit_size = bit_size;
                channels[channel_index].bit_shift = bit_shift;
                ++channel_index;
            } else {
                goto cleanup;
            }
        } else if (strncmp(line, "nblocks=", 8) == 0) {
            block_count = (uint32_t)atoi(line + 8);
            if (block_count == 0 || block_count > MAX_BLOCKS) {
                goto cleanup;
            }
            blocks = (Block *)calloc(block_count, sizeof(Block));
            if (blocks == NULL) {
                goto cleanup;
            }
        } else if (strncmp(line, "block=", 6) == 0 && blocks != NULL) {
            unsigned int start = 0, size = 0, members = 0;
            if (current_block >= block_count ||
                sscanf(line + 6, "%u,%u,%u", &start, &size, &members) != 3 ||
                members == 0 || members > MAX_MEMBERS_PER_BLOCK) {
                goto cleanup;
            }
            blocks[current_block].start = start;
            blocks[current_block].size = size;
            blocks[current_block].buffer = (uint8_t *)malloc(size);
            blocks[current_block].members = (Member *)calloc(members, sizeof(Member));
            if (blocks[current_block].buffer == NULL || blocks[current_block].members == NULL) {
                goto cleanup;
            }
            blocks[current_block].member_count = members;
            current_block_members = 0;
        } else if (strncmp(line, "member=", 7) == 0 && blocks != NULL && current_block < block_count) {
            unsigned int offset = 0, ch_index = 0;
            Block *block = &blocks[current_block];
            if (current_block_members >= block->member_count ||
                sscanf(line + 7, "%u,%u", &offset, &ch_index) != 2 ||
                ch_index >= channel_count) {
                goto cleanup;
            }
            block->members[current_block_members].offset = offset;
            block->members[current_block_members].channel_index = ch_index;
            ++current_block_members;
            if (current_block_members >= block->member_count) {
                ++current_block;
            }
        }
    }
    if (port <= 0 || dll_path[0] == '\0' || channel_count == 0 || block_count == 0 || current_block != block_count) {
        goto cleanup;
    }
    if (!load_library(dll_path)) {
        goto cleanup;
    }
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        goto cleanup;
    }
    sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (sock == INVALID_SOCKET) {
        goto cleanup;
    }
    {
        struct sockaddr_in address;
        int enabled = 1;
        memset(&address, 0, sizeof(address));
        address.sin_family = AF_INET;
        address.sin_port = htons((u_short)port);
        inet_pton(AF_INET, "127.0.0.1", &address.sin_addr);
        if (connect(sock, (struct sockaddr *)&address, sizeof(address)) != 0) {
            goto cleanup;
        }
        setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, (const char *)&enabled, sizeof(enabled));
    }
    SetPriorityClass(GetCurrentProcess(), 0x0080); /* HIGH_PRIORITY_CLASS */
    if (!connect_jlink(device, speed_khz)) {
        goto cleanup;
    }
    {
        size_t frame_capacity = 4u + 8u + 4u + 4u +
            (size_t)FRAME_MAX_SAMPLES * (8u + (size_t)channel_count * 8u) +
            4u + (size_t)MAX_TABLE * (8u + TABLE_DATA_MAX);
        frame = (uint8_t *)malloc(frame_capacity);
        timestamps = (double *)calloc(FRAME_MAX_SAMPLES, sizeof(double));
        values = (double *)calloc((size_t)FRAME_MAX_SAMPLES * channel_count, sizeof(double));
        table_requests = (TableRequest *)calloc(MAX_TABLE, sizeof(TableRequest));
        active_requests = (TableRequest *)calloc(MAX_TABLE, sizeof(TableRequest));
        table_results = (TableResult *)calloc(MAX_TABLE, sizeof(TableResult));
        table_scratch = (uint8_t *)calloc(MAX_TABLE, TABLE_DATA_MAX);
        if (frame == NULL || timestamps == NULL || values == NULL ||
            table_requests == NULL || active_requests == NULL ||
            table_results == NULL || table_scratch == NULL) {
            goto cleanup;
        }
    }
    {
        double wall_anchor = wall_epoch();
        double perf_anchor = perf_now();
        double last_send = perf_anchor;
        double rate_window_start = perf_anchor;
        double next_deadline = perf_anchor;
        double table_interval = 0.2;
        double next_table_due = 0.0;
        double next_table_check = 0.0;
        double next_pause_check = 0.0;
        uint32_t rate_rounds = 0;
        uint32_t batch_count = 0;
        uint32_t table_cursor = 0;
        uint32_t table_request_count = 0;
        uint32_t table_mtime = 0;
        uint32_t frame_counter = 0;
        int loop_ok = 1;

        while (loop_ok) {
            double cycle_start = perf_now();
            double timestamp = wall_anchor + (cycle_start - perf_anchor);
            double rate_value = 0.0;
            uint32_t result_count = 0;
            int read_ok = 1;
            for (i = 0; i < block_count; ++i) {
                int result = g_jlink.read_mem(blocks[i].start, blocks[i].size, blocks[i].buffer);
                if (result != 0 && result != (int)blocks[i].size) {
                    fprintf(stderr, "fast_sampler: J-Link ReadMem error %d at 0x%08X\n",
                            result, blocks[i].start);
                    read_ok = 0;
                    break;
                }
            }
            if (!read_ok) {
                break;
            }
            for (i = 0; i < channel_count; ++i) {
                for (uint32_t b = 0; b < block_count; ++b) {
                    Block *block = &blocks[b];
                    for (uint32_t m = 0; m < block->member_count; ++m) {
                        if (block->members[m].channel_index == i) {
                            values[(size_t)batch_count * channel_count + i] =
                                decode_channel(&channels[i],
                                               block->buffer + block->members[m].offset);
                            break;
                        }
                    }
                }
            }
            timestamps[batch_count] = timestamp;
            ++batch_count;
            ++rate_rounds;
            /* Fixed-grid pacing: advance the absolute deadline. */
            if (target_interval > 0.0) {
                next_deadline += target_interval;
                if (next_deadline <= cycle_start && cycle_start - next_deadline > target_interval) {
                    next_deadline = cycle_start;
                }
            }
            if (cycle_start - rate_window_start >= 0.5) {
                rate_value = (double)rate_rounds / (cycle_start - rate_window_start);
                rate_rounds = 0;
                rate_window_start = cycle_start;
            }
            /* Reload table requests at <=10 Hz. */
            {
                double now = perf_now();
                if (table_path[0] != '\0' && now >= next_table_check) {
                    next_table_check = now + 0.1;
                    uint32_t count = table_request_count;
                    double interval = table_interval;
                    if (parse_table_file(table_path, table_requests, &count, &interval)) {
                        uint32_t ni;
                        int changed = (count != table_request_count);
                        for (ni = 0; ni < count; ++ni) {
                            uint32_t oi;
                            uint8_t done = 0;
                            for (oi = 0; oi < table_request_count; ++oi) {
                                if (active_requests[oi].address == table_requests[ni].address &&
                                    active_requests[oi].size == table_requests[ni].size) {
                                    done = active_requests[oi].done;
                                    break;
                                }
                            }
                            table_requests[ni].done = done;
                            if (!changed && ni < table_request_count &&
                                (active_requests[ni].id != table_requests[ni].id ||
                                 active_requests[ni].address != table_requests[ni].address ||
                                 active_requests[ni].size != table_requests[ni].size)) {
                                changed = 1;
                            }
                        }
                        if (changed) {
                            memcpy(active_requests, table_requests, count * sizeof(TableRequest));
                            table_request_count = count;
                            table_cursor = 0;
                        }
                        table_interval = interval;
                    }
                    (void)table_mtime;
                }
            }
            /* Strict waveform-first table reads: only consume pacing slack. */
            result_count = 0;
            if (table_request_count > 0 && perf_now() >= next_table_due) {
                double now = perf_now();
                double slack = (target_interval > 0.0) ? (next_deadline - now) : 0.0;
                uint32_t total_bytes = 0;
                uint32_t base_cursor = table_cursor % table_request_count;
                while (result_count < 8 && result_count < table_request_count && total_bytes < 1024) {
                    TableRequest *request;
                    int read_result;
                    if (target_interval > 0.0 && slack < 0.00035) {
                        break;
                    }
                    request = &active_requests[table_cursor % table_request_count];
                    read_result = g_jlink.read_mem(request->address, request->size,
                                                  table_scratch + result_count * TABLE_DATA_MAX);
                    if (read_result != 0 && read_result != (int)request->size) {
                        result_count = 0;
                        break;
                    }
                    table_results[result_count].id = request->id;
                    table_results[result_count].size = request->size;
                    memcpy(table_results[result_count].data,
                           table_scratch + result_count * TABLE_DATA_MAX, request->size);
                    request->done = 1;
                    ++result_count;
                    total_bytes += request->size;
                    ++table_cursor;
                    if (table_cursor - base_cursor >= table_request_count) {
                        break;
                    }
                    slack = (target_interval > 0.0) ? (next_deadline - perf_now()) : 0.0;
                }
                if (result_count == 0 && table_request_count > 0) {
                    /* Startup / newly visible rows always get their first value
                       even when waveform polling is saturated.  Afterwards
                       saturated mode waits for slack (strict waveform first). */
                    uint32_t forced = 0;
                    uint32_t scanned = 0;
                    uint32_t base = table_cursor % table_request_count;
                    uint32_t cursor = base;
                    uint32_t total_bytes = 0;
                    while (forced < 8 && total_bytes < 1024 && scanned < table_request_count) {
                        TableRequest *request = &active_requests[cursor % table_request_count];
                        int read_result;
                        ++cursor;
                        ++scanned;
                        if (request->done) {
                            continue;
                        }
                        if (request->size > 8) {
                            continue;
                        }
                        read_result = g_jlink.read_mem(request->address, request->size,
                                                      table_scratch + forced * TABLE_DATA_MAX);
                        if (read_result != 0 && read_result != (int)request->size) {
                            forced = 0;
                            break;
                        }
                        table_results[forced].id = request->id;
                        table_results[forced].size = request->size;
                        memcpy(table_results[forced].data,
                               table_scratch + forced * TABLE_DATA_MAX, request->size);
                        request->done = 1;
                        ++forced;
                        total_bytes += request->size;
                    }
                    result_count = forced;
                    if (forced > 0) {
                        table_cursor = cursor % table_request_count;
                    }
                }
                if (table_request_count > 0) {
                    next_table_due = perf_now() + table_interval;
                }
            }
            if (batch_count >= FRAME_MAX_SAMPLES || cycle_start - last_send >= 0.02 ||
                rate_value > 0.0 || result_count > 0) {
                if (!send_frame(sock, frame, 4u + 8u + 4u + 4u +
                                (size_t)FRAME_MAX_SAMPLES * (8u + (size_t)channel_count * 8u) +
                                4u + (size_t)MAX_TABLE * (8u + TABLE_DATA_MAX),
                                rate_value, batch_count, channel_count,
                                timestamps, values, result_count, table_results, &frame_counter)) {
                    loop_ok = 0;
                    break;
                }
                batch_count = 0;
                last_send = cycle_start;
            }
            if (target_interval > 0.0) {
                for (;;) {
                    double now = perf_now();
                    double remaining;
                    if (now >= next_deadline) {
                        break;
                    }
                    if (now - last_send >= 0.02) {
                        if (!send_frame(sock, frame, 4u + 8u + 4u + 4u +
                                        (size_t)FRAME_MAX_SAMPLES * (8u + (size_t)channel_count * 8u) +
                                        4u + (size_t)MAX_TABLE * (8u + TABLE_DATA_MAX),
                                        0.0, 0, channel_count, timestamps, values, 0,
                                        table_results, &frame_counter)) {
                            loop_ok = 0;
                            break;
                        }
                        last_send = now;
                    }
                    remaining = next_deadline - now;
                    if (remaining > 0.0015) {
                        double sleep_ms = (remaining - 0.0015) * 1000.0;
                        if (sleep_ms > 4.0) sleep_ms = 4.0;
                        Sleep((DWORD)(sleep_ms > 0.0 ? sleep_ms : 0.0));
                    }
                }
                if (!loop_ok) {
                    break;
                }
            }
        }
        if (loop_ok) {
            exit_code = 0;
        }
    }

cleanup:
    if (frame != NULL) free(frame);
    if (timestamps != NULL) free(timestamps);
    if (values != NULL) free(values);
    if (table_requests != NULL) free(table_requests);
    if (active_requests != NULL) free(active_requests);
    if (table_results != NULL) free(table_results);
    if (table_scratch != NULL) free(table_scratch);
    if (blocks != NULL) {
        for (i = 0; i < block_count; ++i) {
            if (blocks[i].buffer != NULL) free(blocks[i].buffer);
            if (blocks[i].members != NULL) free(blocks[i].members);
        }
        free(blocks);
    }
    if (channels != NULL) free(channels);
    if (sock != INVALID_SOCKET) closesocket(sock);
    close_library();
    WSACleanup();
    return exit_code;
}
