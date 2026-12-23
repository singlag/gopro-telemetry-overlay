#!/usr/bin/env python3
"""Build a minimal synthetic GoPro-like MP4 and test the overlay tool.

The synthetic file has a video track (2704x2028, 60fps, 2s) and a
gpmd track with two 1-second GPMF payloads containing SHUT, ISOE,
WBAL, GPS5, GYRO and ACCL streams with known values, so the parser,
timing, scaling and subtitle writers can be verified without a real
camera file.
"""
import os
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def box(btype, payload):
    return struct.pack(">I", 8 + len(payload)) + btype + payload


def klv(fourcc, type_char, struct_size, repeat, payload):
    assert len(payload) == struct_size * repeat, (fourcc, len(payload))
    pad = (-len(payload)) % 4
    return (fourcc.encode() + bytes([ord(type_char), struct_size])
            + struct.pack(">H", repeat) + payload + b"\x00" * pad)


def nested(fourcc, children):
    payload = b"".join(children)
    # Nested KLV: type 0, struct_size 1, repeat = payload length.
    pad = (-len(payload)) % 4
    return (fourcc.encode() + bytes([0, 1])
            + struct.pack(">H", len(payload)) + payload + b"\x00" * pad)


def stnm(name):
    raw = name.encode()
    return klv("STNM", "c", 1, len(raw), raw)


def make_payload(second):
    """One 1s payload; shutter crosses the 180-degree cap in second 1."""
    n = 30  # SHUT/ISOE at half frame rate, like HERO6 60fps
    if second == 0:
        shutters = [1 / 240.0] * 15 + [1 / 120.0] * 15
        isos = [100 + 10 * i for i in range(n)]
    else:
        shutters = [1 / 60.0] * 15 + [1 / 120.0] * 15   # slow: highlight
        isos = [3200 - 20 * i for i in range(n)]
    strms = [
        nested("STRM", [
            stnm("Exposure time"),
            klv("SHUT", "f", 4, n, struct.pack(">" + "f" * n, *shutters)),
        ]),
        nested("STRM", [
            stnm("Sensor ISO"),
            klv("ISOE", "S", 2, n, struct.pack(">" + "H" * n, *isos)),
        ]),
        nested("STRM", [
            stnm("White Balance temperature"),
            klv("WBAL", "S", 2, n, struct.pack(">" + "H" * n,
                                               *([5500] * n))),
        ]),
        nested("STRM", [
            stnm("GPS (Lat., Long., Alt., 2D speed, 3D speed)"),
            klv("SCAL", "l", 4, 5,
                struct.pack(">5i", 10000000, 10000000, 1000, 1000, 100)),
            klv("GPSF", "L", 4, 1, struct.pack(">I", 3)),
            klv("GPS5", "l", 20, 10, b"".join(
                struct.pack(">5i", 223196667, 1141694444, 50000,
                            5000 + 100 * i, 5100) for i in range(10))),
        ]),
        nested("STRM", [
            stnm("Gyroscope"),
            klv("SCAL", "s", 2, 1, struct.pack(">h", 187)),
            klv("GYRO", "s", 6, 200, b"".join(
                struct.pack(">3h", 187, 0, 0) for _ in range(200))),
        ]),
        nested("STRM", [
            stnm("Accelerometer"),
            klv("SCAL", "s", 2, 1, struct.pack(">h", 418)),
            klv("ACCL", "s", 6, 200, b"".join(
                struct.pack(">3h", 0, 0, 418 * 10) for _ in range(200))),
        ]),
    ]
    return nested("DEVC", [
        klv("DVID", "L", 4, 1, struct.pack(">I", 1)),
        klv("DVNM", "c", 1, 6, b"Camera"),
    ] + strms)


def mvhd_mdhd(timescale, duration):
    return (b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale,
                                              duration)
            + b"\x00" * 80)


def hdlr(handler):
    return (b"\x00\x00\x00\x00\x00\x00\x00\x00" + handler
            + b"\x00" * 12 + b"\x00")


def tkhd(width, height):
    body = b"\x00\x00\x00\x03" + b"\x00" * 52
    body += struct.pack(">II", width << 16, height << 16)
    return body


def stbl(codec, stts, sizes, chunk_offsets):
    stsd = box(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1)
               + box(codec, b"\x00" * 28))
    stts_box = box(b"stts", b"\x00\x00\x00\x00"
                   + struct.pack(">I", len(stts))
                   + b"".join(struct.pack(">II", c, d) for c, d in stts))
    stsz = box(b"stsz", b"\x00\x00\x00\x00" + struct.pack(">II", 0,
               len(sizes)) + b"".join(struct.pack(">I", s) for s in sizes))
    stsc = box(b"stsc", b"\x00\x00\x00\x00" + struct.pack(">I", 1)
               + struct.pack(">III", 1, len(sizes), 1))
    stco = box(b"stco", b"\x00\x00\x00\x00"
               + struct.pack(">I", len(chunk_offsets))
               + b"".join(struct.pack(">I", o) for o in chunk_offsets))
    return box(b"stbl", stsd + stts_box + stsz + stsc + stco)


def trak(handler, codec, timescale, duration, stts, sizes, offsets,
         width=0, height=0):
    mdia = box(b"mdia",
               box(b"mdhd", mvhd_mdhd(timescale, duration))
               + box(b"hdlr", hdlr(handler))
               + box(b"minf", stbl(codec, stts, sizes, offsets)))
    return box(b"trak", box(b"tkhd", tkhd(width, height)) + mdia)


def build_mp4(path):
    payloads = [make_payload(0), make_payload(1)]
    ftyp = box(b"ftyp", b"mp42\x00\x00\x00\x00mp42isom")
    # Video samples are dummy bytes; only track metadata matters here.
    video_sizes = [16] * 120          # 60fps x 2s
    gpmd_sizes = [len(p) for p in payloads]

    def make_moov(video_off, gpmd_off):
        return box(b"moov",
                   box(b"mvhd", mvhd_mdhd(1000, 2000))
                   + trak(b"vide", b"hvc1", 60000, 120000,
                          [(120, 1000)], video_sizes, [video_off],
                          2704, 2028)
                   + trak(b"meta", b"gpmd", 1000, 2000,
                          [(2, 1000)], gpmd_sizes, [gpmd_off]))

    moov = make_moov(0, 0)
    mdat_header = 8
    video_off = len(ftyp) + len(moov) + mdat_header
    gpmd_off = video_off + sum(video_sizes)
    moov = make_moov(video_off, gpmd_off)
    assert len(moov) == len(make_moov(0, 0))
    mdat = box(b"mdat", b"\x00" * sum(video_sizes) + b"".join(payloads))
    with open(path, "wb") as fh:
        fh.write(ftyp + moov + mdat)


def main():
    sample = os.path.join(HERE, "synthetic_hero6.mp4")
    build_mp4(sample)
    tool = os.path.join(HERE, "gopro_telemetry_overlay.py")

    out = subprocess.run([sys.executable, tool, sample, "--list"],
                         capture_output=True, text=True)
    print(out.stdout, out.stderr)
    assert out.returncode == 0
    for fcc in ("SHUT", "ISOE", "WBAL", "GPS5", "GYRO", "ACCL"):
        assert fcc in out.stdout, fcc

    out = subprocess.run(
        [sys.executable, tool, sample, "--format", "both", "--csv",
         "--fields", "shutter,iso,wb,gps,gyro,accel"],
        capture_output=True, text=True)
    print(out.stdout, out.stderr)
    assert out.returncode == 0

    ass = open(os.path.join(HERE, "synthetic_hero6.ass"),
               encoding="utf-8-sig").read()
    assert "PlayResX: 2704" in ass and "PlayResY: 2028" in ass
    assert "1/240s 90\u00b0" in ass, "fast shutter + angle"
    assert "1/120s 180\u00b0" in ass, "180-degree cap"
    assert "ISO 100" in ass
    assert "WB 5500K" in ass
    assert "km/h" in ass and "alt 50 m" in ass, "GPS scaling"
    assert "gyro 57\u00b0/s" in ass, "gyro 1 rad/s = 57 deg/s"
    assert "1.02 g" in ass, "accel scaling"
    # Slow 1/60 at 60fps = 360 degrees -> orange highlight present,
    # and only in the second half.
    assert "1/60s 360\u00b0" in ass
    assert "{\\c&H0000A5FF&}1/60s" in ass, "slow-shutter highlight"
    assert "{\\c&H0000A5FF&}1/120s" not in ass

    srt = open(os.path.join(HERE, "synthetic_hero6.srt"),
               encoding="utf-8-sig").read()
    assert "00:00:00,000 -->" in srt and "1/240s" in srt

    csv_text = open(os.path.join(HERE, "synthetic_hero6_telemetry.csv"),
                    encoding="utf-8").read()
    assert "shutter_s" in csv_text and "0.008333" in csv_text

    print("ALL SYNTHETIC TESTS PASSED")


if __name__ == "__main__":
    main()
