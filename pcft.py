"""Point-to-point file transfer over UART/USB-TTL serial link.

Two roles, same script:

    # Receiver (run first):
    python pcft.py recv --port COM5 --out-dir ./received --verify-zip --extract

    # Sender:
    python pcft.py send --port COM3 --file ./payload.zip

Wire protocol (big-endian):
    [MAGIC 0xAA55, 2B] [TYPE 1B] [SEQ 4B] [LEN 2B] [PAYLOAD LEN B] [CRC32 4B]

Integrity layers:
    - Per-frame CRC32           (catches in-flight bit errors)
    - End-to-end SHA-256        (catches anything CRC missed; full payload integrity)
    - Optional zipfile.testzip  (decompression / archive-content integrity)
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import serial

MAGIC = b"\xAA\x55"
HEADER_FMT = "!2sBIH"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
CRC_SIZE = 4

T_HELLO, T_HELLO_ACK = 0x01, 0x02
T_DATA, T_ACK, T_NAK = 0x03, 0x04, 0x05
T_EOF, T_EOF_ACK = 0x06, 0x07
T_ABORT = 0xFF

PROTO_VERSION = 1
DEFAULT_BAUD = 115200
DEFAULT_CHUNK = 4096
DEFAULT_TIMEOUT = 5.0
DEFAULT_RETRIES = 5

HELLO_FMT = "!BHQ32sH"
HELLO_FIXED = struct.calcsize(HELLO_FMT)


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def encode_frame(ftype: int, seq: int, payload: bytes = b"") -> bytes:
    header = struct.pack(HEADER_FMT, MAGIC, ftype, seq, len(payload))
    body = header + payload
    return body + struct.pack("!I", crc32(body))


@dataclass
class Frame:
    ftype: int
    seq: int
    payload: bytes


class FrameError(Exception):
    pass


class Link:
    def __init__(self, ser: serial.Serial, read_timeout: float = DEFAULT_TIMEOUT):
        self.ser = ser
        self.read_timeout = read_timeout

    def send(self, ftype: int, seq: int = 0, payload: bytes = b"") -> None:
        self.ser.write(encode_frame(ftype, seq, payload))
        self.ser.flush()

    def _read_exact(self, n: int, deadline: float) -> bytes:
        out = bytearray()
        while len(out) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"read timeout (got {len(out)}/{n})")
            self.ser.timeout = max(0.05, remaining)
            chunk = self.ser.read(n - len(out))
            if chunk:
                out.extend(chunk)
        return bytes(out)

    def recv(self, timeout: Optional[float] = None) -> Frame:
        if timeout is None:
            timeout = self.read_timeout
        deadline = time.monotonic() + timeout
        m0, m1 = MAGIC[0], MAGIC[1]
        prev = -1
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("no frame within timeout")
            self.ser.timeout = max(0.05, deadline - time.monotonic())
            b = self.ser.read(1)
            if not b:
                continue
            if prev == m0 and b[0] == m1:
                break
            prev = b[0]
        rest_header = self._read_exact(HEADER_SIZE - 2, deadline)
        ftype, seq, plen = struct.unpack("!BIH", rest_header)
        payload = self._read_exact(plen, deadline) if plen else b""
        crc_bytes = self._read_exact(CRC_SIZE, deadline)
        body = MAGIC + rest_header + payload
        expected = struct.unpack("!I", crc_bytes)[0]
        actual = crc32(body)
        if expected != actual:
            raise FrameError(f"CRC mismatch (exp {expected:08x}, got {actual:08x})")
        return Frame(ftype, seq, payload)


def open_serial(port: str, baud: int) -> serial.Serial:
    s = serial.Serial(
        port=port, baudrate=baud,
        bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
        timeout=1.0, write_timeout=10.0,
        rtscts=False, dsrdtr=False, xonxoff=False,
    )
    s.reset_input_buffer()
    s.reset_output_buffer()
    return s


def hash_file_sha256(path: Path) -> bytes:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.digest()


def fmt_rate(bytes_done: int, started: float) -> str:
    elapsed = max(1e-3, time.monotonic() - started)
    rate = bytes_done / elapsed
    if rate >= 1024 * 1024:
        return f"{rate / (1024 * 1024):.2f} MiB/s"
    return f"{rate / 1024:.1f} KiB/s"


def resolve_targets(input_path: Path, pattern: str) -> list[Path]:
    """Expand a path to a list of files to send.

    - File path           -> [that file]
    - Directory path      -> sorted glob(pattern), files only, non-recursive
    """
    p = input_path.resolve()
    if p.is_file():
        return [p]
    if p.is_dir():
        return sorted([f for f in p.glob(pattern) if f.is_file()])
    return []


def cmd_send(args: argparse.Namespace) -> int:
    chunk = args.chunk
    if not (1 <= chunk <= 0xFFF0):
        print("[send] chunk size out of range", file=sys.stderr)
        return 2

    targets = resolve_targets(Path(args.file), args.pattern)
    if not targets:
        print(f"[send] no files to send (input='{args.file}', pattern='{args.pattern}')",
              file=sys.stderr)
        return 2

    ser = open_serial(args.port, args.baud)
    link = Link(ser, read_timeout=args.timeout)
    print(f"[send] {args.port} @ {args.baud}, chunk={chunk}")
    print(f"[send] queue: {len(targets)} file(s) matching '{args.pattern}'")
    for i, p in enumerate(targets, 1):
        print(f"[send]   [{i}] {p.name}  ({p.stat().st_size:,} B)")

    failures = 0
    last_rc = 0
    for i, path in enumerate(targets, 1):
        print(f"[send] === [{i}/{len(targets)}] {path.name} ===")
        rc = _send_one(link, path, args, chunk)
        last_rc = rc
        if rc != 0:
            failures += 1
            print(f"[send] [{i}/{len(targets)}] FAILED rc={rc}", file=sys.stderr)
            if not args.continue_on_error:
                return rc
    if failures:
        print(f"[send] {failures}/{len(targets)} file(s) failed", file=sys.stderr)
        return last_rc or 6
    print(f"[send] all {len(targets)} file(s) transferred OK")
    return 0


def _send_one(link: Link, path: Path, args: argparse.Namespace, chunk: int) -> int:
    file_size = path.stat().st_size
    print(f"[send] hashing {path.name} ({file_size:,} bytes)...")
    digest = hash_file_sha256(path)
    print(f"[send] sha256 = {digest.hex()}")

    name_bytes = path.name.encode("utf-8")
    if len(name_bytes) > 0xFFFF:
        print("[send] filename too long", file=sys.stderr)
        return 2
    hello = struct.pack(HELLO_FMT, PROTO_VERSION, chunk, file_size, digest, len(name_bytes)) + name_bytes

    accepted = False
    for attempt in range(args.retries + 1):
        link.send(T_HELLO, 0, hello)
        try:
            f = link.recv(timeout=args.timeout)
        except (TimeoutError, FrameError) as e:
            print(f"[send] HELLO {attempt + 1}: {e}")
            continue
        if f.ftype == T_HELLO_ACK:
            if f.payload[:1] == b"\x01":
                accepted = True
                break
            reason = f.payload[3:].decode("utf-8", "replace") if len(f.payload) > 3 else "(no reason)"
            print(f"[send] receiver rejected: {reason}", file=sys.stderr)
            return 3
    if not accepted:
        print("[send] HELLO_ACK never received", file=sys.stderr)
        return 4

    sent = 0
    seq = 0
    started = time.monotonic()
    last_print = 0.0
    with open(path, "rb") as f:
        while True:
            buf = f.read(chunk)
            if not buf:
                break
            seq += 1
            ok = False
            for attempt in range(args.retries + 1):
                link.send(T_DATA, seq, buf)
                try:
                    resp = link.recv(timeout=args.timeout)
                except (TimeoutError, FrameError) as e:
                    print(f"\n[send] seq {seq} ack wait: {e} -> retry")
                    continue
                if resp.ftype == T_ACK and resp.seq == seq:
                    ok = True
                    break
                if resp.ftype == T_NAK and resp.seq == seq:
                    print(f"\n[send] seq {seq} NAK -> retry")
                    continue
                print(f"\n[send] seq {seq} unexpected (type=0x{resp.ftype:02x} seq={resp.seq})")
            if not ok:
                print(f"\n[send] giving up at seq {seq}", file=sys.stderr)
                return 5
            sent += len(buf)
            now = time.monotonic()
            if now - last_print > 0.5 or sent == file_size:
                pct = sent * 100 / max(1, file_size)
                print(f"\r[send] {sent:,}/{file_size:,} ({pct:5.1f}%) {fmt_rate(sent, started)}",
                      end="", flush=True)
                last_print = now
    print()

    for attempt in range(args.retries + 1):
        link.send(T_EOF, 0)
        try:
            resp = link.recv(timeout=max(args.timeout, 30.0))
        except (TimeoutError, FrameError) as e:
            print(f"[send] EOF wait: {e} -> retry")
            continue
        if resp.ftype == T_EOF_ACK:
            ok = (resp.payload[:1] == b"\x01")
            print(f"[send] EOF_ACK: transport_integrity={'OK' if ok else 'MISMATCH'}")
            return 0 if ok else 6
    print("[send] EOF never acknowledged", file=sys.stderr)
    return 7


def cmd_recv(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    ser = open_serial(args.port, args.baud)
    link = Link(ser, read_timeout=args.timeout)
    print(f"[recv] listening on {args.port} @ {args.baud}, out_dir={out_dir}")

    while True:
        f: Optional[Frame] = None
        while f is None:
            try:
                f = link.recv(timeout=args.timeout)
            except TimeoutError:
                if args.wait_forever:
                    continue
                print("[recv] timeout waiting for HELLO", file=sys.stderr)
                return 4
            except FrameError as e:
                print(f"[recv] frame error: {e}, resyncing")
                continue

        if f.ftype != T_HELLO:
            continue

        if len(f.payload) < HELLO_FIXED:
            link.send(T_HELLO_ACK, 0, b"\x00" + struct.pack("!H", 11) + b"bad HELLO")
            continue
        ver, chunk, fsize, digest, namelen = struct.unpack(HELLO_FMT, f.payload[:HELLO_FIXED])
        try:
            name = f.payload[HELLO_FIXED:HELLO_FIXED + namelen].decode("utf-8")
        except UnicodeDecodeError:
            link.send(T_HELLO_ACK, 0, b"\x00" + struct.pack("!H", 8) + b"bad name")
            continue
        if ver != PROTO_VERSION:
            msg = f"version mismatch (peer={ver}, mine={PROTO_VERSION})".encode()
            link.send(T_HELLO_ACK, 0, b"\x00" + struct.pack("!H", len(msg)) + msg)
            continue

        safe_name = Path(name).name or "received.bin"
        target = out_dir / safe_name
        if target.exists() and not args.overwrite:
            msg = b"file exists; use --overwrite"
            link.send(T_HELLO_ACK, 0, b"\x00" + struct.pack("!H", len(msg)) + msg)
            continue
        print(f"[recv] HELLO file='{safe_name}' size={fsize:,} chunk={chunk} sha256={digest.hex()}")
        link.send(T_HELLO_ACK, 0, b"\x01" + struct.pack("!H", 0))

        rc = _do_recv(link, target, fsize, digest, args)
        if rc != 0 and not args.continuous:
            return rc
        if not args.continuous:
            return rc
        print("[recv] ready for next transfer")


def _do_recv(link: Link, target: Path, fsize: int, expected_digest: bytes, args) -> int:
    received = 0
    expected_seq = 1
    sha = hashlib.sha256()
    started = time.monotonic()
    last_print = 0.0
    last_acked = 0
    with open(target, "wb") as out:
        while received < fsize:
            try:
                f = link.recv(timeout=args.timeout)
            except TimeoutError:
                print(f"\n[recv] timeout -> NAK seq {expected_seq}")
                link.send(T_NAK, expected_seq, b"\x00")
                continue
            except FrameError as e:
                print(f"\n[recv] {e} -> NAK seq {expected_seq}")
                link.send(T_NAK, expected_seq, b"\x00")
                continue
            if f.ftype == T_HELLO:
                # sender retried HELLO — re-ack accept and keep going
                link.send(T_HELLO_ACK, 0, b"\x01" + struct.pack("!H", 0))
                continue
            if f.ftype != T_DATA:
                continue
            if f.seq == last_acked:
                link.send(T_ACK, f.seq)
                continue
            if f.seq != expected_seq:
                link.send(T_NAK, expected_seq, b"\x01")
                continue
            out.write(f.payload)
            sha.update(f.payload)
            received += len(f.payload)
            link.send(T_ACK, f.seq)
            last_acked = f.seq
            expected_seq += 1
            now = time.monotonic()
            if now - last_print > 0.5 or received == fsize:
                pct = received * 100 / max(1, fsize)
                print(f"\r[recv] {received:,}/{fsize:,} ({pct:5.1f}%) {fmt_rate(received, started)}",
                      end="", flush=True)
                last_print = now
    print()

    # Drain post-write frames: expect EOF, but tolerate one duplicate DATA
    for _ in range(3):
        try:
            f = link.recv(timeout=args.timeout)
        except (TimeoutError, FrameError) as e:
            print(f"[recv] EOF wait: {e}")
            return 8
        if f.ftype == T_EOF:
            break
        if f.ftype == T_DATA and f.seq == last_acked:
            link.send(T_ACK, f.seq)
            continue
    else:
        print("[recv] no EOF after retries")
        return 8

    actual = sha.digest()
    transport_ok = (actual == expected_digest)
    link.send(T_EOF_ACK, 0, b"\x01" if transport_ok else b"\x00")

    print(f"[recv] file written -> {target}")
    print(f"[recv] transport_sha256 actual   = {actual.hex()}")
    print(f"[recv] transport_sha256 expected = {expected_digest.hex()}")
    print(f"[recv] [1/2] transport integrity : {'OK' if transport_ok else 'MISMATCH'}")

    if not transport_ok:
        return 6

    if args.verify_zip or args.extract:
        if not zipfile.is_zipfile(target):
            print(f"[recv] [2/2] zip integrity      : SKIP (not a zip file)")
        else:
            with zipfile.ZipFile(target) as zf:
                bad = zf.testzip()
                if bad is None:
                    print(f"[recv] [2/2] zip CRC32 (testzip)  : OK ({len(zf.namelist())} entries)")
                else:
                    print(f"[recv] [2/2] zip CRC32 (testzip)  : MISMATCH on '{bad}'")
                    return 9
                if args.extract:
                    extract_dir = target.with_suffix("").as_posix() + "_extracted"
                    extract_path = Path(extract_dir)
                    extract_path.mkdir(parents=True, exist_ok=True)
                    fixed = _extract_with_encoding_fix(zf, extract_path, args.zip_encoding)
                    print(f"[recv] [2/2] extracted           : {fixed['count']} files -> {extract_path}"
                          + (f"  (re-encoded {fixed['fixed']} from {args.zip_encoding})"
                             if fixed["fixed"] else ""))
    return 0


def _extract_with_encoding_fix(zf: zipfile.ZipFile, dest: Path, fallback_encoding: str) -> dict:
    """Extract a ZipFile, repairing filenames stored in a non-UTF-8 codepage.

    Korean Windows ZIPs typically store names as CP949 without the UTF-8 flag,
    so Python decodes them as CP437 -> mojibake. We round-trip cp437 bytes back
    to the real codepage (default cp949) when the UTF-8 flag is absent.
    """
    count = 0
    fixed = 0
    for info in zf.infolist():
        original = info.filename
        utf8_flag = bool(info.flag_bits & 0x800)
        if not utf8_flag and fallback_encoding and fallback_encoding.lower() != "none":
            try:
                repaired = original.encode("cp437").decode(fallback_encoding)
                if repaired != original:
                    info.filename = repaired
                    fixed += 1
            except (UnicodeEncodeError, UnicodeDecodeError, LookupError):
                pass
        zf.extract(info, dest)
        if not info.is_dir():
            count += 1
    return {"count": count, "fixed": fixed}



def main() -> int:
    # ensure logs flush per-line when stdout is redirected to a file/pipe
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    p = argparse.ArgumentParser(prog="pcft", description="Point-to-point file transfer over serial.")
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", required=True, help="serial port (e.g. COM3, /dev/ttyUSB0)")
    common.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    common.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    common.add_argument("--retries", type=int, default=DEFAULT_RETRIES)

    s = sub.add_parser("send", parents=[common])
    s.add_argument("--file", required=True,
                   help="file path, OR a directory (then send files matching --pattern)")
    s.add_argument("--pattern", default="*.zip",
                   help="glob pattern when --file is a directory (default: *.zip)")
    s.add_argument("--chunk", type=int, default=DEFAULT_CHUNK)
    s.add_argument("--continue-on-error", action="store_true",
                   help="keep sending remaining files even if one fails")
    s.set_defaults(func=cmd_send)

    r = sub.add_parser("recv", parents=[common])
    r.add_argument("--out-dir", default=".")
    r.add_argument("--overwrite", action="store_true")
    r.add_argument("--continuous", action="store_true")
    r.add_argument("--wait-forever", action="store_true")
    r.add_argument("--verify-zip", action="store_true", help="if received file is a zip, run testzip()")
    r.add_argument("--extract", action="store_true", help="extract zip after verify (implies --verify-zip)")
    r.add_argument("--zip-encoding", default="cp949",
                   help="codepage for ZIP entries without UTF-8 flag (default cp949 for Korean Windows; "
                        "use 'none' to disable repair)")
    r.set_defaults(func=cmd_recv)

    args = p.parse_args()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n[abort] keyboard interrupt", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
