#!/usr/bin/env python3
"""GoPro telemetry overlay subtitle generator (HERO6 tested design).

Reads the GPMF telemetry track (gpmd) directly from a GoPro MP4 with
pure Python stdlib -- no ffmpeg, no pip packages needed -- and writes
an .ass subtitle file that renders as a telemetry panel overlay
(shutter speed / shutter angle / ISO / white balance / GPS / gyro ...)
in any player that supports ASS subtitles (mpv, VLC, MPC-HC, PotPlayer),
or burns it into a new video with ffmpeg (--burn).

Why .ass and not .srt: ASS carries position, font, size and a
semi-transparent background box, so it looks like a telemetry overlay
instead of dialogue subtitles. .srt is also available (--format srt),
but players decide its position/style themselves.

Typical use (Windows):
    py gopro_telemetry_overlay.py GX010440.MP4
    -> GX010440.ass   (put it next to the video, same base name;
                       most players load it automatically)

Gyroflow workflow: Gyroflow exports lose the GPMF track, so generate
the .ass from the ORIGINAL GoPro MP4, then rename/copy it to match
the Gyroflow-exported file name. If you trimmed frames in Gyroflow,
shift with --offset (seconds, negative = telemetry starts earlier).

Fields (--fields, comma separated):
    shutter   SHUT exposure time, shown as 1/120s (+ shutter angle
              when the frame rate is known; turns orange when the
              angle exceeds --slow-angle, default 200 degrees --
              handy for checking a 180-degree shutter cap)
    iso       ISOE sensor ISO (falls back to ISOG gain on HERO5)
    wb        WBAL white-balance colour temperature (K) plus
              WRGB RGB gains when present, e.g. "WB 5500K  RGB
              1.85/1.00/1.62"
    gps       GPS5 speed (km/h) + altitude (m); needs GPS on
    gpspos    GPS5 latitude/longitude (opt-in only)
    gyro      GYRO magnitude (deg/s)
    gyroaxes  GYRO per-axis (deg/s), labelled in file order z,x,y
              (HERO6 STNM is "Gyroscope (z,x,y)", not x,y,z)
    accel     ACCL magnitude (g)
    accelaxes ACCL per-axis (g), file order up/down, right/left,
              forward/back per the HERO6 STNM
    temp      TMPC sensor temperature (C)
Default: shutter,iso,wb  (missing streams are skipped quietly)

Other options:
    --list            list every GPMF stream in the file and exit
    --format ass|srt|both
    --csv             also write a merged telemetry CSV
    --burn            also render <name>_overlay.mp4 via ffmpeg
    --position tl|tr|bl|br     overlay corner (default bl)
    --font-size N     override auto size (scaled to video height)
    --rate HZ         max subtitle updates per second (default 30,
                      0 = every telemetry change)
    --fps N           override frame rate used for shutter angle
    --offset SECONDS  shift all timestamps
    --slow-angle DEG  highlight threshold for shutter angle (0=off)
    --out DIR         output directory (default: next to the video)

Timing: gpmd sample start/duration come from the MP4 stts table;
samples inside one GPMF payload are spread evenly over that payload's
duration. That matches how goprotelemetryextractor timestamps
SHUT/ISOE (verified against its CSV export for a HERO6 clip), and is
accurate to well within one frame for overlay purposes.
"""

import argparse
import bisect
import csv
import math
import os
import struct
import subprocess
import sys

# ---------------------------------------------------------------- MP4

CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl",
                   b"udta", b"edts", b"dinf"}


class Box:
    __slots__ = ("type", "start", "size", "header", "children")

    def __init__(self, btype, start, size, header):
        self.type = btype
        self.start = start
        self.size = size
        self.header = header
        self.children = []

    @property
    def payload_start(self):
        return self.start + self.header

    @property
    def payload_size(self):
        return max(0, self.size - self.header)


def parse_boxes(data, start, end, base=0, depth=0):
    """Parse sibling boxes in data[start:end]; offsets are base+index."""
    boxes = []
    pos = start
    while pos + 8 <= end:
        size32 = struct.unpack_from(">I", data, pos)[0]
        btype = bytes(data[pos + 4:pos + 8])
        header = 8
        if size32 == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size32 == 0:
            size = end - pos
        else:
            size = size32
        if btype == b"uuid":
            header += 16
        if size < header:
            break
        size = min(size, end - pos)
        box = Box(btype, base + pos, size, header)
        boxes.append(box)
        if depth < 16 and btype in CONTAINER_BOXES:
            child_start = pos + header
            if btype == b"stsd":
                child_start += 8  # version/flags + entry_count
            if child_start <= pos + size:
                box.children = parse_boxes(data, child_start, pos + size,
                                           base, depth + 1)
        pos += size
    return boxes


def find_child(box, btype):
    for c in box.children:
        if c.type == btype:
            return c
    return None


def find_path(box, *types):
    cur = box
    for t in types:
        if cur is None:
            return None
        nxt = find_child(cur, t)
        if nxt is None:  # allow one level of slack (e.g. mdia wrappers)
            for c in cur.children:
                nxt = find_child(c, t)
                if nxt is not None:
                    break
        cur = nxt
    return cur


class Track:
    def __init__(self):
        self.handler = None
        self.codec = None
        self.timescale = None
        self.duration = None       # in timescale units
        self.width = 0
        self.height = 0
        self.stts = []             # [(count, delta)]
        self.sample_offsets = []   # [(file_offset, size)]

    @property
    def seconds(self):
        if self.timescale and self.duration:
            return self.duration / self.timescale
        return None

    def sample_times(self):
        """[(start_seconds, duration_seconds)] per sample, from stts."""
        out = []
        if not self.timescale:
            return out
        t = 0
        for count, delta in self.stts:
            for _ in range(count):
                out.append((t / self.timescale, delta / self.timescale))
                t += delta
        return out

    @property
    def fps(self):
        total = sum(c for c, _ in self.stts)
        secs = self.seconds
        if total and secs:
            return total / secs
        return None


def parse_track(moov_data, moov_base, trak):
    tr = Track()

    def payload(box):
        s = box.payload_start - moov_base
        return moov_data[s:s + box.payload_size]

    tkhd = find_child(trak, b"tkhd")
    if tkhd and tkhd.payload_size >= 8:
        p = payload(tkhd)
        w, h = struct.unpack_from(">II", p, len(p) - 8)
        tr.width, tr.height = w >> 16, h >> 16

    mdia = find_child(trak, b"mdia")
    if mdia is None:
        return tr
    hdlr = find_child(mdia, b"hdlr")
    if hdlr and hdlr.payload_size >= 12:
        tr.handler = payload(hdlr)[8:12].decode("latin-1")
    mdhd = find_child(mdia, b"mdhd")
    if mdhd and mdhd.payload_size >= 4:
        p = payload(mdhd)
        if p[0] == 1:
            tr.timescale, tr.duration = struct.unpack_from(">IQ", p, 20)
        else:
            tr.timescale, tr.duration = struct.unpack_from(">II", p, 12)

    stbl = find_path(mdia, b"minf", b"stbl")
    if stbl is None:
        return tr
    stsd = find_child(stbl, b"stsd")
    if stsd and stsd.children:
        tr.codec = stsd.children[0].type.decode("latin-1")

    stts = find_child(stbl, b"stts")
    if stts and stts.payload_size >= 8:
        p = payload(stts)
        n = struct.unpack_from(">I", p, 4)[0]
        for i in range(min(n, (len(p) - 8) // 8)):
            tr.stts.append(struct.unpack_from(">II", p, 8 + 8 * i))

    sizes = []
    stsz = find_child(stbl, b"stsz")
    if stsz and stsz.payload_size >= 12:
        p = payload(stsz)
        sample_size, count = struct.unpack_from(">II", p, 4)
        if sample_size:
            sizes = [sample_size] * count
        else:
            avail = (len(p) - 12) // 4
            sizes = [struct.unpack_from(">I", p, 12 + 4 * i)[0]
                     for i in range(min(count, avail))]

    chunk_offsets = []
    for btype, fmt, esz in ((b"stco", ">I", 4), (b"co64", ">Q", 8)):
        box = find_child(stbl, btype)
        if box and box.payload_size >= 8:
            p = payload(box)
            n = struct.unpack_from(">I", p, 4)[0]
            chunk_offsets = [struct.unpack_from(fmt, p, 8 + esz * i)[0]
                             for i in range(min(n, (len(p) - 8) // esz))]
            break

    stsc_entries = []
    stsc = find_child(stbl, b"stsc")
    if stsc and stsc.payload_size >= 8:
        p = payload(stsc)
        n = struct.unpack_from(">I", p, 4)[0]
        for i in range(min(n, (len(p) - 8) // 12)):
            stsc_entries.append(struct.unpack_from(">III", p, 8 + 12 * i))

    idx = 0
    for chunk_idx, chunk_off in enumerate(chunk_offsets, start=1):
        per_chunk = 0
        for first_chunk, per, _desc in stsc_entries:
            if first_chunk <= chunk_idx:
                per_chunk = per
        pos = chunk_off
        for _ in range(per_chunk):
            if idx >= len(sizes):
                break
            tr.sample_offsets.append((pos, sizes[idx]))
            pos += sizes[idx]
            idx += 1
    return tr


def read_mp4(path):
    """Return (video_track, gpmd_track, gpmd_payloads).

    gpmd_payloads: [(start_seconds, duration_seconds, bytes)]
    Only the moov box and the gpmd samples are read, so multi-GB
    videos are fine.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        moov = None
        pos = 0
        while pos + 8 <= file_size:
            fh.seek(pos)
            head = fh.read(16)
            if len(head) < 8:
                break
            size32 = struct.unpack_from(">I", head, 0)[0]
            btype = head[4:8]
            header = 8
            if size32 == 1:
                size = struct.unpack_from(">Q", head, 8)[0]
                header = 16
            elif size32 == 0:
                size = file_size - pos
            else:
                size = size32
            if size < header:
                break
            if btype == b"moov":
                fh.seek(pos)
                moov = (pos, fh.read(size))
                break
            pos += size
        if moov is None:
            raise ValueError("no moov box found -- not an MP4/MOV file?")
        moov_base, moov_data = moov
        roots = parse_boxes(moov_data, 0, len(moov_data), moov_base)
        moov_box = roots[0] if roots else None
        tracks = []
        if moov_box is not None:
            for trak in moov_box.children:
                if trak.type == b"trak":
                    tracks.append(parse_track(moov_data, moov_base, trak))

        video = next((t for t in tracks if t.handler == "vide"), None)
        gpmd = next((t for t in tracks
                     if t.codec == "gpmd" or t.handler == "meta"), None)
        if gpmd is None:
            raise ValueError(
                "no GPMF telemetry track (gpmd) in this file. "
                "Use the original GoPro MP4 -- Gyroflow/editor exports "
                "and recompressed copies usually strip telemetry.")
        times = gpmd.sample_times()
        payloads = []
        for i, (off, size) in enumerate(gpmd.sample_offsets):
            start, dur = times[i] if i < len(times) else (float(i), 1.0)
            fh.seek(off)
            payloads.append((start, dur, fh.read(size)))
        return video, gpmd, payloads


# ---------------------------------------------------------------- GPMF

# type char -> (struct fmt char, element size)
GPMF_TYPES = {
    ord("b"): ("b", 1), ord("B"): ("B", 1),
    ord("s"): ("h", 2), ord("S"): ("H", 2),
    ord("l"): ("i", 4), ord("L"): ("I", 4),
    ord("f"): ("f", 4), ord("d"): ("d", 8),
    ord("j"): ("q", 8), ord("J"): ("Q", 8),
    ord("q"): ("i", 4),   # Q15.16 fixed point
    ord("Q"): ("q", 8),   # Q31.32 fixed point
}
STRING_TYPES = {ord("c"), ord("U"), ord("F"), ord("G")}
# KLVs inside a STRM that describe the stream, not sample data.
# TICK/TOCK are per-stream start/end time markers (one per STRM per
# payload on HERO6), STMP a microsecond timestamp -- none are samples.
MODIFIER_KEYS = {"STNM", "SCAL", "SIUN", "UNIT", "TYPE", "TSMP",
                 "TIMO", "EMPT", "ORIN", "ORIO", "RMRK", "GPSU",
                 "GPSF", "GPSP", "DVNM", "DVID", "TICK", "TOCK",
                 "STMP"}


def iter_klv(data, start, end):
    """Yield (fourcc, type_byte, struct_size, repeat, payload_bytes)."""
    pos = start
    while pos + 8 <= end:
        fourcc = data[pos:pos + 4].decode("latin-1")
        type_byte = data[pos + 4]
        struct_size = data[pos + 5]
        repeat = struct.unpack_from(">H", data, pos + 6)[0]
        payload_size = struct_size * repeat
        payload_start = pos + 8
        if payload_start + payload_size > end:
            return
        yield (fourcc, type_byte, struct_size, repeat,
               data[payload_start:payload_start + payload_size],
               payload_start)
        pos = payload_start + ((payload_size + 3) & ~3)


def decode_values(type_byte, struct_size, repeat, payload, type_str=None):
    """Decode a data KLV into a list of tuples (one per repeat)."""
    if type_byte == ord("?") and type_str:
        # Complex type: TYPE string lists component type chars.
        fmt = ""
        comp_sizes = []
        for ch in type_str:
            entry = GPMF_TYPES.get(ord(ch))
            if entry is None:
                return []
            fmt += entry[0]
            comp_sizes.append(entry[1])
        if sum(comp_sizes) != struct_size:
            return []
        out = []
        for r in range(repeat):
            chunk = payload[r * struct_size:(r + 1) * struct_size]
            out.append(struct.unpack(">" + fmt, chunk))
        return out
    entry = GPMF_TYPES.get(type_byte)
    if entry is None or struct_size == 0:
        return []
    fmt_char, esz = entry
    per = struct_size // esz
    if per == 0:
        return []
    flat = struct.unpack(">" + fmt_char * (per * repeat),
                         payload[:per * repeat * esz])
    if type_byte == ord("q"):
        flat = tuple(v / 65536.0 for v in flat)
    elif type_byte == ord("Q"):
        flat = tuple(v / 4294967296.0 for v in flat)
    return [tuple(flat[i * per:(i + 1) * per]) for i in range(repeat)]


def apply_scale(rows, scal):
    if not scal:
        return rows
    out = []
    for row in rows:
        scaled = []
        for i, v in enumerate(row):
            s = scal[i] if i < len(scal) else scal[-1]
            scaled.append(v / s if s else v)
        out.append(tuple(scaled))
    return out


def extract_series(payloads):
    """{fourcc: [(t_seconds, value_tuple), ...]} plus stream names."""
    series = {}
    names = {}

    def add(fourcc, t, value):
        series.setdefault(fourcc, []).append((t, value))

    def walk_strm(data, start, end, sample_start, sample_dur):
        scal = None
        type_str = None
        stnm = None
        pending = []   # (fourcc, rows) in encounter order
        extras = {}    # GPSF/GPSP etc: single values for this payload
        for fourcc, tb, ssize, repeat, payload, pstart in \
                iter_klv(data, start, end):
            if tb == 0:
                continue
            if fourcc == "STNM" and tb in STRING_TYPES:
                stnm = payload.split(b"\x00")[0].decode("latin-1", "replace")
            elif fourcc == "TYPE" and tb in STRING_TYPES:
                type_str = payload.split(b"\x00")[0].decode("latin-1",
                                                            "replace")
            elif fourcc == "SCAL":
                rows = decode_values(tb, ssize, repeat, payload)
                if rows:
                    scal = [float(v) for v in rows[0]] \
                        if len(rows) == 1 else \
                        [float(r[0]) for r in rows]
            elif fourcc in ("GPSF", "GPSP"):
                rows = decode_values(tb, ssize, repeat, payload)
                if rows:
                    extras[fourcc] = rows[0]
            elif fourcc in MODIFIER_KEYS:
                continue
            else:
                rows = decode_values(tb, ssize, repeat, payload, type_str)
                if rows:
                    # SCAL/TYPE describe the NEXT data key only. A STRM
                    # can carry a second key after the main one (HERO6
                    # puts TMPC temperature in the ACCL stream); it
                    # must not inherit the main key's scale.
                    pending.append((fourcc, apply_scale(rows, scal)))
                scal = None
                type_str = None
        if stnm and pending:
            # STNM names the stream's main data key, not extras
            # sharing the STRM. On HERO6, TMPC sits BEFORE ACCL/GYRO
            # in their STRMs, so "first key" is wrong; the main key
            # is the one with the most samples in this payload.
            main = max(pending, key=lambda item: len(item[1]))
            names.setdefault(main[0], stnm)
        for fourcc, rows in pending:
            n = len(rows)
            for i, row in enumerate(rows):
                t = sample_start + (i * sample_dur / n if n else 0)
                add(fourcc, t, row)
        for fourcc, value in extras.items():
            add(fourcc, sample_start, value)

    def walk(data, start, end, sample_start, sample_dur, depth=0):
        for fourcc, tb, ssize, repeat, payload, pstart in \
                iter_klv(data, start, end):
            if tb != 0:
                continue
            if fourcc == "STRM":
                walk_strm(data, pstart, pstart + len(payload),
                          sample_start, sample_dur)
            elif depth < 8:
                walk(data, pstart, pstart + len(payload),
                     sample_start, sample_dur, depth + 1)

    for start, dur, payload in payloads:
        walk(payload, 0, len(payload), start, dur)
    for fourcc in series:
        series[fourcc].sort(key=lambda x: x[0])
    return series, names


# ---------------------------------------------------------------- fields

def fmt_shutter(seconds):
    if seconds is None or seconds <= 0 or math.isnan(seconds):
        return None
    if seconds >= 0.5:
        return "%.1fs" % seconds
    # 3 significant figures: 1/120 and 1/60 stay exact, while a raw
    # 1/1102.4 reads as 1/1100 instead of flickering every sample.
    denom = float("%.3g" % (1.0 / seconds))
    return "1/%ds" % max(1, round(denom))


class Field:
    """One display field backed by a telemetry series."""

    def __init__(self, key, fourccs, formatter, line=0, extra_fourccs=()):
        self.key = key
        self.fourccs = fourccs      # tried in order
        # formatter(value_tuple, extras) -> (plain, ass) or None, where
        # extras maps extra_fourccs to their value tuple at that time.
        self.formatter = formatter
        self.line = line
        self.extra_fourccs = extra_fourccs
        self.series = []
        self.times = []
        self.extras = {}            # fourcc -> (times, series)

    def bind(self, all_series):
        for fcc in self.extra_fourccs:
            if all_series.get(fcc):
                s = all_series[fcc]
                self.extras[fcc] = ([t for t, _ in s], s)
        for fcc in self.fourccs:
            if all_series.get(fcc):
                self.series = all_series[fcc]
                self.times = [t for t, _ in self.series]
                return fcc
        return None

    @staticmethod
    def _at(times, series, t):
        i = bisect.bisect_right(times, t) - 1
        if i < 0:
            return None
        return series[i][1]

    def value_at(self, t):
        return self._at(self.times, self.series, t)

    def extras_at(self, t):
        out = {}
        for fcc, (times, series) in self.extras.items():
            v = self._at(times, series, t)
            if v is not None:
                out[fcc] = v
        return out


def make_fields(keys, ctx):
    fps = ctx.get("fps")
    slow_angle = ctx.get("slow_angle", 200)

    def f_shutter(v, _ctx):
        secs = v[0]
        text = fmt_shutter(secs)
        if text is None:
            return None
        plain = text
        if fps:
            angle = secs * fps * 360.0
            plain = "%s %d\u00b0" % (text, round(angle))
            if slow_angle and angle > slow_angle:
                # Orange in ASS BGR order; reset to white after.
                return plain, "{\\c&H0000A5FF&}%s{\\c&H00FFFFFF&}" % plain
        return plain, plain

    def f_iso(v, _ctx):
        text = "ISO %d" % round(v[0])
        return text, text

    def f_gain(v, _ctx):
        text = "GAIN %.1f" % v[0]
        return text, text

    def f_wb(v, extras):
        # Primary is WBAL (Kelvin, 1 component); WRGB RGB gains ride
        # along as an extra. If a file has WRGB but no WBAL, the
        # primary itself is the gains tuple (3 small components).
        if len(v) >= 3 and v[0] < 10:
            text = "WB RGB %.2f/%.2f/%.2f" % (v[0], v[1], v[2])
            return text, text
        text = "WB %dK" % round(v[0])
        gains = (extras or {}).get("WRGB")
        if gains and len(gains) >= 3:
            text += "  RGB %.2f/%.2f/%.2f" % (gains[0], gains[1],
                                               gains[2])
        return text, text

    def f_gps(v, _ctx):
        # GPS5: lat, lon, alt(m), speed2d(m/s), speed3d(m/s)
        if len(v) < 5:
            return None
        text = "%.1f km/h  alt %.0f m" % (v[3] * 3.6, v[2])
        return text, text

    def f_gpspos(v, _ctx):
        if len(v) < 2:
            return None
        text = "%.6f, %.6f" % (v[0], v[1])
        return text, text

    def f_gyro(v, _ctx):
        mag = math.sqrt(sum(x * x for x in v[:3]))
        text = "gyro %.0f\u00b0/s" % math.degrees(mag)
        return text, text

    def f_gyroaxes(v, _ctx):
        if len(v) < 3:
            return None
        # File order is z,x,y (HERO6 STNM "Gyroscope (z,x,y)").
        text = "gyro z%+.0f x%+.0f y%+.0f\u00b0/s" % tuple(
            math.degrees(x) for x in v[:3])
        return text, text

    def f_accel(v, _ctx):
        mag = math.sqrt(sum(x * x for x in v[:3]))
        text = "%.2f g" % (mag / 9.80665)
        return text, text

    def f_accelaxes(v, _ctx):
        if len(v) < 3:
            return None
        # File order per STNM: up/down, right/left, forward/back.
        text = "accel ud%+.2f rl%+.2f fb%+.2f g" % tuple(
            x / 9.80665 for x in v[:3])
        return text, text

    def f_temp(v, _ctx):
        text = "%.0f\u00b0C" % v[0]
        return text, text

    catalog = {
        "shutter": Field("shutter", ["SHUT"], f_shutter, line=0),
        "iso": Field("iso", ["ISOE"], f_iso, line=0),
        "gain": Field("gain", ["ISOG"], f_gain, line=0),
        "wb": Field("wb", ["WBAL", "WRGB"], f_wb, line=1,
                    extra_fourccs=("WRGB",)),
        "gps": Field("gps", ["GPS5"], f_gps, line=1),
        "gpspos": Field("gpspos", ["GPS5"], f_gpspos, line=1),
        "gyro": Field("gyro", ["GYRO"], f_gyro, line=1),
        "gyroaxes": Field("gyroaxes", ["GYRO"], f_gyroaxes, line=1),
        "accel": Field("accel", ["ACCL"], f_accel, line=1),
        "accelaxes": Field("accelaxes", ["ACCL"], f_accelaxes, line=1),
        "temp": Field("temp", ["TMPC"], f_temp, line=1),
    }
    fields = []
    for key in keys:
        if key not in catalog:
            raise ValueError("unknown field %r (choose from %s)"
                             % (key, ", ".join(sorted(catalog))))
        fields.append(catalog[key])
    return fields


def build_events(fields, duration, rate, offset):
    """[(start, end, plain_text, ass_text)] with \\n / \\N line breaks."""
    times = sorted({t for f in fields for t in f.times})
    if not times:
        return []
    if rate and rate > 0:
        min_gap = 1.0 / rate
        kept = []
        last = None
        for t in times:
            if last is None or t - last >= min_gap - 1e-9:
                kept.append(t)
                last = t
        times = kept
    events = []
    for i, t in enumerate(times):
        end = times[i + 1] if i + 1 < len(times) else \
            max(duration or t + 1.0, t + 0.04)
        lines_plain = {}
        lines_ass = {}
        for f in fields:
            v = f.value_at(t)
            if v is None:
                continue
            rendered = f.formatter(v, f.extras_at(t))
            if rendered is None:
                continue
            plain, ass = rendered
            lines_plain.setdefault(f.line, []).append(plain)
            lines_ass.setdefault(f.line, []).append(ass)
        if not lines_plain:
            continue
        plain_text = "\n".join("   ".join(lines_plain[k])
                               for k in sorted(lines_plain))
        ass_text = "\\N".join("   ".join(lines_ass[k])
                              for k in sorted(lines_ass))
        start = max(0.0, t + offset)
        stop = max(start + 0.01, end + offset)
        if events and events[-1][2] == plain_text and \
                start <= events[-1][1] + 0.001:
            events[-1] = (events[-1][0], stop, plain_text, ass_text)
        else:
            events.append((start, stop, plain_text, ass_text))
    return events


# ---------------------------------------------------------------- writers

def ass_time(t):
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return "%d:%02d:%02d.%02d" % (h, m, s, cs)


def srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def write_ass(path, events, width, height, position, font_size):
    alignment = {"bl": 1, "br": 3, "tl": 7, "tr": 9}[position]
    margin_x = max(10, round(width * 0.025))
    margin_y = max(10, round(height * 0.03))
    if font_size is None:
        font_size = max(18, round(height * 0.032))
    header = (
        "[Script Info]\n"
        "Title: GoPro telemetry overlay\n"
        "ScriptType: v4.00+\n"
        "PlayResX: %d\n"
        "PlayResY: %d\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, "
        "SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding\n"
        "Style: Telemetry,Consolas,%d,&H00FFFFFF,&H00FFFFFF,"
        "&H60000000,&H60000000,-1,0,0,0,100,100,0,0,3,%d,0,%d,%d,%d,%d,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
    ) % (width, height, font_size, max(2, round(font_size * 0.18)),
         alignment, margin_x, margin_x, margin_y)
    with open(path, "w", encoding="utf-8-sig", newline="\n") as fh:
        fh.write(header)
        for start, end, _plain, ass in events:
            fh.write("Dialogue: 0,%s,%s,Telemetry,,0,0,0,,%s\n"
                     % (ass_time(start), ass_time(end), ass))


def write_srt(path, events):
    with open(path, "w", encoding="utf-8-sig", newline="\n") as fh:
        for i, (start, end, plain, _ass) in enumerate(events, start=1):
            fh.write("%d\n%s --> %s\n%s\n\n"
                     % (i, srt_time(start), srt_time(end), plain))


def write_csv(path, fields, fps):
    times = sorted({t for f in fields for t in f.times})
    by_key = {f.key: f for f in fields}
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["time_s", "shutter_s", "shutter", "angle_deg",
                    "iso", "wb_k", "gps_kmh", "gps_alt_m",
                    "gyro_deg_s", "accel_g",
                    "wb_r_gain", "wb_g_gain", "wb_b_gain"])
        for t in times:
            row = ["%.3f" % t]
            v = by_key["shutter"].value_at(t) \
                if "shutter" in by_key else None
            if v:
                row += ["%.6f" % v[0], fmt_shutter(v[0]) or "",
                        "%.1f" % (v[0] * fps * 360) if fps else ""]
            else:
                row += ["", "", ""]
            for key, fmt in (("iso", lambda v: "%d" % round(v[0])),
                             ("wb", lambda v: "%d" % round(v[0])
                              if v[0] > 10 else "")):
                v = by_key[key].value_at(t) if key in by_key else None
                row.append(fmt(v) if v else "")
            v = by_key["gps"].value_at(t) if "gps" in by_key else None
            row += ["%.2f" % (v[3] * 3.6), "%.1f" % v[2]] \
                if v and len(v) >= 5 else ["", ""]
            v = by_key["gyro"].value_at(t) if "gyro" in by_key else None
            row.append("%.1f" % math.degrees(
                math.sqrt(sum(x * x for x in v[:3]))) if v else "")
            v = by_key["accel"].value_at(t) if "accel" in by_key else None
            row.append("%.3f" % (math.sqrt(
                sum(x * x for x in v[:3])) / 9.80665) if v else "")
            gains = by_key["wb"].extras_at(t).get("WRGB") \
                if "wb" in by_key else None
            if gains is None and "wb" in by_key:
                v = by_key["wb"].value_at(t)
                if v and len(v) >= 3 and v[0] < 10:
                    gains = v
            row += ["%.4f" % gains[i] for i in range(3)] \
                if gains and len(gains) >= 3 else ["", "", ""]
            w.writerow(row)


# ---------------------------------------------------------------- main

def process(path, args):
    video, gpmd, payloads = read_mp4(path)
    series, names = extract_series(payloads)
    if not series:
        raise ValueError("GPMF track present but no telemetry streams "
                         "decoded from %s" % path)

    if args.list:
        # Fallback descriptions for keys that carry no STNM of their
        # own (TMPC rides inside the ACCL/GYRO streams, GPSF/GPSP
        # inside the GPS stream), so --list never shows a blank.
        known = {
            "TMPC": "Temperature (Celsius)",
            "GPSF": "GPS fix (0/2/3)",
            "GPSP": "GPS precision (DOP x100)",
            "SHUT": "Exposure time (shutter speed)",
            "ISOE": "Sensor ISO",
            "ISOG": "Image sensor gain",
            "WBAL": "White Balance temperature (Kelvin)",
            "WRGB": "White Balance RGB gains",
            "ACCL": "Accelerometer",
            "GYRO": "Gyroscope",
            "GPS5": "GPS (lat, lon, alt, speed)",
            "FCNM": "Face numbers",
            "ALLD": "Auto Low Light frame duration",
            "SROT": "Sensor readout time",
            "YAVG": "Luma average",
        }
        print("%s: %d GPMF payloads" % (path, len(payloads)))
        for fcc in sorted(series):
            rows = series[fcc]
            span = rows[-1][0] - rows[0][0]
            rate = (len(rows) - 1) / span if span > 0 else 0
            firsts = [r[1][0] for r in rows if r[1]]
            rng = ""
            if firsts:
                rng = "  first-component range %.6g .. %.6g" % (
                    min(firsts), max(firsts))
            print("  %-5s %-28s %7d samples  %6.1f Hz%s"
                  % (fcc, names.get(fcc) or known.get(fcc, ""),
                     len(rows), rate, rng))
        return []

    fps = args.fps or (video.fps if video else None)
    width = (video.width if video and video.width else 1920)
    height = (video.height if video and video.height else 1080)
    duration = video.seconds if video else None
    if duration is None and payloads:
        duration = payloads[-1][0] + payloads[-1][1]

    keys = [k.strip().lower() for k in args.fields.split(",") if k.strip()]
    # HERO5 has ISOG instead of ISOE; map transparently.
    if "iso" in keys and "ISOE" not in series and "ISOG" in series:
        keys = ["gain" if k == "iso" else k for k in keys]
        print("note: no ISOE stream; showing ISOG sensor gain instead")
    ctx = {"fps": fps, "slow_angle": args.slow_angle}
    fields = make_fields(keys, ctx)
    bound, missing = [], []
    for f in fields:
        if f.bind(series):
            bound.append(f)
        else:
            missing.append(f.key)
    if missing:
        print("note: stream(s) not in this file, skipped: %s "
              "(run --list to see what is available)"
              % ", ".join(missing))
    if not bound:
        raise ValueError("none of the requested fields exist in %s" % path)

    events = build_events(bound, duration, args.rate, args.offset)
    if not events:
        raise ValueError("no telemetry events produced from %s" % path)

    out_dir = args.out or os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    written = []

    ass_path = os.path.join(out_dir, stem + ".ass")
    if args.format in ("ass", "both") or args.burn:
        write_ass(ass_path, events, width, height,
                  args.position, args.font_size)
        written.append(ass_path)
    if args.format in ("srt", "both"):
        srt_path = os.path.join(out_dir, stem + ".srt")
        write_srt(srt_path, events)
        written.append(srt_path)
    if args.csv:
        csv_path = os.path.join(out_dir, stem + "_telemetry.csv")
        write_csv(csv_path, bound, fps)
        written.append(csv_path)
    if args.burn:
        out_video = os.path.join(out_dir, stem + "_overlay.mp4")
        # Run ffmpeg inside out_dir with a bare filename so the ass
        # filter path needs no escaping (Windows drive letters etc.).
        cmd = ["ffmpeg", "-y", "-i", os.path.abspath(path),
               "-vf", "ass=" + os.path.basename(ass_path),
               "-c:v", "libx264", "-crf", "18", "-preset", "medium",
               "-pix_fmt", "yuv420p", "-c:a", "copy", out_video]
        print("burning overlay with ffmpeg (re-encodes video)...")
        subprocess.run(cmd, cwd=out_dir, check=True)
        written.append(out_video)

    shutter = next((f for f in bound if f.key == "shutter"), None)
    summary = ""
    if shutter:
        vals = [v[0] for _t, v in shutter.series if v and v[0] > 0]
        if vals:
            summary = "  shutter %s .. %s" % (fmt_shutter(min(vals)),
                                              fmt_shutter(max(vals)))
    print("%s: %d subtitle events, %.1fs video%s"
          % (os.path.basename(path), len(events), duration or 0, summary))
    for w in written:
        print("  -> %s" % w)
    return written


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Generate a telemetry overlay subtitle (.ass) "
                    "from a GoPro MP4's GPMF track.")
    ap.add_argument("videos", nargs="+", help="GoPro MP4 file(s)")
    ap.add_argument("--fields", default="shutter,iso,wb,gyroaxes,accelaxes,temp",
                    help="comma list: shutter,iso,wb,gps,gpspos,"
                         "gyro,gyroaxes,accel,accelaxes,temp "
                         "(default shutter,iso,wb)")
    ap.add_argument("--format", choices=("ass", "srt", "both"),
                    default="ass")
    ap.add_argument("--position", choices=("tl", "tr", "bl", "br"),
                    default="bl", help="overlay corner (default bl)")
    ap.add_argument("--font-size", type=int, default=None)
    ap.add_argument("--rate", type=float, default=30.0,
                    help="max updates/sec (default 30, 0=every change)")
    ap.add_argument("--fps", type=float, default=None,
                    help="frame rate for shutter angle (auto-detected)")
    ap.add_argument("--offset", type=float, default=0.0,
                    help="shift timestamps by this many seconds")
    ap.add_argument("--slow-angle", type=float, default=200.0,
                    help="highlight shutter slower than this angle "
                         "(default 200, 0=off)")
    ap.add_argument("--csv", action="store_true",
                    help="also write merged telemetry CSV")
    ap.add_argument("--burn", action="store_true",
                    help="also burn overlay into <name>_overlay.mp4 "
                         "with ffmpeg")
    ap.add_argument("--list", action="store_true",
                    help="list GPMF streams in the file and exit")
    ap.add_argument("--out", default=None, help="output directory")
    args = ap.parse_args(argv)

    status = 0
    for path in args.videos:
        try:
            process(path, args)
        except (OSError, ValueError) as exc:
            print("error: %s" % exc, file=sys.stderr)
            status = 1
        except subprocess.CalledProcessError:
            print("error: ffmpeg failed (is it installed and on PATH?)",
                  file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
