//! Standalone native Rust fast J-Link sampler (std + raw Windows FFI only).
//!
//! Zero third-party crates.  Mirrors the C child protocol:
//!   stdin : text lines "key=value" (port, dll, device, speed, interval,
//!           table_path, nch, ch=..., nblocks, block=..., member=...)
//!   TCP   : localhost connection to parent; length-prefixed binary frames.
//!
//! Frame payload (little endian):
//!   u32 magic 'FSMP' (0x46534D50), f64 rate_hz (0 = no update),
//!   u32 sample_count, u32 channel_count,
//!   sample_count * (f64 timestamp_seconds, f64 value[channel_count]),
//!   u32 table_count, table_count * (u32 id, u32 len, u8 data[len]).
//!
//! Architecture (all hot-path resources preallocated):
//!   - sampling thread: owns the only J-Link session; only DLL reads,
//!     decoding and deadlined pacing; zero disk IO, zero blocking network IO.
//!   - sender thread: drains preallocated frame buffers to the TCP socket and
//!     recycles them (sampling never blocks on `write_all` while the queue has
//!     headroom; slow consumer applies bounded backpressure with statistics).
//!   - control thread: polls the control/table files, parses requests, writes
//!     control responses and optional diagnostic stats JSON off the hot path.
//!
//! Memory safety: all buffers are preallocated `Vec`/fixed arrays; every byte
//! extraction is bounds checked; J-Link DLL handle, private temp DLL copy,
//! Winsock/TCP stream, timer resolution and process priority are released or
//! restored through RAII `Drop` implementations on normal or error exit.

use std::env;
use std::fmt::Write as FmtWrite;
use std::ffi::{c_void, CStr, CString};
use std::fs::{self, File};
use std::io::{self, BufRead, BufWriter, Write};
use std::net::TcpStream;
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process;
use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MAX_CHANNELS: usize = 64;
const MAX_BLOCKS: usize = 128;
const MAX_MEMBERS_PER_BLOCK: usize = 64;
const MAX_TABLE: usize = 512;
const FRAME_MAX_SAMPLES: usize = 512;
const TABLE_DATA_MAX: usize = 16;
const FRAME_MAGIC_V2: u32 = 0x324D_5346; // 'FSM2': adds 64-bit sequence + integrity counters

#[repr(C)]
struct FileTime {
    low: u32,
    high: u32,
}

impl FileTime {
    fn zeroed() -> Self {
        Self { low: 0, high: 0 }
    }
}

#[repr(C)]
struct LargeInteger {
    quad: i64,
}

#[link(name = "kernel32")]
extern "system" {
    fn LoadLibraryW(path: *const u16) -> *mut c_void;
    fn GetProcAddress(module: *mut c_void, name: *const i8) -> *mut c_void;
    fn FreeLibrary(module: *mut c_void) -> i32;
    fn GetCurrentProcess() -> *mut c_void;
    fn GetCurrentThread() -> *mut c_void;
    fn SetThreadPriority(thread: *mut c_void, priority: i32) -> i32;
    fn SetPriorityClass(process: *mut c_void, priority: u32) -> i32;
    fn QueryPerformanceFrequency(out: *mut LargeInteger) -> i32;
    fn QueryPerformanceCounter(out: *mut LargeInteger) -> i32;
    fn GetSystemTimePreciseAsFileTime(out: *mut FileTime);
    fn Sleep(milliseconds: u32);
    fn CreateWaitableTimerExW(
        attributes: *mut c_void,
        name: *const u16,
        flags: u32,
        access: u32,
    ) -> *mut c_void;
    fn SetWaitableTimer(
        handle: *mut c_void,
        due_time: *const i64,
        period: i32,
        completion: Option<extern "system" fn(*mut c_void, u32, u32)>,
        argument: *mut c_void,
        resume: i32,
    ) -> i32;
    fn WaitForSingleObject(handle: *mut c_void, milliseconds: u32) -> u32;
    fn CloseHandle(handle: *mut c_void) -> i32;
}

type LogCallback = extern "system" fn(*const i8);
type FnOpenEx = unsafe extern "system" fn(Option<LogCallback>, Option<LogCallback>) -> *const i8;
type FnSelectUsb = unsafe extern "system" fn(i32) -> i32;
type FnTifSelect = unsafe extern "system" fn(i32) -> i32;
type FnExecCommand = unsafe extern "system" fn(*const i8, *mut i8, i32) -> i32;
type FnSetSpeed = unsafe extern "system" fn(u32) -> i32;
type FnConnect = unsafe extern "system" fn() -> i32;
type FnIsConnected = unsafe extern "system" fn() -> i32;
type FnReadMem = unsafe extern "system" fn(u32, u32, *mut c_void) -> i32;
type FnReadMemEx = unsafe extern "system" fn(u32, u32, *mut c_void, u8) -> i32;
type FnClose = unsafe extern "system" fn() -> i32;

extern "system" fn jlink_log_callback(_message: *const i8) {}

extern "system" fn jlink_error_callback(message: *const i8) {
    static EMITTED: AtomicUsize = AtomicUsize::new(0);
    if message.is_null() {
        return;
    }
    let count = EMITTED.fetch_add(1, Ordering::Relaxed);
    if count < 5 {
        let text = unsafe { CStr::from_ptr(message) }.to_string_lossy();
        if !text.is_empty() {
            eprintln!("J-Link: {text}");
        }
    }
}

#[derive(Clone, Copy)]
struct JLinkApi {
    open_ex: FnOpenEx,
    select_usb: FnSelectUsb,
    tif_select: FnTifSelect,
    exec_command: FnExecCommand,
    set_speed: FnSetSpeed,
    connect: FnConnect,
    is_connected: FnIsConnected,
    read_mem: FnReadMem,
    read_mem_ex: Option<FnReadMemEx>,
    close: FnClose,
}

struct JLink {
    module: *mut c_void,
    api: JLinkApi,
    temp_path: PathBuf,
    opened: bool,
}

impl JLink {
    fn load(dll_path: &str) -> Result<Self, String> {
        let source = Path::new(dll_path);
        if !source.is_file() {
            return Err(format!("J-Link DLL not found: {dll_path}"));
        }
        let temp_dir = env::temp_dir();
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|e| e.to_string())?
            .as_nanos();
        let pid = process::id();
        let mut temp_path = None;
        for attempt in 0..100u32 {
            let candidate = temp_dir.join(format!("mcu_jlink_rs_{pid}_{nanos}_{attempt}.dll"));
            if candidate.exists() {
                continue;
            }
            if fs::copy(source, &candidate).is_ok() {
                temp_path = Some(candidate);
                break;
            }
        }
        let temp_path =
            temp_path.ok_or_else(|| "cannot create private J-Link DLL copy".to_string())?;

        let wide: Vec<u16> = temp_path
            .as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let module = unsafe { LoadLibraryW(wide.as_ptr()) };
        if module.is_null() {
            let _ = fs::remove_file(&temp_path);
            return Err(format!(
                "cannot load private J-Link DLL: {}",
                temp_path.display()
            ));
        }

        unsafe fn resolve<T: Copy>(module: *mut c_void, name: &[u8]) -> Result<T, String> {
            let ptr = GetProcAddress(module, name.as_ptr() as *const i8);
            if ptr.is_null() {
                return Err(format!(
                    "J-Link DLL missing export {}",
                    String::from_utf8_lossy(&name[..name.len().saturating_sub(1)])
                ));
            }
            Ok(std::mem::transmute_copy(&ptr))
        }

        let loaded = (|| -> Result<JLinkApi, String> {
            unsafe {
                Ok(JLinkApi {
                    open_ex: resolve(module, b"JLINKARM_OpenEx\0")?,
                    select_usb: resolve(module, b"JLINKARM_SelectUSB\0")?,
                    tif_select: resolve(module, b"JLINKARM_TIF_Select\0")?,
                    exec_command: resolve(module, b"JLINKARM_ExecCommand\0")?,
                    set_speed: resolve(module, b"JLINKARM_SetSpeed\0")?,
                    connect: resolve(module, b"JLINKARM_Connect\0")?,
                    is_connected: resolve(module, b"JLINKARM_IsConnected\0")?,
                    read_mem: resolve(module, b"JLINKARM_ReadMem\0")?,
                    read_mem_ex: {
                        let ptr = GetProcAddress(module, b"JLINKARM_ReadMemEx\0".as_ptr() as *const i8);
                        if ptr.is_null() {
                            None
                        } else {
                            Some(std::mem::transmute_copy(&ptr))
                        }
                    },
                    close: resolve(module, b"JLINKARM_Close\0")?,
                })
            }
        })();
        match loaded {
            Ok(api) => Ok(Self {
                module,
                api,
                temp_path,
                opened: false,
            }),
            Err(error) => {
                unsafe {
                    FreeLibrary(module);
                }
                let _ = fs::remove_file(&temp_path);
                Err(error)
            }
        }
    }

    #[inline(always)]
    fn read_block(&self, address: u32, size: u32, buffer: *mut c_void) -> i32 {
        if let Some(read_ex) = self.api.read_mem_ex {
            if address % 4 == 0 && size % 4 == 0 {
                return unsafe { read_ex(address, size, buffer, 4) };
            }
        }
        unsafe { (self.api.read_mem)(address, size, buffer) }
    }

    fn connect_target(&mut self, device: &str, speed_khz: u32) -> Result<(), String> {
        unsafe {
            (self.api.select_usb)(0);
            let open_error =
                (self.api.open_ex)(Some(jlink_log_callback), Some(jlink_error_callback));
            if !open_error.is_null() {
                return Err(format!(
                    "J-Link open failed: {}",
                    CStr::from_ptr(open_error).to_string_lossy()
                ));
            }
            self.opened = true;
            if (self.api.tif_select)(1) != 0 {
                return Err("J-Link SWD select failed".to_string());
            }
            let command = CString::new(format!("Device = {device}"))
                .map_err(|_| "invalid device name".to_string())?;
            let mut error = [0i8; 256];
            (self.api.exec_command)(command.as_ptr(), error.as_mut_ptr(), error.len() as i32);
            (self.api.set_speed)(speed_khz);
            if (self.api.is_connected)() == 0 {
                let result = (self.api.connect)();
                if result < 0 {
                    return Err(format!("J-Link connect failed: {result}"));
                }
            }
            if (self.api.is_connected)() == 0 {
                return Err("J-Link target not connected".to_string());
            }
        }
        Ok(())
    }
}

impl Drop for JLink {
    fn drop(&mut self) {
        unsafe {
            if self.opened {
                (self.api.close)();
            }
            if !self.module.is_null() {
                FreeLibrary(self.module);
            }
            SetPriorityClass(GetCurrentProcess(), 0x0000_0020); // NORMAL_PRIORITY_CLASS
        }
        let _ = fs::remove_file(&self.temp_path);
    }
}

/// Windows 10+ high-resolution waitable timer (sub-millisecond wakeups without
/// permanent timeBeginPeriod hacks). Falls back to Sleep when unavailable.
struct HighResTimer {
    handle: *mut c_void,
}

impl HighResTimer {
    fn new() -> Option<Self> {
        unsafe {
            let handle = CreateWaitableTimerExW(
                std::ptr::null_mut(),
                std::ptr::null(),
                0x0000_0002, // CREATE_WAITABLE_TIMER_HIGH_RESOLUTION
                0x001F_0003, // TIMER_ALL_ACCESS
            );
            if handle.is_null() {
                None
            } else {
                Some(Self { handle })
            }
        }
    }

    /// Wait for `due_ns` nanoseconds relative from now (0 < due_ns <= 1s).
    fn wait_ns(&self, due_ns: u64) -> bool {
        let due_100ns = -((due_ns / 100).max(1) as i64);
        unsafe {
            // Never wait on a stale, unarmed event. Cap the kernel timeout
            // relative to this slice, not an unconditional 1000 ms.
            let timeout_ms = ((due_ns + 999_999) / 1_000_000 + 1) as u32;
            SetWaitableTimer(self.handle, &due_100ns, 0, None, std::ptr::null_mut(), 0) != 0
                && WaitForSingleObject(self.handle, timeout_ms) == 0
        }
    }
}

impl Drop for HighResTimer {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                CloseHandle(self.handle);
            }
        }
    }
}

/// Optional 1 ms system timer resolution request (winmm loaded lazily so a
/// missing library never breaks sampling). Released on Drop.
struct TimerResolution {
    module: *mut c_void,
    end_period: Option<unsafe extern "system" fn(u32) -> u32>,
}

impl TimerResolution {
    fn acquire() -> Option<Self> {
        unsafe {
            let wide: Vec<u16> = std::ffi::OsStr::new("winmm.dll")
                .encode_wide()
                .chain(std::iter::once(0))
                .collect();
            let module = LoadLibraryW(wide.as_ptr());
            if module.is_null() {
                return None;
            }
            let begin = GetProcAddress(module, b"timeBeginPeriod\0".as_ptr() as *const i8);
            let end = GetProcAddress(module, b"timeEndPeriod\0".as_ptr() as *const i8);
            if begin.is_null() {
                FreeLibrary(module);
                return None;
            }
            let begin_fn: unsafe extern "system" fn(u32) -> u32 =
                std::mem::transmute(begin);
            begin_fn(1);
            let end_period = if end.is_null() {
                None
            } else {
                Some(std::mem::transmute::<
                    *mut c_void,
                    unsafe extern "system" fn(u32) -> u32,
                >(end))
            };
            Some(Self {
                module,
                end_period,
            })
        }
    }
}

impl Drop for TimerResolution {
    fn drop(&mut self) {
        unsafe {
            if let Some(end) = self.end_period {
                end(1);
            }
            if !self.module.is_null() {
                FreeLibrary(self.module);
            }
        }
    }
}

#[derive(Clone, Copy)]
struct Clock {
    freq: i64,
    inv_freq: f64,
    ns_per_tick: f64,
}

impl Clock {
    fn new() -> Result<Self, String> {
        let mut value = LargeInteger { quad: 0 };
        if unsafe { QueryPerformanceFrequency(&mut value) } == 0 || value.quad <= 0 {
            return Err("QueryPerformanceFrequency failed".to_string());
        }
        let freq = value.quad;
        Ok(Self {
            freq,
            inv_freq: 1.0 / freq as f64,
            ns_per_tick: 1.0e9 / freq as f64,
        })
    }

    #[inline(always)]
    fn ticks(&self) -> i64 {
        let mut value = LargeInteger { quad: 0 };
        unsafe {
            QueryPerformanceCounter(&mut value);
        }
        value.quad
    }

    #[inline(always)]
    fn ticks_to_ns(&self, ticks: i64) -> u64 {
        if ticks <= 0 {
            0
        } else {
            (ticks as f64 * self.ns_per_tick) as u64
        }
    }

    fn ticks_to_secs(&self, ticks: i64) -> f64 {
        ticks as f64 * self.inv_freq
    }
}

fn wall_epoch_seconds() -> f64 {
    let mut ft = FileTime::zeroed();
    unsafe {
        GetSystemTimePreciseAsFileTime(&mut ft);
    }
    let ticks = (((ft.high as u64) << 32) | ft.low as u64) as f64;
    ticks / 10_000_000.0 - 11_644_473_600.0
}

/* ============================ Diagnostics ============================= */

const STATS_BUCKET_NS: u64 = 10_000; // 10 us
const STATS_BUCKETS: usize = 20_000; // up to 200 ms

#[derive(Clone)]
struct Hist {
    buckets: Vec<u32>,
    count: u64,
    sum_ns: f64,
    sumsq_ns: f64,
    max_ns: u64,
    over1: u64,
    over2: u64,
    over5: u64,
    over10: u64,
}

impl Hist {
    fn new() -> Self {
        Self {
            buckets: vec![0u32; STATS_BUCKETS],
            count: 0,
            sum_ns: 0.0,
            sumsq_ns: 0.0,
            max_ns: 0,
            over1: 0,
            over2: 0,
            over5: 0,
            over10: 0,
        }
    }

    #[inline(always)]
    fn record(&mut self, ns: u64) {
        let index = ((ns / STATS_BUCKET_NS) as usize).min(STATS_BUCKETS - 1);
        self.buckets[index] = self.buckets[index].saturating_add(1);
        self.count += 1;
        let value = ns as f64;
        self.sum_ns += value;
        self.sumsq_ns += value * value;
        if ns > self.max_ns {
            self.max_ns = ns;
        }
        if ns >= 1_000_000 {
            self.over1 += 1;
        }
        if ns >= 2_000_000 {
            self.over2 += 1;
        }
        if ns >= 5_000_000 {
            self.over5 += 1;
        }
        if ns >= 10_000_000 {
            self.over10 += 1;
        }
    }

    fn percentile_ns(&self, fraction: f64) -> f64 {
        if self.count == 0 {
            return 0.0;
        }
        let target = ((self.count as f64) * fraction).ceil() as u64;
        let mut seen = 0u64;
        for (index, &bucket) in self.buckets.iter().enumerate() {
            seen += bucket as u64;
            if seen >= target {
                return (index as f64 + 0.5) * STATS_BUCKET_NS as f64;
            }
        }
        self.max_ns as f64
    }

    fn summary(&self) -> String {
        let mean = if self.count > 0 {
            self.sum_ns / self.count as f64
        } else {
            0.0
        };
        let variance = if self.count > 0 {
            (self.sumsq_ns / self.count as f64 - mean * mean).max(0.0)
        } else {
            0.0
        };
        format!(
            "{{\"count\":{},\"p50_ms\":{:.4},\"p90_ms\":{:.4},\"p95_ms\":{:.4},\"p99_ms\":{:.4},\"p999_ms\":{:.4},\"max_ms\":{:.4},\"mean_ms\":{:.4},\"std_ms\":{:.4},\"over1ms\":{},\"over2ms\":{},\"over5ms\":{},\"over10ms\":{}}}",
            self.count,
            self.percentile_ns(0.50) / 1e6,
            self.percentile_ns(0.90) / 1e6,
            self.percentile_ns(0.95) / 1e6,
            self.percentile_ns(0.99) / 1e6,
            self.percentile_ns(0.999) / 1e6,
            self.max_ns as f64 / 1e6,
            mean / 1e6,
            variance.sqrt() / 1e6,
            self.over1,
            self.over2,
            self.over5,
            self.over10
        )
    }
}

const PHASE_CYCLE: usize = 0;
const PHASE_READ: usize = 1;
const PHASE_DECODE: usize = 2;
const PHASE_TABLE: usize = 3;
const PHASE_CONTROL: usize = 4;
const PHASE_SEND: usize = 5;
const PHASE_WAIT: usize = 6;
const PHASE_COUNT: usize = 7;

#[derive(Clone)]
struct Stats {
    enabled: bool,
    hists: [Hist; PHASE_COUNT],
    started_ticks: i64,
    export_interval_ticks: i64,
    next_export_ticks: i64,
    read_calls: u64,
    read_bytes: u64,
    read_retries: u64,
    read_errors: u64,
    table_reads: u64,
    table_bytes: u64,
    control_requests: u64,
    frames: u64,
    queue_capacity: usize,
    queue_depth: usize,
    queue_max_depth: usize,
    queue_overflow_frames: u64,
    queue_overflow_samples: u64,
    pool_exhausted: u64,
    deadline_misses: u64,
    deadline_miss_max_ns: u64,
    saved_wait_ticks: i64,
}

impl Stats {
    fn new(clock: &Clock, now: i64) -> Self {
        let path = env::var("MCU_SAMPLER_STATS").unwrap_or_default();
        let enabled = !path.is_empty();
        let interval = env::var("MCU_SAMPLER_STATS_INTERVAL")
            .ok()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|v| *v >= 0.2)
            .unwrap_or(1.5);
        let mut stats = Self {
            enabled,
            hists: std::array::from_fn(|_| Hist::new()),
            started_ticks: now,
            export_interval_ticks: (interval * clock.freq as f64) as i64,
            next_export_ticks: now + (interval * clock.freq as f64) as i64,
            read_calls: 0,
            read_bytes: 0,
            read_retries: 0,
            read_errors: 0,
            table_reads: 0,
            table_bytes: 0,
            control_requests: 0,
            frames: 0,
            queue_capacity: 0,
            queue_depth: 0,
            queue_max_depth: 0,
            queue_overflow_frames: 0,
            queue_overflow_samples: 0,
            pool_exhausted: 0,
            deadline_misses: 0,
            deadline_miss_max_ns: 0,
            saved_wait_ticks: 0,
        };
        if !enabled {
            // Avoid allocating histograms when diagnostics are disabled.
            for hist in stats.hists.iter_mut() {
                hist.buckets = Vec::new();
            }
        }
        stats
    }

    #[inline(always)]
    fn record(&mut self, phase: usize, ns: u64) {
        if self.enabled && !self.hists[phase].buckets.is_empty() {
            self.hists[phase].record(ns);
        }
    }

    fn build_json(&self, clock: &Clock, now: i64, channels: usize, blocks: usize) -> String {
        let elapsed = clock.ticks_to_secs(now - self.started_ticks).max(1e-9);
        let cycles = self.hists[PHASE_CYCLE].count;
        let mut out = String::with_capacity(4096);
        out.push_str("{\"engine\":\"rust-native-v2\",\"backend\":\"JLINK\",\"pid\":");
        out.push_str(&process::id().to_string());
        out.push_str(&format!(
            ",\"channels\":{},\"blocks\":{},\"uptime_s\":{:.3},\"cycles\":{},\"actual_hz\":{:.1},\"read_calls\":{},\"read_bytes\":{},\"avg_read_bytes\":{:.1},\"read_retries\":{},\"read_errors\":{},\"table_reads\":{},\"table_bytes\":{},\"control_requests\":{},\"frames\":{},\"queue_capacity\":{},\"queue_depth\":{},\"queue_max_depth\":{},\"queue_overflow_frames\":{},\"queue_overflow_samples\":{},\"pool_exhausted\":{},\"deadline_misses\":{},\"deadline_miss_max_ms\":{:.3},\"phases\":{{",
            channels,
            blocks,
            elapsed,
            cycles,
            cycles as f64 / elapsed,
            self.read_calls,
            self.read_bytes,
            if self.read_calls > 0 {
                self.read_bytes as f64 / self.read_calls as f64
            } else {
                0.0
            },
            self.read_retries,
            self.read_errors,
            self.table_reads,
            self.table_bytes,
            self.control_requests,
            self.frames,
            self.queue_capacity,
            self.queue_depth,
            self.queue_max_depth,
            self.queue_overflow_frames,
            self.queue_overflow_samples,
            self.pool_exhausted,
            self.deadline_misses,
            self.deadline_miss_max_ns as f64 / 1e6,
        ));
        let names = [
            "cycle",
            "read",
            "decode",
            "table",
            "control",
            "send",
            "wait",
        ];
        for index in 0..PHASE_COUNT {
            if index > 0 {
                out.push(',');
            }
            out.push('"');
            out.push_str(names[index]);
            out.push_str("\":");
            out.push_str(&self.hists[index].summary());
        }
        out.push_str("}}");
        out
    }
}

/* ============================ Config parse ============================ */

fn parse_u32(text: &str) -> Result<u32, String> {
    text.trim()
        .parse::<u32>()
        .map_err(|e| format!("bad number '{text}': {e}"))
}

fn parse_f64(text: &str) -> Result<f64, String> {
    text.trim()
        .parse::<f64>()
        .map_err(|e| format!("bad float '{text}': {e}"))
}

#[derive(Clone, Copy)]
enum DecodeKind {
    F32,
    F64,
    Int {
        bytes: u8,
        signed: bool,
    },
    Bit {
        bytes: u8,
        bits: u8,
        shift: u8,
        signed: bool,
    },
}

struct ChannelRuntime {
    block_index: usize,
    offset: usize,
    kind: DecodeKind,
}

struct RawChannel {
    #[allow(dead_code)]
    ch_idx: u32,
    #[allow(dead_code)]
    addr: u32,
    width: u32,
    is_float: bool,
    is_signed: bool,
    bit_size: i32,
    bit_shift: i32,
}

struct Member {
    offset: usize,
    channel_index: usize,
}

struct Block {
    start: u32,
    size: u32,
    buffer: Vec<u8>,
    members: Vec<Member>,
}

#[derive(Clone)]
struct TableRequest {
    id: u32,
    address: u32,
    size: u32,
    done: bool,
}

struct TableResult {
    id: u32,
    size: u32,
    data: [u8; TABLE_DATA_MAX],
}

impl TableResult {
    fn empty() -> Self {
        Self {
            id: 0,
            size: 0,
            data: [0u8; TABLE_DATA_MAX],
        }
    }
}

struct SamplerConfig {
    port: u16,
    dll: String,
    device: String,
    speed_khz: u32,
    interval: f64,
    table_path: String,
    control_path: String,
    control_out_path: String,
    record_path: String,
    channels: Vec<RawChannel>,
    blocks: Vec<Block>,
}

struct PendingBlock {
    start: u32,
    size: u32,
    member_count: usize,
}

fn read_config() -> Result<SamplerConfig, String> {
    let stdin = io::stdin();
    let mut port = 0u16;
    let mut dll = String::new();
    let mut device = "Cortex-M0".to_string();
    let mut speed_khz = 4000u32;
    let mut interval = 0.0f64;
    let mut table_path = String::new();
    let mut control_path = String::new();
    let mut control_out_path = String::new();
    let mut record_path = String::new();
    let mut channels: Vec<RawChannel> = Vec::new();
    let mut channel_count = 0usize;
    let mut blocks: Vec<Block> = Vec::new();
    let mut block_count = 0usize;
    let mut current_members: Vec<Member> = Vec::new();
    let mut current_target: Option<PendingBlock> = None;

    for line in stdin.lock().lines() {
        let raw = line.map_err(|e| e.to_string())?;
        let line = raw.trim();
        if line.is_empty() {
            break;
        }
        let (key, value) = match line.split_once('=') {
            Some(parts) => parts,
            None => continue,
        };
        let value = value.trim();
        match key {
            "port" => port = parse_u32(value)? as u16,
            "dll" => dll = value.to_string(),
            "device" => device = value.to_string(),
            "speed" => speed_khz = parse_u32(value)?,
            "interval" => interval = parse_f64(value)?,
            "table_path" => table_path = value.to_string(),
            "control_path" => control_path = value.to_string(),
            "control_out_path" => control_out_path = value.to_string(),
            "record_path" => record_path = value.to_string(),
            "nch" => {
                channel_count = parse_u32(value)? as usize;
                if channel_count == 0 || channel_count > MAX_CHANNELS {
                    return Err("invalid channel count".to_string());
                }
                channels.reserve(channel_count);
            }
            "ch" => {
                if channels.len() >= channel_count {
                    return Err("too many ch entries".to_string());
                }
                let parts: Vec<&str> = value.split(',').collect();
                if parts.len() != 7 {
                    return Err(format!("bad ch entry: {value}"));
                }
                let width = parse_u32(parts[2])?;
                let bit_size = parse_u32(parts[5])? as i32;
                let bit_shift = parse_u32(parts[6])? as i32;
                if width == 0 || width > 8 {
                    return Err(format!("unsupported channel width: {width}"));
                }
                if bit_size < 0 || bit_size > 64 || bit_shift < 0 || bit_shift >= 64 {
                    return Err("invalid bitfield metadata".to_string());
                }
                if bit_size > 0 && bit_shift + bit_size > 64 {
                    return Err("bitfield exceeds 64 bits".to_string());
                }
                channels.push(RawChannel {
                    ch_idx: parse_u32(parts[0])?,
                    addr: parse_u32(parts[1])?,
                    width,
                    is_float: parse_u32(parts[3])? != 0,
                    is_signed: parse_u32(parts[4])? != 0,
                    bit_size,
                    bit_shift,
                });
            }
            "nblocks" => {
                block_count = parse_u32(value)? as usize;
                if block_count == 0 || block_count > MAX_BLOCKS {
                    return Err("invalid block count".to_string());
                }
                blocks.reserve(block_count);
            }
            "block" => {
                if blocks.len() + usize::from(current_target.is_some()) >= block_count {
                    return Err("too many block entries".to_string());
                }
                if let Some(target) = current_target.take() {
                    if current_members.len() != target.member_count {
                        return Err("member count mismatch".to_string());
                    }
                    blocks.push(Block {
                        start: target.start,
                        size: target.size,
                        buffer: vec![0u8; target.size as usize],
                        members: std::mem::take(&mut current_members),
                    });
                }
                let parts: Vec<&str> = value.split(',').collect();
                if parts.len() != 3 {
                    return Err(format!("bad block entry: {value}"));
                }
                let start = parse_u32(parts[0])?;
                let size = parse_u32(parts[1])?;
                let members = parse_u32(parts[2])? as usize;
                if members == 0 || members > MAX_MEMBERS_PER_BLOCK || size == 0 || size > 65536 {
                    return Err("invalid block shape".to_string());
                }
                current_target = Some(PendingBlock {
                    start,
                    size,
                    member_count: members,
                });
                current_members = Vec::with_capacity(members);
            }
            "member" => {
                let target = current_target
                    .as_ref()
                    .ok_or_else(|| "member without block".to_string())?;
                if current_members.len() >= target.member_count {
                    return Err("too many member entries".to_string());
                }
                let parts: Vec<&str> = value.split(',').collect();
                if parts.len() != 2 {
                    return Err(format!("bad member entry: {value}"));
                }
                let offset = parse_u32(parts[0])? as usize;
                let channel_index = parse_u32(parts[1])? as usize;
                if channel_index >= channel_count || offset >= target.size as usize {
                    return Err("member out of range".to_string());
                }
                current_members.push(Member {
                    offset,
                    channel_index,
                });
            }
            _ => {}
        }
    }
    if let Some(target) = current_target.take() {
        if current_members.len() != target.member_count {
            return Err("member count mismatch at EOF".to_string());
        }
        blocks.push(Block {
            start: target.start,
            size: target.size,
            buffer: vec![0u8; target.size as usize],
            members: std::mem::take(&mut current_members),
        });
    }
    if port == 0
        || dll.is_empty()
        || channel_count == 0
        || blocks.len() != block_count
        || channels.len() != channel_count
    {
        return Err("incomplete sampler configuration".to_string());
    }
    let mut seen = vec![false; channel_count];
    for block in &blocks {
        for member in &block.members {
            if seen[member.channel_index] {
                return Err("duplicate channel member".to_string());
            }
            seen[member.channel_index] = true;
        }
    }
    if !seen.iter().all(|value| *value) {
        return Err("channel missing from read blocks".to_string());
    }
    Ok(SamplerConfig {
        port,
        dll,
        device,
        speed_khz,
        interval: interval.max(0.0),
        table_path,
        control_path,
        control_out_path,
        record_path,
        channels,
        blocks,
    })
}

fn compile_decoder(channel: &RawChannel, block_size: usize, location: (usize, usize)) -> Result<DecodeKind, String> {
    let (_, offset) = location;
    if offset + channel.width as usize > block_size {
        return Err("channel member exceeds block bounds".to_string());
    }
    let bytes = channel.width as u8;
    if channel.bit_size > 0 {
        return Ok(DecodeKind::Bit {
            bytes,
            bits: channel.bit_size as u8,
            shift: channel.bit_shift as u8,
            signed: channel.is_signed,
        });
    }
    if channel.is_float {
        if channel.width == 8 {
            return Ok(DecodeKind::F64);
        }
        if channel.width == 4 {
            return Ok(DecodeKind::F32);
        }
        return Err("unsupported float width".to_string());
    }
    Ok(DecodeKind::Int {
        bytes,
        signed: channel.is_signed,
    })
}

#[inline(always)]
fn decode_value(kind: DecodeKind, buffer: &[u8], offset: usize) -> f64 {
    match kind {
        DecodeKind::F32 => {
            let value = f32::from_le_bytes([
                buffer[offset],
                buffer[offset + 1],
                buffer[offset + 2],
                buffer[offset + 3],
            ]);
            value as f64
        }
        DecodeKind::F64 => f64::from_le_bytes([
            buffer[offset],
            buffer[offset + 1],
            buffer[offset + 2],
            buffer[offset + 3],
            buffer[offset + 4],
            buffer[offset + 5],
            buffer[offset + 6],
            buffer[offset + 7],
        ]),
        DecodeKind::Int { bytes, signed } => match (bytes, signed) {
            (1, false) => buffer[offset] as f64,
            (1, true) => (buffer[offset] as i8) as f64,
            (2, false) => u16::from_le_bytes([buffer[offset], buffer[offset + 1]]) as f64,
            (2, true) => (i16::from_le_bytes([buffer[offset], buffer[offset + 1]])) as f64,
            (4, false) => {
                u32::from_le_bytes([
                    buffer[offset],
                    buffer[offset + 1],
                    buffer[offset + 2],
                    buffer[offset + 3],
                ]) as f64
            }
            (4, true) => i32::from_le_bytes([
                buffer[offset],
                buffer[offset + 1],
                buffer[offset + 2],
                buffer[offset + 3],
            ]) as f64,
            (8, false) => u64::from_le_bytes([
                buffer[offset],
                buffer[offset + 1],
                buffer[offset + 2],
                buffer[offset + 3],
                buffer[offset + 4],
                buffer[offset + 5],
                buffer[offset + 6],
                buffer[offset + 7],
            ]) as f64,
            (8, true) => i64::from_le_bytes([
                buffer[offset],
                buffer[offset + 1],
                buffer[offset + 2],
                buffer[offset + 3],
                buffer[offset + 4],
                buffer[offset + 5],
                buffer[offset + 6],
                buffer[offset + 7],
            ]) as f64,
            _ => {
                let mut raw = 0u64;
                let mut i = 0usize;
                while i < bytes as usize {
                    raw |= (buffer[offset + i] as u64) << (8 * i);
                    i += 1;
                }
                if signed {
                    let bits = bytes as u64 * 8;
                    if bits < 64 && (raw & (1u64 << (bits - 1))) != 0 {
                        raw |= !0u64 << bits;
                    }
                    (raw as i64) as f64
                } else {
                    raw as f64
                }
            }
        },
        DecodeKind::Bit {
            bytes,
            bits,
            shift,
            signed,
        } => {
            let mut raw = 0u64;
            let mut i = 0usize;
            while i < bytes as usize {
                raw |= (buffer[offset + i] as u64) << (8 * i);
                i += 1;
            }
            let mask: u64 = if bits >= 64 {
                !0u64
            } else {
                (1u64 << bits) - 1
            };
            let mut value = ((raw >> shift) & mask) as i64;
            if signed && bits < 64 && (value & (1i64 << (bits - 1))) != 0 {
                value -= 1i64 << bits;
            }
            value as f64
        }
    }
}

/* ====================== Control / table / stats thread ================= */

struct ControlCmd {
    seq: u64,
    address: u32,
    size: u32,
}

struct StatsExport {
    snapshot: Stats,
    now_ticks: i64,
    channels: usize,
    blocks: usize,
}

struct SharedInner {
    commands: Vec<ControlCmd>,
    response: Option<String>,
    tables: Vec<TableRequest>,
    table_interval: f64,
    stats_export: Option<StatsExport>,
}

struct Shared {
    inner: Mutex<SharedInner>,
    ctl_pending: AtomicUsize,
    resp_pending: AtomicBool,
    table_version: AtomicU64,
    stats_pending: AtomicBool,
}

impl Shared {
    fn new() -> Self {
        Self {
            inner: Mutex::new(SharedInner {
                commands: Vec::new(),
                response: None,
                tables: Vec::new(),
                table_interval: 0.2,
                stats_export: None,
            }),
            ctl_pending: AtomicUsize::new(0),
            resp_pending: AtomicBool::new(false),
            table_version: AtomicU64::new(0),
            stats_pending: AtomicBool::new(false),
        }
    }
}

struct TableSnapshot {
    interval: f64,
    requests: Vec<TableRequest>,
}

fn parse_table_text(raw: &str) -> TableSnapshot {
    let mut interval = 0.2f64;
    let mut requests = Vec::new();
    for line in raw.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        if let Some(rest) = line.strip_prefix("interval ") {
            if let Ok(value) = rest.trim().parse::<f64>() {
                if value > 0.02 && value < 10.0 {
                    interval = value;
                }
            }
            continue;
        }
        let mut parts = line.split_whitespace();
        if let (Some(a), Some(b), Some(c), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        {
            if let (Ok(id), Ok(address), Ok(size)) = (
                a.parse::<u32>(),
                b.parse::<u32>(),
                c.parse::<u32>(),
            ) {
                if requests.len() < MAX_TABLE && size > 0 && size as usize <= TABLE_DATA_MAX {
                    requests.push(TableRequest {
                        id,
                        address,
                        size,
                        done: false,
                    });
                }
            }
        }
    }
    TableSnapshot { interval, requests }
}

fn same_table_requests(a: &[TableRequest], b: &[TableRequest]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b.iter()).all(|(x, y)| {
        x.id == y.id && x.address == y.address && x.size == y.size
    })
}

fn spawn_control_thread(
    shared: Arc<Shared>,
    clock: Clock,
    control_path: String,
    control_out_path: String,
    table_path: String,
    stats_path: String,
) {
    thread::spawn(move || {
        let control_active = !control_path.is_empty() && !control_out_path.is_empty();
        let table_active = !table_path.is_empty();
        let mut last_seq: u64 = 0;
        let mut next_control_check: i64 = 0;
        let mut control_fast_until: i64 = 0;
        let mut next_table_check: i64 = 0;
        let mut last_table: Vec<TableRequest> = Vec::new();
        let mut last_table_interval: f64 = 0.2;
        let ms_ticks = (clock.freq as f64 * 0.001) as i64;
        loop {
            let now = clock.ticks();
            // Write pending control response off the sampling thread.
            if shared.resp_pending.swap(false, Ordering::AcqRel) && control_active {
                let response = {
                    let mut guard = match shared.inner.lock() {
                        Ok(guard) => guard,
                        Err(poison) => poison.into_inner(),
                    };
                    guard.response.take()
                };
                if let Some(text) = response {
                    let _ = fs::write(&control_out_path, text.as_bytes());
                }
            }
            if shared.stats_pending.swap(false, Ordering::AcqRel) && !stats_path.is_empty() {
                let export = {
                    let mut guard = match shared.inner.lock() {
                        Ok(guard) => guard,
                        Err(poison) => poison.into_inner(),
                    };
                    guard.stats_export.take()
                };
                if let Some(export) = export {
                    let payload = export.snapshot.build_json(
                        &clock,
                        export.now_ticks,
                        export.channels,
                        export.blocks,
                    );
                    let _ = fs::write(&stats_path, payload.as_bytes());
                }
            }
            if control_active && now >= next_control_check {
                let fast = now < control_fast_until;
                next_control_check = now + if fast { ms_ticks } else { 20 * ms_ticks };
                if let Ok(raw) = fs::read_to_string(&control_path) {
                    let parts: Vec<&str> = raw.split_whitespace().collect();
                    if parts.len() == 4 && parts[1] == "R" {
                        if let (Ok(seq), Ok(address), Ok(size)) = (
                            parts[0].parse::<u64>(),
                            parts[2].parse::<u32>(),
                            parts[3].parse::<u32>(),
                        ) {
                            if seq > last_seq && size <= 4096 {
                                last_seq = seq;
                                control_fast_until = now + clock.freq; // 1 s fast polling
                                let mut guard = match shared.inner.lock() {
                                    Ok(guard) => guard,
                                    Err(poison) => poison.into_inner(),
                                };
                                guard.commands.push(ControlCmd {
                                    seq,
                                    address,
                                    size,
                                });
                                shared.ctl_pending.fetch_add(1, Ordering::Release);
                            }
                        }
                    }
                }
            }
            if table_active && now >= next_table_check {
                next_table_check = now + 100 * ms_ticks;
                if let Ok(raw) = fs::read_to_string(&table_path) {
                    let snapshot = parse_table_text(&raw);
                    let changed = !same_table_requests(&snapshot.requests, &last_table)
                        || (snapshot.interval - last_table_interval).abs() > 1e-9;
                    if changed {
                        last_table = snapshot.requests.clone();
                        last_table_interval = snapshot.interval;
                        let mut guard = match shared.inner.lock() {
                            Ok(guard) => guard,
                            Err(poison) => poison.into_inner(),
                        };
                        guard.tables = snapshot.requests;
                        guard.table_interval = snapshot.interval;
                        shared.table_version.fetch_add(1, Ordering::Release);
                    }
                }
            }
            let now2 = clock.ticks();
            let fast = now2 < control_fast_until;
            let sleep_ms = if fast { 0 } else { 2 };
            if sleep_ms > 0 {
                thread::sleep(Duration::from_millis(sleep_ms));
            } else {
                thread::sleep(Duration::from_micros(300));
            }
        }
    });
}


/* ============================== Frame IO ============================== */


/* ===================== Full-speed raw history recorder ===================== */

const RECORD_HEADER_MAGIC: u32 = 0x5752_434D; // 'MCRW'
const RECORD_CHUNK_MAGIC: u32 = 0x314B_4843;  // 'CHK1'
const RECORD_FOOTER_MAGIC: u32 = 0x3144_4E45; // 'END1'
const RECORD_VERSION: u32 = 1;
const RECORD_BATCH_CAPACITY: usize = 256;

fn crc32_update(mut crc: u32, data: &[u8]) -> u32 {
    for &byte in data {
        crc ^= byte as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    crc
}

struct RecordBatch {
    start_seq: u64,
    sample_count: usize,
    timestamps: Vec<f64>,
    values: Vec<f64>,
}

struct RecordState {
    batches: VecDeque<RecordBatch>,
    closed: bool,
    dropped_samples: u64,
    dropped_batches: u64,
}

struct RecordQueue {
    state: Mutex<RecordState>,
    ready: Condvar,
    capacity: usize,
    dropped_samples: AtomicU64,
    dropped_batches: AtomicU64,
}

impl RecordQueue {
    fn push(&self, batch: RecordBatch) {
        let mut state = match self.state.lock() {
            Ok(guard) => guard,
            Err(poison) => poison.into_inner(),
        };
        if state.batches.len() >= self.capacity {
            // Bounded recording backlog: never block the sampling thread.
            // Dropped data is counted and reflected in file footer/stats.
            state.dropped_samples += batch.sample_count as u64;
            state.dropped_batches += 1;
            self.dropped_samples.fetch_add(batch.sample_count as u64, Ordering::Relaxed);
            self.dropped_batches.fetch_add(1, Ordering::Relaxed);
            return;
        }
        state.batches.push_back(batch);
        drop(state);
        self.ready.notify_one();
    }
}

struct Recorder {
    produced: Arc<AtomicU64>,
    queue: Arc<RecordQueue>,
    join: Option<JoinHandle<()>>,
    path: String,
}

impl Recorder {
    fn start(path: &str, channel_count: usize, target_hz: f64, qpc_freq: u64) -> Result<Self, String> {
        let file = File::create(path).map_err(|e| format!("cannot create record file: {e}"))?;
        let mut writer = BufWriter::with_capacity(1024 * 1024, file);
        let start_wall = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        let record_bytes = 16u32 + (channel_count as u32) * 8u32;
        let mut header = Vec::with_capacity(64);
        header.extend_from_slice(&RECORD_HEADER_MAGIC.to_le_bytes());
        header.extend_from_slice(&RECORD_VERSION.to_le_bytes());
        header.extend_from_slice(&64u32.to_le_bytes());
        header.extend_from_slice(&(channel_count as u32).to_le_bytes());
        header.extend_from_slice(&record_bytes.to_le_bytes());
        // Flag 1: END1 reserved word contains the independent producer count.
        header.extend_from_slice(&1u32.to_le_bytes());
        header.extend_from_slice(&start_wall.to_le_bytes());
        header.extend_from_slice(&target_hz.to_le_bytes());
        header.extend_from_slice(&qpc_freq.to_le_bytes());
        header.extend_from_slice(&0u64.to_le_bytes());
        header.extend_from_slice(&0u64.to_le_bytes());
        writer
            .write_all(&header)
            .map_err(|e| format!("record header write failed: {e}"))?;
        writer
            .flush()
            .map_err(|e| format!("record header flush failed: {e}"))?;
        let queue = Arc::new(RecordQueue {
            state: Mutex::new(RecordState {
                batches: VecDeque::with_capacity(RECORD_BATCH_CAPACITY),
                closed: false,
                dropped_samples: 0,
                dropped_batches: 0,
            }),
            ready: Condvar::new(),
            capacity: RECORD_BATCH_CAPACITY,
            dropped_samples: AtomicU64::new(0),
            dropped_batches: AtomicU64::new(0),
        });
        let produced = Arc::new(AtomicU64::new(0));
        let final_count = produced.clone();
        let thread_queue = queue.clone();
        let channels = channel_count;
        let join = thread::spawn(move || {
            let mut payload: Vec<u8> = Vec::with_capacity(512 * (16 + channels * 8));
            let mut total_samples: u64 = 0;
            let mut chunks: u64 = 0;
            let mut checksum: u32 = 0xFFFF_FFFF;
            let mut write_error: Option<String> = None;
            loop {
                let batch = {
                    let mut state = match thread_queue.state.lock() {
                        Ok(guard) => guard,
                        Err(poison) => poison.into_inner(),
                    };
                    loop {
                        if let Some(batch) = state.batches.pop_front() {
                            break Some(batch);
                        }
                        if state.closed {
                            break None;
                        }
                        state = match thread_queue.ready.wait(state) {
                            Ok(guard) => guard,
                            Err(poison) => poison.into_inner(),
                        };
                    }
                };
                let Some(batch) = batch else {
                    break;
                };
                payload.clear();
                for sample in 0..batch.sample_count {
                    let seq = batch.start_seq + sample as u64;
                    payload.extend_from_slice(&seq.to_le_bytes());
                    payload.extend_from_slice(&batch.timestamps[sample].to_le_bytes());
                    let base = sample * channels;
                    for ch in 0..channels {
                        payload.extend_from_slice(&batch.values[base + ch].to_le_bytes());
                    }
                }
                let mut chunk_header = Vec::with_capacity(24);
                chunk_header.extend_from_slice(&RECORD_CHUNK_MAGIC.to_le_bytes());
                chunk_header.extend_from_slice(&(batch.sample_count as u32).to_le_bytes());
                chunk_header.extend_from_slice(&batch.start_seq.to_le_bytes());
                chunk_header.extend_from_slice(&(payload.len() as u32).to_le_bytes());
                chunk_header.extend_from_slice(&0u32.to_le_bytes());
                checksum = crc32_update(checksum, &chunk_header);
                checksum = crc32_update(checksum, &payload);
                if write_error.is_none() {
                    let result = writer
                        .write_all(&chunk_header)
                        .and_then(|_| writer.write_all(&payload));
                    if let Err(error) = result {
                        write_error = Some(error.to_string());
                        eprintln!("fast_sampler_rs: record write failed: {error}");
                    } else {
                        total_samples += batch.sample_count as u64;
                        chunks += 1;
                        if chunks % 4 == 0 {
                            if let Err(err) = writer.flush() {
                                write_error = Some(err.to_string());
                                eprintln!("fast_sampler_rs: record flush failed: {err}");
                            }
                        }
                    }
                }
            }
            if write_error.is_none() {
                let dropped_samples = thread_queue.dropped_samples.load(Ordering::Relaxed);
                let dropped_batches = thread_queue.dropped_batches.load(Ordering::Relaxed);
                let mut footer = Vec::with_capacity(48);
                footer.extend_from_slice(&RECORD_FOOTER_MAGIC.to_le_bytes());
                footer.extend_from_slice(&total_samples.to_le_bytes());
                footer.extend_from_slice(&dropped_samples.to_le_bytes());
                footer.extend_from_slice(&dropped_batches.to_le_bytes());
                footer.extend_from_slice(&chunks.to_le_bytes());
                footer.extend_from_slice(&(checksum ^ 0xFFFF_FFFF).to_le_bytes());
                footer.extend_from_slice(&final_count.load(Ordering::Acquire).to_le_bytes());
                if let Err(err) = writer.write_all(&footer)
                    .and_then(|_| writer.flush())
                    .and_then(|_| writer.get_ref().sync_data())
                {
                    eprintln!("fast_sampler_rs: record finalize failed: {err}");
                }
            }
        });
        Ok(Self {
            produced,
            queue,
            join: Some(join),
            path: path.to_string(),
        })
    }

    fn record(&self, start_seq: u64, sample_count: usize, timestamps: &[f64], values: &[f64]) {
        if sample_count == 0 {
            return;
        }
        self.queue.push(RecordBatch {
            start_seq,
            sample_count,
            timestamps: timestamps[..sample_count].to_vec(),
            values: values.to_vec(),
        });
    }
}

impl Drop for Recorder {
    fn drop(&mut self) {
        {
            let mut state = match self.queue.state.lock() {
                Ok(guard) => guard,
                Err(poison) => poison.into_inner(),
            };
            state.closed = true;
        }
        self.queue.ready.notify_all();
        if let Some(join) = self.join.take() {
            let _ = join.join();
        }
        let _ = &self.path;
    }
}

struct QueuedFrame {
    buffer: Vec<u8>,
    samples: usize,
}

struct QueueState {
    frames: VecDeque<QueuedFrame>,
    recycle: Vec<Vec<u8>>,
    closed: bool,
}

struct FrameQueue {
    state: Mutex<QueueState>,
    ready: Condvar,
    capacity: usize,
    pool_limit: usize,
    failed: AtomicBool,
    overflow_frames: AtomicU64,
    overflow_samples: AtomicU64,
    max_depth: AtomicUsize,
    pending_depth: AtomicUsize,
    pool_exhausted: AtomicU64,
    fallback_frame_bytes: usize,
}

impl FrameQueue {
    fn new(
        stream: TcpStream,
        capacity: usize,
        pool_size: usize,
        frame_bytes: usize,
    ) -> Result<Arc<Self>, String> {
        let _ = stream.set_write_timeout(None);
        let mut writer_stream = stream
            .try_clone()
            .map_err(|e| format!("cannot clone IPC stream: {e}"))?;
        let mut recycle = Vec::with_capacity(pool_size);
        for _ in 0..pool_size {
            recycle.push(Vec::with_capacity(frame_bytes));
        }
        let queue = Arc::new(Self {
            state: Mutex::new(QueueState {
                frames: VecDeque::with_capacity(capacity),
                recycle,
                closed: false,
            }),
            ready: Condvar::new(),
            capacity,
            pool_limit: pool_size,
            failed: AtomicBool::new(false),
            overflow_frames: AtomicU64::new(0),
            overflow_samples: AtomicU64::new(0),
            max_depth: AtomicUsize::new(0),
            pending_depth: AtomicUsize::new(0),
            pool_exhausted: AtomicU64::new(0),
            fallback_frame_bytes: frame_bytes,
        });
        let thread_queue = queue.clone();
        thread::spawn(move || {
            loop {
                let queued = {
                    let mut state = match thread_queue.state.lock() {
                        Ok(guard) => guard,
                        Err(poison) => poison.into_inner(),
                    };
                    loop {
                        if let Some(frame) = state.frames.pop_front() {
                            thread_queue.pending_depth.fetch_sub(1, Ordering::Relaxed);
                            break Some(frame);
                        }
                        if state.closed {
                            break None;
                        }
                        state = match thread_queue.ready.wait(state) {
                            Ok(guard) => guard,
                            Err(poison) => poison.into_inner(),
                        };
                    }
                };
                let Some(mut queued) = queued else {
                    break;
                };
                // Bounded backlog means a slow/stalled consumer can hold the
                // writer here for seconds without blocking the sampler.  No
                // socket timeout is used: a timed-out blocking send on Winsock
                // can have partially transferred bytes, and retrying would
                // duplicate stream data.  A closed/errored socket still fails
                // immediately and marks the writer failed.
                if writer_stream.write_all(&queued.buffer).is_err() {
                    thread_queue.failed.store(true, Ordering::Release);
                    break;
                }
                queued.buffer.clear();
                let mut state = match thread_queue.state.lock() {
                    Ok(guard) => guard,
                    Err(poison) => poison.into_inner(),
                };
                if state.recycle.len() < thread_queue.pool_limit {
                    state.recycle.push(queued.buffer);
                }
            }
        });
        Ok(queue)
    }

    fn take_buffer(&self) -> Vec<u8> {
        let buffer = {
            let mut state = match self.state.lock() {
                Ok(guard) => guard,
                Err(poison) => poison.into_inner(),
            };
            state.recycle.pop()
        };
        match buffer {
            Some(buffer) => buffer,
            None => {
                // Preallocated pool is sized for queue capacity + writer slot;
                // reaching here is tracked and should stay zero in normal runs.
                self.pool_exhausted.fetch_add(1, Ordering::Relaxed);
                Vec::with_capacity(self.fallback_frame_bytes)
            }
        }
    }

    /// Never blocks the sampling thread.  When the consumer is slower than
    /// production, the oldest queued frame is discarded and counted so the
    /// next frame's 64-bit sequence exposes an explicit, traceable gap.
    fn push_frame(&self, mut buffer: Vec<u8>, samples: usize) -> bool {
        let length = (buffer.len() - 4) as u32;
        buffer[0..4].copy_from_slice(&length.to_le_bytes());
        let mut state = match self.state.lock() {
            Ok(guard) => guard,
            Err(poison) => poison.into_inner(),
        };
        if state.frames.len() >= self.capacity {
            if let Some(old) = state.frames.pop_front() {
                self.overflow_frames.fetch_add(1, Ordering::Relaxed);
                self.overflow_samples
                    .fetch_add(old.samples as u64, Ordering::Relaxed);
                self.pending_depth.fetch_sub(1, Ordering::Relaxed);
                if state.recycle.len() < self.pool_limit {
                    state.recycle.push(old.buffer);
                }
            }
        }
        state.frames.push_back(QueuedFrame { buffer, samples });
        let depth = state.frames.len();
        self.pending_depth.store(depth, Ordering::Relaxed);
        let current_max = self.max_depth.load(Ordering::Relaxed);
        if depth > current_max {
            self.max_depth.store(depth, Ordering::Relaxed);
        }
        drop(state);
        self.ready.notify_one();
        true
    }
}

struct FrameWriter {
    queue: Arc<FrameQueue>,
}

impl FrameWriter {
    fn new(queue: Arc<FrameQueue>) -> Self {
        Self { queue }
    }

    #[allow(clippy::too_many_arguments)]
    fn send(
        &mut self,
        start_seq: u64,
        produced_total: u64,
        dropped_samples: u64,
        overflow_frames: u64,
        read_errors: u64,
        rate_hz: f64,
        sample_count: usize,
        channel_count: usize,
        timestamps: &[f64],
        values: &[f64],
        tables: &[TableResult],
        table_count: usize,
    ) -> io::Result<()> {
        if self.queue.failed.load(Ordering::Acquire) {
            return Err(io::Error::new(
                io::ErrorKind::BrokenPipe,
                "IPC writer failed",
            ));
        }
        let mut frame = self.queue.take_buffer();
        frame.clear();
        frame.extend_from_slice(&[0u8; 4]); // reserve payload length
        frame.extend_from_slice(&FRAME_MAGIC_V2.to_le_bytes());
        frame.extend_from_slice(&rate_hz.to_le_bytes());
        frame.extend_from_slice(&(sample_count as u32).to_le_bytes());
        frame.extend_from_slice(&(channel_count as u32).to_le_bytes());
        frame.extend_from_slice(&start_seq.to_le_bytes());
        frame.extend_from_slice(&produced_total.to_le_bytes());
        frame.extend_from_slice(&dropped_samples.to_le_bytes());
        frame.extend_from_slice(&overflow_frames.to_le_bytes());
        frame.extend_from_slice(&read_errors.to_le_bytes());
        for sample in 0..sample_count {
            frame.extend_from_slice(&timestamps[sample].to_le_bytes());
            let base = sample * channel_count;
            for channel in 0..channel_count {
                frame.extend_from_slice(&values[base + channel].to_le_bytes());
            }
        }
        frame.extend_from_slice(&(table_count as u32).to_le_bytes());
        for index in 0..table_count {
            let table = &tables[index];
            frame.extend_from_slice(&table.id.to_le_bytes());
            frame.extend_from_slice(&table.size.to_le_bytes());
            let size = table.size as usize;
            frame.extend_from_slice(&table.data[..size]);
        }
        self.queue.push_frame(frame, sample_count);
        Ok(())
    }
}

/* ================================ Main ================================ */

// Keep fractional phase on ordinary late wakes. If at least half a period
// is already gone, rebase instead of issuing several back-to-back reads.
fn advance_deadline(previous: i64, started: i64, step: i64) -> i64 {
    let base = if started - previous > step / 2 { started } else { previous };
    base + step
}

#[test]
fn late_start_does_not_trigger_a_burst() {
    assert_eq!(advance_deadline(5000, 5100, 5000), 10000);
    assert_eq!(advance_deadline(5000, 18442, 5000), 23442);
    assert_eq!(advance_deadline(23442, 23442, 5000), 28442);
    assert_eq!(advance_deadline(5000, 8100, 5000), 13100);
}

// Optional recorder for *actual start-to-start* gaps. Export only on shutdown;
// the sampler never opens a diagnostic file while polling the probe.
struct GapTrace {
    path: PathBuf,
    limit: i64,
    freq: i64,
    last: [i64; 7],
    rows: Vec<(u64, [i64; 8])>,
}

impl GapTrace {
    fn new(path: &str, freq: i64, period: f64) -> Option<Self> {
        if path.is_empty() || env::var("MCU_SAMPLER_TRACE_GAPS").as_deref() != Ok("1") {
            return None;
        }
        Some(Self {
            path: PathBuf::from(format!("{path}.gaps.csv")),
            limit: ((period + 0.002) * freq as f64) as i64,
            freq, last: [0; 7], rows: Vec::with_capacity(2048),
        })
    }

    fn begin(&mut self, seq: u64, now: i64) {
        if seq != 0 && now - self.last[0] >= self.limit && self.rows.len() < 2048 {
            let mut spans = [0; 8];
            spans[0] = now - self.last[0];
            for i in 1..7 {
                spans[i] = self.last[i] - self.last[i-1];
            }
            spans[7] = now - self.last[6];
            self.rows.push((seq - 1, spans));
        }
        self.last[0] = now;
    }

    fn save(&self) -> io::Result<()> {
        let mut file = BufWriter::new(File::create(&self.path)?);
        writeln!(file, "seq,gap_us,control_us,read_us,decode_us,table_us,send_us,wait_us,other_us")?;
        for (seq, spans) in &self.rows {
            write!(file, "{seq}")?;
            for ticks in spans {
                write!(file, ",{:.1}", *ticks as f64 * 1e6 / self.freq as f64)?;
            }
            writeln!(file)?;
        }
        file.flush()
    }
}

impl Drop for GapTrace {
    fn drop(&mut self) {
        if let Err(error) = self.save() {
            eprintln!("gap trace: {error}");
        }
    }
}

fn run() -> Result<(), String> {
    let config = read_config()?;
    let stream = TcpStream::connect(("127.0.0.1", config.port))
        .map_err(|e| format!("cannot connect to parent: {e}"))?;
    stream
        .set_nodelay(true)
        .map_err(|e| format!("cannot set TCP_NODELAY: {e}"))?;

    let clock = Clock::new()?;
    let mut wait_timer = HighResTimer::new();
    // 1 ms scheduler tick keeps the control/IPC helper threads responsive; the
    // sampling thread itself sleeps with the high-resolution timer above.
    let _timer_resolution = TimerResolution::acquire();
    unsafe {
        SetPriorityClass(GetCurrentProcess(), 0x0000_0080); // HIGH_PRIORITY_CLASS
    }
    let mut jlink = JLink::load(&config.dll)?;
    jlink.connect_target(&config.device, config.speed_khz)?;

    let channel_count = config.channels.len();
    let mut channel_location: Vec<(usize, usize)> = vec![(0, 0); channel_count];
    for (block_index, block) in config.blocks.iter().enumerate() {
        for member in &block.members {
            channel_location[member.channel_index] = (block_index, member.offset);
        }
    }
    let mut runtime_channels: Vec<ChannelRuntime> = Vec::with_capacity(channel_count);
    for (index, channel) in config.channels.iter().enumerate() {
        let (block_index, offset) = channel_location[index];
        let block_size = config.blocks[block_index].size as usize;
        let kind = compile_decoder(channel, block_size, (block_index, offset))?;
        runtime_channels.push(ChannelRuntime {
            block_index,
            offset,
            kind,
        });
    }
    let mut blocks = config.blocks;
    let block_count = blocks.len();

    let frame_capacity = 4
        + 4
        + 8
        + 4
        + 4
        + 5 * 8
        + FRAME_MAX_SAMPLES * (8 + channel_count * 8)
        + 4
        + MAX_TABLE * (8 + TABLE_DATA_MAX);
    // Bounded backlog: at most ~4 MB of queued frames, clamped 8..64 frames.
    let queue_capacity = ((4 * 1024 * 1024) / frame_capacity.max(1024)).clamp(8, 64);
    let pool_size = queue_capacity + 2;
    let queue = FrameQueue::new(stream, queue_capacity, pool_size, frame_capacity)?;
    let mut writer = FrameWriter::new(queue.clone());
    let mut produced_seq: u64 = 0;

    let shared = Arc::new(Shared::new());
    let stats_path = env::var("MCU_SAMPLER_STATS").unwrap_or_default();
    spawn_control_thread(
        shared.clone(),
        clock,
        config.control_path.clone(),
        config.control_out_path.clone(),
        config.table_path.clone(),
        stats_path,
    );

    let mut stats = Stats::new(&clock, clock.ticks());
    let mut timestamps = vec![0.0f64; FRAME_MAX_SAMPLES];
    let mut values = vec![0.0f64; FRAME_MAX_SAMPLES * channel_count];
    let mut table_results: Vec<TableResult> = (0..MAX_TABLE).map(|_| TableResult::empty()).collect();
    let mut table_scratch = vec![0u8; MAX_TABLE * TABLE_DATA_MAX];
    let mut active_requests: Vec<TableRequest> = Vec::new();
    let mut table_cursor = 0usize;
    let mut table_interval = 0.2f64;
    let mut local_table_version: u64 = 0;
    let mut control_seq: u64 = 0;
    let mut control_buffer = vec![0u8; 4096];
    let mut table_results_count;

    let wall_anchor = wall_epoch_seconds();
    let anchor_ticks = clock.ticks();
    let spans = |ticks: i64| ticks - anchor_ticks;
    let target_interval = config.interval;
    let interval_ticks_f = target_interval * clock.freq as f64;
    let ms_ticks = (clock.freq as f64 * 0.001).max(1.0) as i64;

    let mut last_send_ticks = anchor_ticks;
    let mut rate_window_start = anchor_ticks;
    let mut rate_rounds = 0u64;
    let mut next_deadline_ticks = anchor_ticks;
    let mut next_table_due = anchor_ticks;
    let mut batch_count = 0usize;
    let mut deadline_accum = 0.0f64;
    // Best CPU/jitter compromise measured on Windows 11 (docs/13): sub-1.5 ms
    // periods use a narrow 150 us spin window; longer periods keep 350 us.
    // Adaptive spin growth was removed: timer wake lateness grew it to 1.5 ms
    // and doubled high-rate CPU usage.
    let spin_override = env::var("MCU_SAMPLER_SPIN_NS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .map(|value| value.min(2_000_000));
    let spin_ns: u64 = spin_override.unwrap_or(
        if target_interval > 0.0 && target_interval <= 0.0015 {
            150_000
        } else {
            350_000
        },
    );
    let mut wait_start_ticks: i64;
    let mut trace = GapTrace::new(&config.record_path, clock.freq, target_interval);
    let recorder = if config.record_path.is_empty() {
        None
    } else {
        Some(Recorder::start(
            &config.record_path,
            channel_count,
            if target_interval > 0.0 { 1.0 / target_interval } else { 0.0 },
            clock.freq as u64,
        )?)
    };

    // Do not elevate disk, IPC or DLL helper threads. A single notch above
    // their priority leaves system real-time levels untouched.
    if env::var("MCU_SAMPLER_THREAD_BOOST").as_deref() != Ok("0") {
        unsafe { SetThreadPriority(GetCurrentThread(), 1); }
    }
    loop {
        let cycle_ticks = clock.ticks();
        if let Some(t) = &mut trace { t.begin(produced_seq, cycle_ticks); }
        let cycle_start_for_stats = if stats.enabled {
            Some(clock.ticks())
        } else {
            None
        };
        if writer.queue.failed.load(Ordering::Acquire) {
            // Parent closed the IPC socket during a normal stop: flush any
            // not-yet-sent batch into the raw recorder before exiting so no
            // successfully sampled group is lost at shutdown.
            if batch_count > 0 {
                if let Some(rec) = recorder.as_ref() {
                    let pending_start = produced_seq.saturating_sub(batch_count as u64);
                    rec.record(pending_start, batch_count, &timestamps, &values);
                }
            }
            return Err("IPC writer failed".to_string());
        }

        /* ---- P0/P2 control requests (rare, user initiated) ---- */
        let control_t0 = clock.ticks();
        if shared.ctl_pending.load(Ordering::Acquire) > 0 {
            let commands = {
                let mut guard = match shared.inner.lock() {
                    Ok(guard) => guard,
                    Err(poison) => poison.into_inner(),
                };
                shared.ctl_pending.store(0, Ordering::Release);
                std::mem::take(&mut guard.commands)
            };
            for command in commands {
                control_seq = control_seq.max(command.seq);
                let size = command.size as usize;
                if size == 0 || size > control_buffer.len() {
                    continue;
                }
                control_buffer[..size].fill(0);
                let result = jlink.read_block(
                    command.address,
                    command.size,
                    control_buffer.as_mut_ptr() as *mut c_void,
                );
                let mut response = String::with_capacity(16 + size * 2);
                if result == size as i32 {
                    let _ = write!(response, "{} OK ", command.seq);
                    for byte in &control_buffer[..size] {
                        let _ = write!(response, "{:02x}", byte);
                    }
                } else {
                    let _ = write!(response, "{} ERR {}", command.seq, result);
                }
                response.push('\n');
                let mut guard = match shared.inner.lock() {
                    Ok(guard) => guard,
                    Err(poison) => poison.into_inner(),
                };
                guard.response = Some(response);
                shared.resp_pending.store(true, Ordering::Release);
                stats.control_requests += 1;
            }
        }
        let _ = control_seq;
        if stats.enabled {
            stats.record(
                PHASE_CONTROL,
                clock.ticks_to_ns(clock.ticks() - control_t0),
            );
        }

        /* ---- Sync table request snapshot when the control thread updates it ---- */
        let version = shared.table_version.load(Ordering::Acquire);
        if version != local_table_version {
            let guard = match shared.inner.lock() {
                Ok(guard) => guard,
                Err(poison) => poison.into_inner(),
            };
            local_table_version = version;
            table_interval = guard.table_interval;
            let previous = &active_requests;
            let mut next_requests = Vec::with_capacity(guard.tables.len());
            for request in &guard.tables {
                let done = previous
                    .iter()
                    .find(|old| old.address == request.address && old.size == request.size)
                    .map(|old| old.done)
                    .unwrap_or(false);
                next_requests.push(TableRequest {
                    id: request.id,
                    address: request.address,
                    size: request.size,
                    done,
                });
            }
            let changed = !same_table_requests(&active_requests, &next_requests);
            active_requests = next_requests;
            if changed {
                table_cursor = 0;
            }
        }

        /* ---- Read all precompiled memory blocks ---- */
        let read_t0 = clock.ticks();
        for block in blocks.iter_mut() {
            let pointer = block.buffer.as_mut_ptr() as *mut c_void;
            let mut attempts = 0u32;
            let result = loop {
                attempts += 1;
                stats.read_calls += 1;
                stats.read_bytes += block.size as u64;
                let result = jlink.read_block(block.start, block.size, pointer);
                if result == block.size as i32 {
                    break result;
                }
                if attempts >= 3 {
                    stats.read_errors += 1;
                    return Err(format!(
                        "J-Link ReadMem error {result} at 0x{:08X} after {attempts} attempts",
                        block.start
                    ));
                }
                stats.read_retries += 1;
                thread::sleep(Duration::from_millis(1));
            };
            let _ = result;
        }
        if stats.enabled {
            stats.record(PHASE_READ, clock.ticks_to_ns(clock.ticks() - read_t0));
        }

        /* ---- Decode all channels from precompiled descriptors ---- */
        let decode_t0 = clock.ticks();
        let base_index = batch_count * channel_count;
        for (channel_index, channel) in runtime_channels.iter().enumerate() {
            values[base_index + channel_index] = decode_value(
                channel.kind,
                &blocks[channel.block_index].buffer,
                channel.offset,
            );
        }
        timestamps[batch_count] = wall_anchor + clock.ticks_to_secs(spans(cycle_ticks));
        batch_count += 1;
        produced_seq += 1;
        if let Some(rec) = recorder.as_ref() {
            rec.produced.store(produced_seq, Ordering::Relaxed);
        }
        rate_rounds += 1;
        if stats.enabled {
            stats.record(PHASE_DECODE, clock.ticks_to_ns(clock.ticks() - decode_t0));
        }

        /* ---- Deadline bookkeeping (integer QPC ticks) ---- */
        if target_interval > 0.0 {
            deadline_accum += interval_ticks_f;
            let step = deadline_accum.round() as i64;
            deadline_accum -= step as f64;
            next_deadline_ticks = advance_deadline(next_deadline_ticks, cycle_ticks, step);
        }

        /* ---- Low-rate table reads: strict waveform priority + time budget ---- */
        let table_t0 = clock.ticks();
        table_results_count = 0;
        if !active_requests.is_empty() && cycle_ticks >= next_table_due {
            let request_total = active_requests.len();
            let mut cursor = table_cursor % request_total;
            let base_cursor = cursor;
            let mut total_bytes = 0u32;
            while table_results_count < 8 && total_bytes < 1024 {
                if target_interval == 0.0 && table_results_count > 0 {
                    break;
                }
                if target_interval > 0.0 {
                    let remaining_future = next_deadline_ticks - clock.ticks();
                    if (remaining_future as f64) < 0.00035 * clock.freq as f64 {
                        break;
                    }
                }
                let request_index = cursor % request_total;
                let (address, size, id) = {
                    let request = &active_requests[request_index];
                    (request.address, request.size, request.id)
                };
                let scratch_offset = table_results_count * TABLE_DATA_MAX;
                stats.table_reads += 1;
                stats.table_bytes += size as u64;
                let result = jlink.read_block(
                    address,
                    size,
                    unsafe { table_scratch.as_mut_ptr().add(scratch_offset) } as *mut c_void,
                );
                if result != size as i32 {
                    table_results_count = 0;
                    break;
                }
                let target = &mut table_results[table_results_count];
                target.id = id;
                target.size = size;
                let size_usize = size as usize;
                target.data[..size_usize]
                    .copy_from_slice(&table_scratch[scratch_offset..scratch_offset + size_usize]);
                active_requests[request_index].done = true;
                table_results_count += 1;
                total_bytes = total_bytes.saturating_add(size);
                cursor += 1;
                if cursor - base_cursor >= request_total {
                    break;
                }
            }
            if table_results_count == 0 {
                // First-read guarantee for newly visible table fields.
                let mut scanned = 0usize;
                let mut cursor = table_cursor % request_total;
                // Never force eight extra USB transactions into a saturated cycle.
                while table_results_count == 0 && scanned < request_total {
                    let index = cursor % request_total;
                    cursor += 1;
                    scanned += 1;
                    if active_requests[index].done {
                        continue;
                    }
                    let (address, size, id) = {
                        let request = &active_requests[index];
                        (request.address, request.size, request.id)
                    };
                    if size > 8 {
                        continue;
                    }
                    let scratch_offset = table_results_count * TABLE_DATA_MAX;
                    stats.table_reads += 1;
                    stats.table_bytes += size as u64;
                    let result = jlink.read_block(
                        address,
                        size,
                        unsafe { table_scratch.as_mut_ptr().add(scratch_offset) } as *mut c_void,
                    );
                    if result != size as i32 {
                        table_results_count = 0;
                        break;
                    }
                    let target = &mut table_results[table_results_count];
                    target.id = id;
                    target.size = size;
                    let size_usize = size as usize;
                    target.data[..size_usize].copy_from_slice(
                        &table_scratch[scratch_offset..scratch_offset + size_usize],
                    );
                    active_requests[index].done = true;
                    table_results_count += 1;
                }
                if table_results_count > 0 {
                    table_cursor = cursor % request_total;
                }
            }
            if !active_requests.is_empty() {
                // Spread first values over cycles instead of delaying each
                // unseen row by an entire table refresh interval.
                let delay = if table_results_count != 0 && active_requests.iter().any(|r| !r.done) {
                    table_interval.min(0.005)
                } else {
                    table_interval
                };
                next_table_due = clock.ticks() + (delay * clock.freq as f64) as i64;
            }
        }
        if stats.enabled {
            stats.record(PHASE_TABLE, clock.ticks_to_ns(clock.ticks() - table_t0));
        }

        let table_end = if trace.is_some() { clock.ticks() } else { table_t0 };
        /* ---- Rate window ---- */
        let mut rate_value = 0.0f64;
        let since_rate = clock.ticks() - rate_window_start;
        if since_rate >= clock.freq / 2 {
            rate_value = rate_rounds as f64 / clock.ticks_to_secs(since_rate);
            rate_rounds = 0;
            rate_window_start = clock.ticks();
        }
        if batch_count >= FRAME_MAX_SAMPLES
            || clock.ticks() - last_send_ticks >= 20 * ms_ticks
            || rate_value > 0.0
            || table_results_count > 0
        {
            let send_t0 = clock.ticks();
            let start_seq = produced_seq.saturating_sub(batch_count as u64);
            if let Some(rec) = recorder.as_ref() {
                rec.record(
                    start_seq,
                    batch_count,
                    &timestamps,
                    &values,
                );
            }
            writer
                .send(
                    start_seq,
                    produced_seq,
                    writer.queue.overflow_samples.load(Ordering::Relaxed),
                    writer.queue.overflow_frames.load(Ordering::Relaxed),
                    stats.read_errors,
                    rate_value,
                    batch_count,
                    channel_count,
                    &timestamps,
                    &values,
                    &table_results,
                    table_results_count,
                )
                .map_err(|e| format!("frame send failed: {e}"))?;
            let send_ticks = clock.ticks() - send_t0;
            stats.frames += 1;
            if stats.enabled {
                stats.record(PHASE_SEND, clock.ticks_to_ns(send_ticks));
            }
            batch_count = 0;
            last_send_ticks = cycle_ticks;
        }

        /* ---- Adaptive deadline pacing ---- */
        wait_start_ticks = clock.ticks();
        if target_interval > 0.0 && wait_start_ticks < next_deadline_ticks {
            loop {
                let now = clock.ticks();
                if now >= next_deadline_ticks {
                    break;
                }
                // Service urgent control read while waiting for the next sample.
                if shared.ctl_pending.load(Ordering::Acquire) > 0 {
                    let commands = {
                        let mut guard = match shared.inner.lock() {
                            Ok(guard) => guard,
                            Err(poison) => poison.into_inner(),
                        };
                        shared.ctl_pending.store(0, Ordering::Release);
                        std::mem::take(&mut guard.commands)
                    };
                    for command in commands {
                        let size = command.size as usize;
                        if size == 0 || size > control_buffer.len() {
                            continue;
                        }
                        control_buffer[..size].fill(0);
                        let result = jlink.read_block(
                            command.address,
                            command.size,
                            control_buffer.as_mut_ptr() as *mut c_void,
                        );
                        let mut response = String::with_capacity(16 + size * 2);
                        if result == size as i32 {
                            let _ = write!(response, "{} OK ", command.seq);
                            for byte in &control_buffer[..size] {
                                let _ = write!(response, "{:02x}", byte);
                            }
                        } else {
                            let _ = write!(response, "{} ERR {}", command.seq, result);
                        }
                        response.push('\n');
                        let mut guard = match shared.inner.lock() {
                            Ok(guard) => guard,
                            Err(poison) => poison.into_inner(),
                        };
                        guard.response = Some(response);
                        shared.resp_pending.store(true, Ordering::Release);
                        stats.control_requests += 1;
                    }
                }
                // Heartbeat to keep parent watchdog alive during long waits.
                let since_last = now - last_send_ticks;
                if since_last >= 20 * ms_ticks {
                    // Zero-sample frame: its sequence anchor is the next
                    // not-yet-sent sample (pending batch samples are sent
                    // afterwards), otherwise the parser would see a gap.
                    writer
                        .send(
                            produced_seq.saturating_sub(batch_count as u64),
                            produced_seq,
                            writer.queue.overflow_samples.load(Ordering::Relaxed),
                            writer.queue.overflow_frames.load(Ordering::Relaxed),
                            stats.read_errors,
                            0.0,
                            0,
                            channel_count,
                            &timestamps,
                            &values,
                            &table_results,
                            0,
                        )
                        .map_err(|e| format!("heartbeat send failed: {e}"))?;
                    last_send_ticks = now;
                }
                // Servicing control requests and heartbeat sends may already
                // have consumed the entire remaining budget.
                let remaining_ticks = next_deadline_ticks - clock.ticks();
                if remaining_ticks <= 0 {
                    break;
                }
                let remaining_ns = clock.ticks_to_ns(remaining_ticks);
                if let Some(timer) = wait_timer.as_ref() {
                    if remaining_ns > spin_ns + 120_000 {
                        if !timer.wait_ns(remaining_ns - spin_ns) {
                            wait_timer = None;
                            continue;
                        }
                        let after_sleep = clock.ticks();
                        if after_sleep > next_deadline_ticks {
                            let late_ns = clock.ticks_to_ns(after_sleep - next_deadline_ticks);
                            if late_ns > 100_000 {
                                stats.saved_wait_ticks = stats.saved_wait_ticks.max(late_ns as i64);
                            }
                        }
                        continue;
                    }
                } else if remaining_ns > spin_ns + 1_000_000 {
                    let sleep_ns = remaining_ns - spin_ns;
                    let sleep_ms = (sleep_ns / 1_000_000) as u32;
                    if sleep_ms > 0 {
                        unsafe {
                            Sleep(sleep_ms);
                        }
                        continue;
                    }
                }
                std::hint::spin_loop();
            }
        }
        if stats.enabled {
            stats.record(PHASE_WAIT, clock.ticks_to_ns(clock.ticks() - wait_start_ticks));
        }

        /* ---- Deadline miss accounting ---- */
        let after_cycle = clock.ticks();
        if let Some(t) = &mut trace {
            t.last = [cycle_ticks, read_t0, decode_t0, table_t0, table_end,
                      wait_start_ticks, after_cycle];
        }
        if target_interval > 0.0 && after_cycle > next_deadline_ticks {
            let late_ns = clock.ticks_to_ns(after_cycle - next_deadline_ticks);
            if late_ns > 100_000 {
                stats.deadline_misses += 1;
                if late_ns > stats.deadline_miss_max_ns {
                    stats.deadline_miss_max_ns = late_ns;
                }
            }
        }

        if stats.enabled {
            let cycle_ns = clock.ticks_to_ns(clock.ticks() - cycle_start_for_stats.unwrap_or(cycle_ticks));
            stats.record(PHASE_CYCLE, cycle_ns);
        }

        /* ---- Low-frequency diagnostic export (off hot path write) ---- */
        if stats.enabled {
            let now = clock.ticks();
            if now >= stats.next_export_ticks {
                stats.next_export_ticks = now + stats.export_interval_ticks;
                let mut snapshot = stats.clone();
                snapshot.queue_capacity = writer.queue.capacity;
                snapshot.queue_depth = writer.queue.pending_depth.load(Ordering::Relaxed);
                snapshot.queue_max_depth = writer.queue.max_depth.load(Ordering::Relaxed);
                snapshot.queue_overflow_frames = writer.queue.overflow_frames.load(Ordering::Relaxed);
                snapshot.queue_overflow_samples = writer.queue.overflow_samples.load(Ordering::Relaxed);
                snapshot.pool_exhausted = writer.queue.pool_exhausted.load(Ordering::Relaxed);
                let mut guard = match shared.inner.lock() {
                    Ok(guard) => guard,
                    Err(poison) => poison.into_inner(),
                };
                guard.stats_export = Some(StatsExport {
                    snapshot,
                    now_ticks: now,
                    channels: channel_count,
                    blocks: block_count,
                });
                shared.stats_pending.store(true, Ordering::Release);
            }
        }
    }
}

fn main() {
    if let Err(error) = run() {
        eprintln!("fast_sampler_rs: {error}");
        process::exit(1);
    }
}
