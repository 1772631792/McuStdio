"""Full-speed raw history recording (.mcraw) created by the Rust sampler child.

File layout (little endian):
  header 64 B : u32 magic 'MCRW', u32 version, u32 header_size, u32 channels,
                u32 record_bytes, u32 flags, f64 start_wall_unix,
                f64 target_hz, u64 qpc_freq, u64 reserved0, u64 reserved1
  chunk       : u32 magic 'CHK1', u32 sample_count, u64 start_seq,
                u32 payload_len, u32 reserved, payload
  payload     : sample_count * (u64 seq, f64 timestamp_unix, f64 value[channels])
  footer 48 B : u32 magic 'END1', u64 total_samples, u64 dropped_samples,
                u64 dropped_batches, u64 chunks, u32 crc32, u64 produced (flags & 1, else reserved)
A missing footer marks an abruptly interrupted recording; chunks up to EOF are
still readable and reported as incomplete.
"""

from __future__ import annotations

import json
import math
import os
import struct
from statistics import median
import time

HEADER_MAGIC = 0x5752434D
CHUNK_MAGIC = 0x314B4843
FOOTER_MAGIC = 0x31444E45
VERSION = 1
HEADER_STRUCT = struct.Struct("<6I2d3Q")
CHUNK_STRUCT = struct.Struct("<IIQII")
FOOTER_STRUCT = struct.Struct("<IQQQQIQ")


def write_sidecar(path, metadata):
    temp = str(path) + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, ensure_ascii=False, indent=2)
    os.replace(temp, str(path) + ".json")


def read_sidecar(path):
    try:
        with open(str(path) + ".json", "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _crc32_update(crc, data):
    # Pure Python bitwise CRC is slow for large payloads; use zlib if present.
    try:
        import zlib
        return zlib.crc32(data, crc) & 0xFFFFFFFF
    except Exception:
        for byte in data:
            crc ^= byte
            for _ in range(8):
                crc = (crc >> 1) ^ (0xEDB88320 if crc & 1 else 0)
        return crc & 0xFFFFFFFF


def gap_threshold_ms(intervals):
    """Only flag gaps far outside the measured raw cadence, never pixel spacing."""
    positive = [float(dt) for dt in intervals if dt > 0 and math.isfinite(dt)]
    if len(positive) < 4:
        return math.inf
    return max(5.0, 2.0 * median(positive))


class RawHistoryReader:
    def __init__(self, path):
        self.path = str(path)
        self.metadata = read_sidecar(path)
        self.header = {}
        self._channels = list(self.metadata.get("channels") or [])
        self.footer = None
        self.complete = False
        # All channels of a live snapshot must see the same complete chunks.
        self.snapshot_bytes = os.path.getsize(path)
        self._parse_header()

    def _parse_header(self):
        with open(self.path, "rb") as handle:
            raw = handle.read(HEADER_STRUCT.size)
        if len(raw) < HEADER_STRUCT.size:
            raise ValueError("raw history header too short")
        (magic, version, header_size, channels, record_bytes, flags,
         start_wall, target_hz, qpc_freq, reserved0, reserved1) = HEADER_STRUCT.unpack(raw)
        if magic != HEADER_MAGIC:
            raise ValueError("not an MCRW raw history file")
        if version != VERSION:
            raise ValueError(f"unsupported raw history version {version}")
        if not 1 <= channels <= 4096 or header_size < HEADER_STRUCT.size:
            raise ValueError("invalid raw channel count or header length")
        if record_bytes != 16 + channels * 8:
            raise ValueError("raw history record size mismatch")
        self.header = {
            "version": version,
            "header_size": header_size,
            "channel_count": channels,
            "record_bytes": record_bytes,
            "flags": flags,
            "start_wall": start_wall,
            "target_hz": target_hz,
            "qpc_freq": qpc_freq,
        }
        if len(self._channels) != channels:
            # Sidecar missing/partial: build generic channel placeholders.
            self._channels = [
                {"index": index, "path": f"ch{index}", "type": "float", "addr": "0x0"}
                for index in range(channels)
            ]

    def channel_defs(self):
        return list(self._channels)

    def channel_index(self, variable):
        for index, channel in enumerate(self._channels):
            if channel.get("path") == variable or channel.get("name") == variable:
                return index
        return None

    def iter_chunks(self, verify_crc=False):
        self.footer, self.complete = None, False
        record_bytes = int(self.header["record_bytes"])
        sample_fmt = struct.Struct("<Qd" + "d" * int(self.header["channel_count"]))
        crc = 0
        with open(self.path, "rb") as handle:
            handle.seek(int(self.header.get("header_size", 64)))
            while handle.tell() + CHUNK_STRUCT.size <= self.snapshot_bytes:
                chunk_header = handle.read(CHUNK_STRUCT.size)
                if len(chunk_header) < CHUNK_STRUCT.size:
                    break
                magic, sample_count, start_seq, payload_len, _reserved = CHUNK_STRUCT.unpack(chunk_header)
                if magic == FOOTER_MAGIC:
                    # Footer is 48 B; CHUNK_STRUCT already consumed its first 24 B.
                    if handle.tell() + FOOTER_STRUCT.size - CHUNK_STRUCT.size > self.snapshot_bytes:
                        break
                    rest = handle.read(FOOTER_STRUCT.size - CHUNK_STRUCT.size)
                    if len(rest) == FOOTER_STRUCT.size - CHUNK_STRUCT.size:
                        footer_raw = chunk_header + rest
                        (fm, total, dropped, dropped_batches, chunks, checksum, _res) = FOOTER_STRUCT.unpack(footer_raw)
                        self.footer = {
                            "total_samples": total,
                            "produced_samples": _res if self.header["flags"] & 1 else None,
                            "dropped_samples": dropped,
                            "dropped_batches": dropped_batches,
                            "chunks": chunks,
                            "crc32": checksum,
                        }
                        self.complete = True
                        if verify_crc:
                            self.footer["crc_ok"] = (checksum == crc)
                    break
                if magic != CHUNK_MAGIC:
                    # Unexpected trailing bytes: incomplete/aborted file tail.
                    break
                if payload_len != sample_count * record_bytes:
                    break
                if handle.tell() + payload_len > self.snapshot_bytes:
                    break
                payload = handle.read(payload_len)
                if len(payload) < payload_len:
                    # Truncated last chunk is not yielded.
                    break
                if verify_crc:
                    crc = _crc32_update(crc, chunk_header)
                    crc = _crc32_update(crc, payload)
                yield start_seq, sample_count, payload, sample_fmt

    def summary(self, verify_crc=False):
        sample_count = 0
        first_seq = None
        last_seq_end = None
        expected = 0
        gap_samples = 0
        gap_events = 0
        duplicates = 0
        first_time = None
        last_time = None
        chunks = 0
        for start_seq, count, payload, sample_fmt in self.iter_chunks(verify_crc=verify_crc):
            chunks += 1
            if count <= 0:
                continue
            if first_seq is None:
                first_seq = start_seq
            if start_seq > expected:
                gap_samples += start_seq - expected
                gap_events += 1
                expected = start_seq + count
            elif start_seq < expected:
                duplicates += min(expected - start_seq, count)
                if start_seq + count > expected:
                    expected = start_seq + count
            else:
                expected += count
            last_seq_end = start_seq + count
            # Timestamp first/last without unpacking all values.
            record_bytes = int(self.header["record_bytes"])
            if first_time is None:
                first_time = struct.unpack_from("<d", payload, 8)[0]
            last_time = struct.unpack_from("<d", payload, (count - 1) * record_bytes + 8)[0]
            sample_count += count
        footer = self.footer or {}
        produced = footer.get("produced_samples")
        valid = (self.complete and footer.get("crc_ok", True)
                 and footer.get("total_samples") == sample_count
                 and footer.get("chunks") == chunks
                 and not (gap_samples or duplicates or footer.get("dropped_samples"))
                 and (produced is None or produced == sample_count))
        return {
            "verified": bool(valid and verify_crc and produced is not None),
            "produced_samples": produced,
            "path": self.path,
            "complete": bool(valid),
            "footer": self.footer,
            "chunks": chunks,
            "sample_count": sample_count,
            "channel_count": int(self.header["channel_count"]),
            "record_bytes": int(self.header["record_bytes"]),
            "first_seq": first_seq,
            "last_seq_end": last_seq_end,
            "gap_samples": gap_samples,
            "gap_events": gap_events,
            "duplicate_samples": duplicates,
            "first_time": first_time,
            "last_time": last_time,
            "start_wall": self.header.get("start_wall"),
            "target_hz": self.header.get("target_hz"),
            "sidecar": self.metadata,
            "file_size": os.path.getsize(self.path),
        }

    def start_time_epoch(self):
        value = self.metadata.get("start_time_epoch")
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
        return float(self.header.get("start_wall") or 0.0)

    def iter_variable(self, variable, start_ms=None, end_ms=None, start_time_epoch=None):
        channel = self.channel_index(variable)
        if channel is None:
            return
        base_time = self.start_time_epoch() if start_time_epoch is None else float(start_time_epoch)
        for _start_seq, _count, payload, sample_fmt in self.iter_chunks(False):
            if start_ms is not None and _count:
                last = struct.unpack_from("<d", payload, len(payload) - sample_fmt.size + 8)[0]
                if (last - base_time) * 1000 < start_ms:
                    continue
            for record in sample_fmt.iter_unpack(payload):
                rel_ms = (record[1] - base_time) * 1000.0
                if start_ms is not None and rel_ms < start_ms:
                    continue
                if end_ms is not None and rel_ms > end_ms:
                    return
                yield rel_ms, record[2 + channel]

    def read_variable(self, variable, start_ms=None, end_ms=None, start_time_epoch=None, max_samples=None):
        rows = []
        for stamp, value in self.iter_variable(variable, start_ms, end_ms, start_time_epoch):
            rows.append((stamp, value))
            if max_samples is not None and len(rows) >= max_samples:
                break
        return rows

    def envelope_variable(self, variable, start_ms, end_ms, max_points=4096,
                          start_time_epoch=None, mark_gaps=False):
        """Pixel-like min/max envelope preserving chronological first-occurrence order."""
        if max_points <= 1:
            max_points = 2
        span = max(1e-9, float(end_ms) - float(start_ms))
        buckets = {}
        last_point = None
        gaps = {}
        limit = math.inf
        if mark_gaps:
            # Estimate on original timestamps, including when zoomed into a gap.
            head = self.read_variable(variable, start_time_epoch=start_time_epoch, max_samples=129)
            limit = gap_threshold_ms(b[0] - a[0] for a, b in zip(head, head[1:]))
        for stamp, value in self.iter_variable(variable, start_ms, end_ms, start_time_epoch):
            if not math.isfinite(value):
                continue
            previous, last_point = last_point, (stamp, value)
            index = int((stamp - start_ms) / span * max_points)
            if index < 0:
                index = 0
            elif index >= max_points:
                index = max_points - 1
            if previous and stamp - previous[0] > limit:
                # Bound memory even for long, heavily interrupted captures.
                if index not in gaps or stamp - previous[0] > gaps[index][0]:
                    gaps[index] = (stamp - previous[0], previous, last_point)
            entry = buckets.get(index)
            if entry is None:
                buckets[index] = [stamp, value, stamp, value, stamp, value]  # first, min, max
            else:
                if value < entry[3]:
                    entry[2], entry[3] = stamp, value
                if value > entry[5]:
                    entry[4], entry[5] = stamp, value
        out = []
        for index in sorted(buckets):
            stamp0, v0, tmin, vmin, tmax, vmax = buckets[index]
            candidates = [(stamp0, v0), (tmin, vmin), (tmax, vmax)]
            # Preserve true chronological order inside each pixel bucket and
            # drop duplicate points; never reorder min/max by value.
            seen = set()
            for stamp, value in sorted(candidates, key=lambda item: item[0]):
                key = (round(stamp, 9), value)
                if key in seen:
                    continue
                seen.add(key)
                out.append((stamp, value))
        if last_point is not None and out[-1] != last_point:
            out.append(last_point)
        if gaps:
            points = dict(out)
            for _, left, right in gaps.values():
                points[left[0]] = left[1]
                points[(left[0] + right[0]) / 2] = math.nan
                points[right[0]] = right[1]
            return sorted(points.items())
        return out

    def export_csv(self, output_path, start_ms=None, end_ms=None, variables=None, start_time_epoch=None):
        channels = self.channel_defs()
        selected = list(range(len(channels)))
        if variables:
            selected = [channels.index(c) for c in channels if c.get("path") in variables]
            if not selected:
                raise ValueError("none of the requested variables exist in raw recording")
        base_time = self.start_time_epoch() if start_time_epoch is None else float(start_time_epoch)
        written = 0
        with open(output_path, "w", encoding="utf-8", newline="") as handle:
            header = ["time_ms"] + [channels[i].get("path", f"ch{i}") for i in selected]
            import csv
            writer = csv.writer(handle)
            writer.writerow(header)
            for _start_seq, _count, payload, sample_fmt in self.iter_chunks(False):
                for record in sample_fmt.iter_unpack(payload):
                    rel_ms = (record[1] - base_time) * 1000.0
                    if start_ms is not None and rel_ms < start_ms:
                        continue
                    if end_ms is not None and rel_ms > end_ms:
                        continue
                    writer.writerow([repr(rel_ms)] + [repr(record[2 + i]) for i in selected])
                    written += 1
        return written


def create_session_metadata(record_path, session_id, profile_id, start_time_epoch,
                            channels, target_hz, swd_khz, elf_path, elf_sha256,
                            backend="JLINK", engine_id="", recording_id=""):
    metadata = {
        "format": "MCRW-v1",
        "recording_id": recording_id,
        "session_id": str(session_id),
        "profile_id": int(profile_id),
        "start_time_epoch": float(start_time_epoch),
        "created_at": time.time(),
        "target_hz": float(target_hz),
        "swd_khz": int(swd_khz),
        "elf_path": str(elf_path),
        "elf_sha256": str(elf_sha256),
        "backend": backend,
        "engine": engine_id,
        "channels": list(channels),
    }
    write_sidecar(record_path, metadata)
    return metadata
