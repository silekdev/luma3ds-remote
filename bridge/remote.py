"""Shared Rosalina TCP client, input encoding and screenshot conversion."""
import json
import os
import socket
import struct
import sys
import zlib

CFG = os.path.expanduser("~/.config/3ds-rc/config.json")
TCP_PORT = 4955
MAX_LISTING_LINES = 65536

BUTTONS = {"A": 0, "B": 1, "SELECT": 2, "START": 3, "RIGHT": 4, "LEFT": 5, "UP": 6, "DOWN": 7,
           "R": 8, "L": 9, "X": 10, "Y": 11}
IR_BUTTONS = {"ZR": 1, "ZL": 2}


class RemoteError(RuntimeError):
    """The console rejected a command or sent an invalid response."""


def load_cfg():
    try:
        with open(CFG) as f:
            cfg = json.load(f)
        if (not isinstance(cfg, dict) or not isinstance(cfg.get("ip"), str)
                or not cfg["ip"] or not isinstance(cfg.get("password"), str)
                or type(cfg.get("port", TCP_PORT)) is not int
                or not 1 <= cfg.get("port", TCP_PORT) <= 65535):
            raise RemoteError("invalid console configuration")
        return cfg
    except FileNotFoundError:
        raise RemoteError("not configured: run  3ds config <3ds-ip> <password>")


# ------------------------------------------------------------------ TCP
class Conn:
    def __init__(self, cfg, timeout=25):
        # InputRedirection startup and playback can each take up to 10 seconds.
        self.rle = None
        self.s = socket.create_connection((cfg["ip"], cfg.get("port", TCP_PORT)), timeout=timeout)
        self.f = self.s.makefile("rb")
        try:
            self.ok("AUTH " + cfg["password"])
        except BaseException:
            self.close(graceful=False)
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close(graceful=exc_type is None)

    def line(self):
        data = self.f.readline(65537)
        if len(data) > 65536:
            raise RemoteError("oversized response line")
        if not data.endswith(b"\n"):
            raise RemoteError("connection closed by 3DS")
        return data.decode("utf-8", "replace").rstrip("\r\n")

    def cmd(self, text):
        if any(c in text for c in ("\r", "\n", "\0")):
            raise ValueError("invalid command character")
        self.s.sendall(text.encode() + b"\n")
        return self.line()

    def read_exact(self, n):
        data = self.f.read(n)
        if len(data) != n:
            raise RemoteError("short read (%d of %d bytes)" % (len(data), n))
        return data

    def payload(self, text, max_size=None):
        reply = self.cmd(text)
        fields = reply.split()
        if len(fields) != 2 or fields[0] != "OK" or not fields[1].isdecimal():
            raise RemoteError(reply)
        size = int(fields[1])
        if size > sys.maxsize:
            raise RemoteError("invalid payload size")
        if max_size is not None and size > max_size:
            raise RemoteError("invalid payload size")
        if text.startswith("SHOT ") and size > 64 + 800 * 480 * 3:
            raise RemoteError("invalid payload size")
        return self.read_exact(size)

    def ok(self, text):
        reply = self.cmd(text)
        if reply.split(" ", 1)[0] != "OK":
            raise RemoteError(reply)
        if text == "INFO":
            self.rle = "rle=1" in reply.split()
        return reply

    def close(self, graceful=True):
        try:
            if graceful:
                self.s.settimeout(2)
                self.s.sendall(b"QUIT\n")
        except OSError:
            pass
        self.f.close()
        self.s.close()


# ----------------------------------------------------------------- images
def _rgb_row(r):
    px = bytearray(len(r))
    px[0::3], px[1::3], px[2::3] = r[2::3], r[1::3], r[0::3]
    return bytes(px)


def bmp_to_rgb(bmp):
    if len(bmp) < 54 or bmp[:2] != b"BM":
        raise RemoteError("invalid BMP header")
    off, = struct.unpack_from("<I", bmp, 10)
    w, h = struct.unpack_from("<ii", bmp, 18)
    if (w, h) not in ((320, 240), (400, 240), (800, 480)) or off + w * h * 3 != len(bmp):
        raise RemoteError("invalid screenshot dimensions")
    row = w * 3
    rows = []
    for y in range(h - 1, -1, -1):  # bottom-up BMP
        r = bmp[off + y * row: off + (y + 1) * row]
        rows.append(_rgb_row(r))
    return w, h, rows


def write_png(path, w, h, rows):
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def stack_images(top, bot):
    (tw, th, trows), (bw, bh, brows) = top, bot
    w = max(tw, bw)

    def pad(r, rw):
        left = (w - rw) // 2 * 3
        return b"\x00" * left + r + b"\x00" * (w * 3 - left - len(r))

    gap = [b"\x30" * (w * 3)] * 4
    return w, th + 4 + bh, [pad(r, tw) for r in trows] + gap + [pad(r, bw) for r in brows]


# ------------------------------------------------------------------ input
class Pad:
    """Builds InputRedirection packets (UDP port 4950)."""

    def __init__(self):
        self.buttons, self.ir_buttons, self.special = set(), set(), 0
        self.touch = None
        self.circle = (0.0, 0.0)
        self.cstick = (0.0, 0.0)

    def packet(self):
        hid = 0xFFF
        for b in self.buttons:
            hid &= ~(1 << BUTTONS[b])
        if self.touch:
            x = min(0xFFF, max(0, int(self.touch[0] * 4096 / 320)))
            y = min(0xFFF, max(0, int(self.touch[1] * 4096 / 240)))
            touch = (1 << 24) | (y << 12) | x
        else:
            touch = 0x02000000
        cx = 0x7FF + int(max(-1, min(1, self.circle[0])) * 0x5D0)
        cy = 0x7FF + int(max(-1, min(1, self.circle[1])) * 0x5D0)
        circle = (cy << 12) | cx
        btn = 0
        for b in self.ir_buttons:
            btn |= 1 << IR_BUTTONS[b]
        sx = 0x80 + int(max(-1, min(1, self.cstick[0])) * 0x7F)
        sy = 0x80 + int(max(-1, min(1, self.cstick[1])) * 0x7F)
        ir = (sy << 24) | (sx << 16) | (btn << 8) | 0x81
        return struct.pack("<IIIII", hid, touch, circle, ir, self.special)


def send_state(conn, pad, hold_ms):
    """Hold `pad` for hold_ms, timed on the 3DS itself (Wi-Fi jitter doesn't matter), then release."""
    vals = struct.unpack("<IIIII", pad.packet())
    conn.ok("PAD %x %x %x %x %x %d" % (vals + (max(1, int(hold_ms)),)))


def pad_for_buttons(names):
    pad = Pad()
    for n in names:
        n = n.upper()
        if n in BUTTONS:
            pad.buttons.add(n)
        elif n in IR_BUTTONS:
            pad.ir_buttons.add(n)
        elif n == "HOME":
            pad.special |= 1
        elif n == "POWER":
            pad.special |= 2
        else:
            raise RemoteError("unknown button: " + n)
    return pad


def _read_rle(conn, screen):
    """Read bounded, independently encoded chunks in framebuffer (bottom-up) order."""
    reply = conn.ok("SHOTR " + screen).split()
    if len(reply) != 3 or reply[2] != "240" or reply[1] not in ("320", "400", "800"):
        raise RemoteError("invalid SHOTR dimensions")
    width = int(reply[1])
    stride = width * 3
    rows = []
    while len(rows) < 240:
        raw, size = struct.unpack("<HH", conn.read_exact(4))
        if not (0 < size <= raw <= 4608 and raw % stride == 0 and
                raw <= (240 - len(rows)) * stride):
            raise RemoteError("invalid SHOTR block length")
        data = conn.read_exact(size)
        if size != raw:
            if size % 4:
                raise RemoteError("invalid SHOTR run length")
            pixels = bytearray()
            for i in range(0, size, 4):
                count = data[i]
                if not count or len(pixels) + 3 * count > raw:
                    raise RemoteError("invalid SHOTR pixel count")
                pixels.extend(data[i+1:i+4] * count)
            if len(pixels) != raw:
                raise RemoteError("incomplete SHOTR block")
            data = pixels
        for offset in range(0, raw, stride):
            rows.append(_rgb_row(data[offset:offset+stride]))
    rows.reverse()
    if width == 800:
        rows = [row for row in rows for _ in range(2)]
    return width, len(rows), rows


def capture(conn, screen, rle=False):
    """Return one or both screens as RGB. Negotiate compression before capture."""
    if rle and conn.rle is None:
        conn.ok("INFO")

    def read(name):
        if rle and conn.rle:
            return _read_rle(conn, name)
        return bmp_to_rgb(conn.payload("SHOT " + name))

    if screen == "both":
        return stack_images(read("TOP"), read("BOT"))
    return read({"top": "TOP", "bot": "BOT", "topr": "TOPR"}[screen])
