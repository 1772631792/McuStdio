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
//! Memory safety: all buffers are preallocated `Vec`/fixed arrays; every byte
//! extraction is bounds checked; J-Link DLL handle, private temp DLL copy,
//! Winsock/TCP stream, timer resolution and process pause are released through
//! RAII `Drop` implementations on every normal or error exit.

use std::env;
use std::ffi::{c_void, CStr, CString};
use std::fmt::Write as FmtWrite;
use std::fs;
use std::io::{self, BufRead, Write};
use std::net::TcpStream;
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MAX_CHANNELS: usize = 64;
const MAX_BLOCKS: usize = 128;
const MAX_MEMBERS_PER_BLOCK: usize = 64;
const MAX_TABLE: usize = 512;
const FRAME_MAX_SAMPLES: usize = 512;
const TABLE_DATA_MAX: usize = 16;
const FRAME_MAGIC: u32 = 0x4653_4D50; // 'FSMP'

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
unsafe extern "system" {
    fn LoadLibraryW(path: *const u16) -> *mut c_void;
    fn GetProcAddress(module: *mut c_void, name: *const i8) -> *mut c_void;
    fn FreeLibrary(module: *mut c_void) -> i32;
    fn GetCurrentProcess() -> *mut c_void;
    fn SetPriorityClass(process: *mut c_void, priority: u32) -> i32;
    fn QueryPerformanceFrequency(out: *mut LargeInteger) -> i32;
    fn QueryPerformanceCounter(out: *mut LargeInteger) -> i32;
    fn GetSystemTimePreciseAsFileTime(out: *mut FileTime);
    fn Sleep(milliseconds: u32);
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
            let candidate = temp_dir.join(format!(
                "mcu_jlink_rs_{pid}_{nanos}_{attempt}.dll"
            ));
            if candidate.exists() {
                continue;
            }
            if fs::copy(source, &candidate).is_ok() {
                temp_path = Some(candidate);
                break;
            }
        }
        let temp_path = temp_path
            .ok_or_else(|| "cannot create private J-Link DLL copy".to_string())?;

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

        unsafe fn resolve<T: Copy>(
            module: *mut c_void,
            name: &[u8],
        ) -> Result<T, String> {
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

    fn connect_target(&mut self, device: &str, speed_khz: u32) -> Result<(), String> {
        unsafe {
            (self.api.select_usb)(0);
            let open_error = (self.api.open_ex)(
                Some(jlink_log_callback),
                Some(jlink_error_callback),
            );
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
        }
        let _ = fs::remove_file(&self.temp_path);
    }
}

#[derive(Clone, Copy)]
struct Qpc {
    freq: f64,
}

impl Qpc {
    fn new() -> Result<Self, String> {
        let mut value = LargeInteger { quad: 0 };
        if unsafe { QueryPerformanceFrequency(&mut value) } == 0 || value.quad <= 0 {
            return Err("QueryPerformanceFrequency failed".to_string());
        }
        Ok(Self {
            freq: value.quad as f64,
        })
    }

    fn now(&self) -> f64 {
        let mut value = LargeInteger { quad: 0 };
        unsafe {
            QueryPerformanceCounter(&mut value);
        }
        value.quad as f64 / self.freq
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

fn parse_u32(text: &str) -> Result<u32, String> {
    text.trim().parse::<u32>().map_err(|e| format!("bad number '{text}': {e}"))
}

fn parse_f64(text: &str) -> Result<f64, String> {
    text.trim().parse::<f64>().map_err(|e| format!("bad float '{text}': {e}"))
}

struct Channel {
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
    channels: Vec<Channel>,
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
    let mut channels: Vec<Channel> = Vec::new();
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
            "port" => {
                port = parse_u32(value)? as u16;
            }
            "dll" => dll = value.to_string(),
            "device" => device = value.to_string(),
            "speed" => speed_khz = parse_u32(value)?,
            "interval" => interval = parse_f64(value)?,
            "table_path" => table_path = value.to_string(),
            "control_path" => control_path = value.to_string(),
            "control_out_path" => control_out_path = value.to_string(),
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
                channels.push(Channel {
                    ch_idx: parse_u32(parts[0])?,
                    addr: parse_u32(parts[1])?,
                    width: parse_u32(parts[2])?,
                    is_float: parse_u32(parts[3])? != 0,
                    is_signed: parse_u32(parts[4])? != 0,
                    bit_size: parse_u32(parts[5])? as i32,
                    bit_shift: parse_u32(parts[6])? as i32,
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
                if members == 0 || members > MAX_MEMBERS_PER_BLOCK || size == 0 {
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
    if port == 0 || dll.is_empty() || channel_count == 0 || blocks.len() != block_count || channels.len() != channel_count {
        return Err("incomplete sampler configuration".to_string());
    }
    // Ensure every channel appears in exactly one block for fast decoding.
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
        channels,
        blocks,
    })
}

fn decode_channel(channel: &Channel, buffer: &[u8], offset: usize) -> Result<f64, String> {
    let width = channel.width as usize;
    if width == 0 || width > 8 || offset.checked_add(width).map_or(true, |end| end > buffer.len()) {
        return Err("channel read out of buffer bounds".to_string());
    }
    let mut raw: u64 = 0;
    for i in 0..width {
        raw |= (buffer[offset + i] as u64) << (8 * i);
    }
    if channel.bit_size > 0 {
        let bits = channel.bit_size as u32;
        if bits > 64 || channel.bit_shift < 0 || channel.bit_shift as u32 >= 64 {
            return Err("invalid bitfield metadata".to_string());
        }
        let mask: u64 = if bits >= 64 { !0u64 } else { (1u64 << bits) - 1 };
        let mut value = ((raw >> channel.bit_shift) & mask) as i64;
        if channel.is_signed && bits < 64 && (value & (1i64 << (bits - 1))) != 0 {
            value -= 1i64 << bits;
        }
        return Ok(value as f64);
    }
    if channel.is_float {
        if width == 8 {
            return Ok(f64::from_bits(raw));
        }
        return Ok(f32::from_bits(raw as u32) as f64);
    }
    if channel.is_signed {
        let bits = width * 8;
        let mut bits_value = raw;
        if bits < 64 && (bits_value & (1u64 << (bits - 1))) != 0 {
            bits_value |= !0u64 << bits;
        }
        return Ok((bits_value as i64) as f64);
    }
    Ok(raw as f64)
}

fn parse_table_file(path: &str) -> Option<(Vec<TableRequest>, f64)> {
    if path.is_empty() {
        return None;
    }
    let raw = fs::read_to_string(path).ok()?;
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
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() == 3 {
            if let (Ok(id), Ok(address), Ok(size)) = (
                parts[0].parse::<u32>(),
                parts[1].parse::<u32>(),
                parts[2].parse::<u32>(),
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
    Some((requests, interval))
}

struct FrameWriter {
    stream: TcpStream,
    frame: Vec<u8>,
}

impl FrameWriter {
    fn new(stream: TcpStream, channel_count: usize) -> Self {
        let capacity = 4 + 8 + 4 + 4
            + FRAME_MAX_SAMPLES * (8 + channel_count * 8)
            + 4
            + MAX_TABLE * (8 + TABLE_DATA_MAX);
        Self {
            stream,
            frame: Vec::with_capacity(capacity),
        }
    }

    fn send(
        &mut self,
        rate_hz: f64,
        sample_count: usize,
        channel_count: usize,
        timestamps: &[f64],
        values: &[f64],
        tables: &[TableResult],
        table_count: usize,
    ) -> io::Result<()> {
        let frame = &mut self.frame;
        frame.clear();
        frame.extend_from_slice(&[0u8; 4]); // reserve payload length
        frame.extend_from_slice(&FRAME_MAGIC.to_le_bytes());
        frame.extend_from_slice(&rate_hz.to_le_bytes());
        frame.extend_from_slice(&(sample_count as u32).to_le_bytes());
        frame.extend_from_slice(&(channel_count as u32).to_le_bytes());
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
        let length = (frame.len() - 4) as u32;
        frame[0..4].copy_from_slice(&length.to_le_bytes());
        self.stream.write_all(frame)
    }
}

fn run() -> Result<(), String> {
    let config = read_config()?;
    let stream = TcpStream::connect(("127.0.0.1", config.port))
        .map_err(|e| format!("cannot connect to parent: {e}"))?;
    stream
        .set_nodelay(true)
        .map_err(|e| format!("cannot set TCP_NODELAY: {e}"))?;

    let qpc = Qpc::new()?;
    let mut jlink = JLink::load(&config.dll)?;
    jlink.connect_target(&config.device, config.speed_khz)?;
    unsafe {
        SetPriorityClass(GetCurrentProcess(), 0x0000_0080); // HIGH_PRIORITY_CLASS
    }

    let channel_count = config.channels.len();
    let mut channel_location: Vec<(usize, usize)> = vec![(0, 0); channel_count];
    for (block_index, block) in config.blocks.iter().enumerate() {
        for member in &block.members {
            channel_location[member.channel_index] = (block_index, member.offset);
        }
    }
    let mut blocks = config.blocks;
    let channels = config.channels;

    let mut writer = FrameWriter::new(stream, channel_count);
    let mut timestamps = vec![0.0f64; FRAME_MAX_SAMPLES];
    let mut values = vec![0.0f64; FRAME_MAX_SAMPLES * channel_count];
    let mut table_results: Vec<TableResult> = (0..MAX_TABLE).map(|_| TableResult::empty()).collect();
    let mut table_scratch = vec![0u8; MAX_TABLE * TABLE_DATA_MAX];
    let mut active_requests: Vec<TableRequest> = Vec::new();
    let mut control_seq: u64 = 0;
    let mut control_next_check = 0.0f64;
    let mut table_cursor = 0usize;
    let mut table_interval = 0.2f64;
    let mut next_table_due = 0.0f64;
    let mut next_table_check = 0.0f64;

    let wall_anchor = wall_epoch_seconds();
    let perf_anchor = qpc.now();
    let mut last_send = perf_anchor;
    let mut rate_window_start = perf_anchor;
    let mut rate_rounds = 0u32;
    let mut next_deadline = perf_anchor;
    let mut batch_count = 0usize;
    let target_interval = config.interval;
    let control_path = config.control_path.clone();
    let control_out_path = config.control_out_path.clone();
    let service_control = move |last_seq: &mut u64, next_check: &mut f64| {
        if control_path.is_empty() || control_out_path.is_empty() {
            return;
        }
        let now = qpc.now();
        if now < *next_check {
            return;
        }
        *next_check = now + 0.002;
        // Command file exists only while a layout read is pending; idle
        // sampling pays a single cheap metadata check, not a file read/open.
        if !Path::new(&control_path).exists() {
            return;
        }
        let raw = match fs::read_to_string(&control_path) {
            Ok(text) => text,
            Err(_) => return,
        };
        let _ = fs::remove_file(&control_path);
        let parts: Vec<&str> = raw.split_whitespace().collect();
        if parts.len() != 4 || parts[1] != "R" {
            return;
        }
        let seq = match parts[0].parse::<u64>() {
            Ok(value) => value,
            Err(_) => return,
        };
        if seq <= *last_seq {
            return;
        }
        *last_seq = seq;
        let address = match parts[2].parse::<u32>() {
            Ok(value) => value,
            Err(_) => return,
        };
        let size = match parts[3].parse::<u32>() {
            Ok(value) => value as usize,
            Err(_) => return,
        };
        if size > 65536 {
            return;
        }
        let mut buffer = vec![0u8; size];
        let result = unsafe {
            (jlink.api.read_mem)(address, size as u32, buffer.as_mut_ptr() as *mut c_void)
        };
        let mut response = String::new();
        if result == 0 || result == size as i32 {
            let _ = write!(response, "{seq} OK ");
            for byte in &buffer {
                let _ = write!(response, "{byte:02x}");
            }
        } else {
            let _ = write!(response, "{seq} ERR {result}");
        }
        response.push('\n');
        let temp = format!("{control_out_path}.tmp.{}", seq);
        if fs::write(&temp, response.as_bytes()).is_ok() {
            let mut stored = false;
            for _ in 0..20 {
                if fs::rename(&temp, &control_out_path).is_ok() {
                    stored = true;
                    break;
                }
                thread::sleep(Duration::from_micros(300));
            }
            if !stored {
                let _ = fs::write(&control_out_path, response.as_bytes());
                let _ = fs::remove_file(&temp);
            }
        }
    };

    loop {
        let cycle_start = qpc.now();
        let timestamp = wall_anchor + (cycle_start - perf_anchor);
        for block in blocks.iter_mut() {
            let pointer = block.buffer.as_mut_ptr() as *mut c_void;
            let result = unsafe { (jlink.api.read_mem)(block.start, block.size, pointer) };
            if result != 0 && result != block.size as i32 {
                return Err(format!(
                    "J-Link ReadMem error {result} at 0x{:08X}",
                    block.start
                ));
            }
        }
        for channel_index in 0..channel_count {
            let (block_index, offset) = channel_location[channel_index];
            values[batch_count * channel_count + channel_index] =
                decode_channel(&channels[channel_index], &blocks[block_index].buffer, offset)?;
        }
        timestamps[batch_count] = timestamp;
        batch_count += 1;
        rate_rounds = rate_rounds.wrapping_add(1);

        if target_interval > 0.0 {
            next_deadline += target_interval;
            if next_deadline <= cycle_start && cycle_start - next_deadline > target_interval {
                next_deadline = cycle_start;
            }
        }
        service_control(&mut control_seq, &mut control_next_check);
        let mut rate_value = 0.0f64;
        if cycle_start - rate_window_start >= 0.5 {
            rate_value = rate_rounds as f64 / (cycle_start - rate_window_start);
            rate_rounds = 0;
            rate_window_start = cycle_start;
        }

        // Table request file is polled at <= 10 Hz.
        let now = qpc.now();
        if !config.table_path.is_empty() && now >= next_table_check {
            next_table_check = now + 0.1;
            if let Some((parsed, interval)) = parse_table_file(&config.table_path) {
                let mut changed = parsed.len() != active_requests.len();
                if !changed {
                    for (index, request) in parsed.iter().enumerate() {
                        let old = &active_requests[index];
                        if old.id != request.id
                            || old.address != request.address
                            || old.size != request.size
                        {
                            changed = true;
                            break;
                        }
                    }
                }
                let mut carried = parsed;
                for request in carried.iter_mut() {
                    if let Some(old) = active_requests
                        .iter()
                        .find(|old| old.address == request.address && old.size == request.size)
                    {
                        request.done = old.done;
                    }
                }
                if changed {
                    active_requests = carried;
                    table_cursor = 0;
                } else {
                    // Keep existing done flags (already unchanged) when same list.
                    for (new, old) in active_requests.iter_mut().zip(carried.iter()) {
                        new.done = new.done || old.done;
                    }
                }
                table_interval = interval;
            }
        }

        let mut table_payload_count = 0usize;
        let now = qpc.now();
        if !active_requests.is_empty() && now >= next_table_due {
            let request_total = active_requests.len();
            let mut cursor = table_cursor % request_total;
            let base_cursor = cursor;
            let mut total_bytes = 0u32;
            while table_payload_count < 8 && total_bytes < 1024 {
                if target_interval > 0.0 {
                    if next_deadline - qpc.now() < 0.00035 {
                        break;
                    }
                }
                let request_index = cursor % request_total;
                let (address, size, id) = {
                    let request = &active_requests[request_index];
                    (request.address, request.size, request.id)
                };
                let scratch_offset = table_payload_count * TABLE_DATA_MAX;
                let result = unsafe {
                    (jlink.api.read_mem)(
                        address,
                        size,
                        table_scratch.as_mut_ptr().add(scratch_offset) as *mut c_void,
                    )
                };
                if result != 0 && result != size as i32 {
                    table_payload_count = 0;
                    break;
                }
                let result = &mut table_results[table_payload_count];
                result.id = id;
                result.size = size;
                let size = size as usize;
                result.data[..size]
                    .copy_from_slice(&table_scratch[scratch_offset..scratch_offset + size]);
                active_requests[request_index].done = true;
                table_payload_count += 1;
                total_bytes = total_bytes.saturating_add(size as u32);
                cursor += 1;
                if cursor - base_cursor >= request_total {
                    break;
                }
            }
            if table_payload_count == 0 {
                // First-read guarantee: new visible fields get their initial
                // value even when waveform polling is saturated; afterwards
                // saturated mode keeps strict waveform priority.
                let mut scanned = 0usize;
                let mut bytes = 0u32;
                let mut cursor = table_cursor % request_total;
                while table_payload_count < 8 && bytes < 1024 && scanned < request_total {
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
                    let scratch_offset = table_payload_count * TABLE_DATA_MAX;
                    let result = unsafe {
                        (jlink.api.read_mem)(
                            address,
                            size,
                            table_scratch.as_mut_ptr().add(scratch_offset) as *mut c_void,
                        )
                    };
                    if result != 0 && result != size as i32 {
                        table_payload_count = 0;
                        break;
                    }
                    let target = &mut table_results[table_payload_count];
                    target.id = id;
                    target.size = size;
                    let size_usize = size as usize;
                    target.data[..size_usize].copy_from_slice(
                        &table_scratch[scratch_offset..scratch_offset + size_usize],
                    );
                    active_requests[index].done = true;
                    table_payload_count += 1;
                    bytes += size;
                }
                if table_payload_count > 0 {
                    table_cursor = cursor % request_total;
                }
            }
            if !active_requests.is_empty() {
                next_table_due = qpc.now() + table_interval;
            }
        }

        if batch_count >= FRAME_MAX_SAMPLES
            || cycle_start - last_send >= 0.02
            || rate_value > 0.0
            || table_payload_count > 0
        {
            writer
                .send(
                    rate_value,
                    batch_count,
                    channel_count,
                    &timestamps,
                    &values,
                    &table_results,
                    table_payload_count,
                )
                .map_err(|e| format!("frame send failed: {e}"))?;
            batch_count = 0;
            last_send = cycle_start;
        }

        if target_interval > 0.0 {
            // Match the C child pacing exactly: no timeBeginPeriod, plain
            // millisecond Sleep truncated like (DWORD)(ms), 1.5 ms final spin
            // and a 20 ms heartbeat.  This keeps Rust/C rates identical.
            loop {
                let now = qpc.now();
                if now >= next_deadline {
                    break;
                }
                service_control(&mut control_seq, &mut control_next_check);
                if now - last_send >= 0.02 {
                    writer
                        .send(0.0, 0, channel_count, &timestamps, &values, &table_results, 0)
                        .map_err(|e| format!("heartbeat send failed: {e}"))?;
                    last_send = now;
                }
                let remaining = next_deadline - now;
                if remaining > 0.0015 {
                    let sleep_ms = ((remaining - 0.0015) * 1000.0).min(4.0);
                    if sleep_ms > 0.0 {
                        unsafe {
                            Sleep(sleep_ms as u32);
                        }
                    }
                } else {
                    std::hint::spin_loop();
                }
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
