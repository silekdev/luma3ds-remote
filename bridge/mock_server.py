#!/usr/bin/env python3
"""Mock of the Rosalina remote-control server, for testing the bridge without a 3DS."""
import os
import re
import socket
import socketserver
import struct
import tempfile
import threading
import time

ROOT = "/tmp/mock-sd"
PW = "testpw"


def bmp(w, h, color):
    data = bytes(color) * (w * h)
    hdr = bytearray(0x40)
    hdr[0:2] = b"BM"
    struct.pack_into("<I", hdr, 2, 0x40 + len(data))
    struct.pack_into("<I", hdr, 10, 0x40)
    struct.pack_into("<IiiHHI", hdr, 14, 40, w, h, 1, 24, 0)
    return bytes(hdr) + data


def serve(c, server=None):
    f = c.makefile("rb")
    def rl():
        data = f.readline(320)
        if b"\x00" in data or (len(data) == 320 and not data.endswith(b"\n")):
            raise ValueError("invalid command line")
        return data.decode("ascii").rstrip("\r\n")
    auth = rl()
    if server is not None:
        server.commands.append(auth)
    if auth != "AUTH " + (server.password if server else PW):
        c.sendall(b"ERR auth\n")
        return
    c.sendall(b"OK rosalina-rc 1\n")
    while True:
        line = rl()
        if not line:
            return
        if server is not None:
            server.commands.append(line)
            if server.fail_command and line.startswith(server.fail_command):
                c.sendall(b"ERR injected failure\n")
                continue
        cmd, _, args = line.partition(" ")
        def p(path):
            root = os.path.realpath(server.root if server else ROOT)
            resolved = os.path.realpath(os.path.join(root, path.lstrip("/")))
            if os.path.commonpath((root, resolved)) != root:
                raise ValueError("path outside mock root")
            return resolved
        if cmd == "PING": c.sendall(b"OK pong\n")
        elif cmd == "INFO":
            capability = b" batch=1" if server and server.batch else b""
            capability += b" drag=1" if server and server.drag else b""
            capability += b" rle=1" if server and server.rle else b""
            c.sendall(b"OK n3ds=1 top=400 3d=0 input=0 port=4955 ver=1" + capability + b"\n")
        elif cmd == "PAD": c.sendall(b"OK\n")
        elif cmd == "DRAG" and server and server.drag:
            fields = args.split(" ")
            if (len(fields) == 5 and all(v.isdecimal() for v in fields)
                    and all(int(v) < limit for v, limit in zip(fields, (320, 240, 320, 240, 10001)))
                    and int(fields[-1]) > 0):
                c.sendall(b"OK\n")
            else:
                c.sendall(b"ERR syntax\n")
        elif cmd == "BATCH":
            records = args.split()
            valid = (bool(server and server.batch) and 1 <= len(records) <= 6
                     and args == " ".join(records))
            total = 0
            for record in records:
                fields = record.split(",")
                if len(fields) != 5 or not all(re.fullmatch(r"[0-9a-f]+", v) for v in fields[:3]) or not all(re.fullmatch(r"[0-9]+", v) for v in fields[3:]):
                    valid = False
                    break
                hold, after = map(int, fields[3:])
                hid, touch, ir = (int(value, 16) for value in fields[:3])
                if (not 1 <= hold <= 10000 or not 0 <= after <= 10000
                        or hid > 0xfff
                        or not (touch == 0x2000000 or 0x1000000 <= touch <= 0x1ffffff)
                        or ir not in (0x80800081, 0x80800281, 0x80800481, 0x80800681)):
                    valid = False
                total += hold + after
            if valid and total <= 10000:
                if server.batch_delay:
                    time.sleep(total / 1000)
                c.sendall(b"OK\n")
            else:
                c.sendall(b"ERR syntax\n")
        elif cmd == "INPUT": c.sendall(b"OK\n")
        elif cmd == "SHOTR" and server and server.rle and args in ("TOP", "TOPR", "BOT"):
            width = 400 if args in ("TOP", "TOPR") else 320
            color = bytes((255, 0, 0) if width == 400 else (0, 255, 0))
            c.sendall(("OK %d 240\n" % width).encode())
            for row in range(0, 240, 3):
                pixels = width * min(3, 240 - row)
                raw = color * pixels
                if row % 2:
                    wire = raw
                else:
                    wire = b"".join(bytes((min(255, pixels - start),)) + color
                                    for start in range(0, pixels, 255))
                c.sendall(struct.pack("<HH", len(raw), len(wire)) + wire)
        elif cmd == "SHOT":
            b = bmp(400, 240, (255, 0, 0)) if args in ("TOP", "TOPR") else bmp(320, 240, (0, 255, 0))
            c.sendall(b"OK %d\n" % len(b) + b)
        elif cmd == "LS":
            c.sendall(b"OK\n")
            for n in sorted(os.listdir(p(args))):
                fp = p(os.path.join(args, n))
                c.sendall(b"%s %d %s\n" % (b"d" if os.path.isdir(fp) else b"f", 0 if os.path.isdir(fp) else os.path.getsize(fp), n.encode()))
            c.sendall(b".\n")
        elif cmd == "GET":
            with open(p(args), "rb") as file:
                data = file.read()
            c.sendall(b"OK %d\n" % len(data) + data)
        elif cmd == "PUT":
            n, _, path = args.partition(" ")
            if not n.isdecimal() or not path:
                raise ValueError("invalid PUT syntax")
            size = int(n)
            data = f.read(size)
            if len(data) != size:
                raise ValueError("short PUT payload")
            with open(p(path), "wb") as file:
                file.write(data)
            c.sendall(b"OK\n")
        elif cmd == "MKDIR":
            os.makedirs(p(args), exist_ok=True)
            c.sendall(b"OK\n")
        elif cmd == "RM":
            os.remove(p(args))
            c.sendall(b"OK\n")
        elif cmd == "MV":
            a, b2 = args.split("\t")
            os.rename(p(a), p(b2))
            c.sendall(b"OK\n")
        elif cmd == "QUIT":
            c.sendall(b"OK bye\n")
            return
        else: c.sendall(b"ERR unknown\n")


def udp():
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.bind(("127.0.0.1", 4950))
    with open("/tmp/mock-udp.log", "w") as log:
        while True:
            d, _ = u.recvfrom(64)
            log.write(" ".join("%08x" % v for v in struct.unpack("<IIIII", d)) + "\n")
            log.flush()



class MockServer(socketserver.ThreadingTCPServer):
    """Loopback test server. Port zero requests an available ephemeral port."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port=0, batch=True, password=PW, fail_command=None, batch_delay=True, rle=False, drag=True):
        self._root_dir = tempfile.TemporaryDirectory(prefix="mock-3ds-")
        self.root = self._root_dir.name
        self.batch = batch
        self.drag = drag
        self.rle = rle
        self.password = password
        self.fail_command = fail_command
        self.batch_delay = batch_delay
        self.commands = []
        self.connections = 0
        super().__init__(("127.0.0.1", port), _Handler)
        self.thread = None

    @property
    def port(self):
        return self.server_address[1]

    def __enter__(self):
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.shutdown()
        self.server_close()
        self.thread.join()
        self._root_dir.cleanup()


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(30)
        self.server.connections += 1
        try:
            serve(self.request, self.server)
        except (ValueError, OSError):
            try:
                self.request.sendall(b"ERR file\n")
            except OSError:
                pass


def main():
    os.makedirs(ROOT, exist_ok=True)
    threading.Thread(target=udp, daemon=True).start()
    with MockServer(port=4955, batch=True, rle=True) as server:
        server.root = ROOT
        try:
            server.thread.join()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
