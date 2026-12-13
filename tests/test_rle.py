"""Cross-check the firmware's actual encoder with the bridge decoder."""
import io
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from remote import RemoteError, capture

INCLUDE = Path(__file__).resolve().parents[1] / "sysmodules/rosalina/include"
HARNESS = """
#include <stdio.h>
#include "remote_rle.h"
int main(void) {
    uint8_t src[4608], dst[4608];
    uint16_t n;
    while (fread(&n, 2, 1, stdin) == 1) {
        if (n > sizeof(src) || n % 3 || fread(src, 1, n, stdin) != n) return 1;
        uint16_t len = RcRle_Encode(dst, src, n);
        fwrite(&n, 2, 1, stdout);
        fwrite(&len, 2, 1, stdout);
        fwrite(len < n ? dst : src, 1, len, stdout);
    }
    return 0;
}
"""


class Stream:
    rle = True

    def __init__(self, width, data):
        self.width = width
        self.read_exact = io.BytesIO(data).read

    def ok(self, cmd):
        return f"OK {self.width} 240"


class RleTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_lossless_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "encode"
            subprocess.run(["cc", "-I", INCLUDE, "-x", "c", "-", "-o", exe],
                           input=HARNESS.encode(), check=True)
            for width in (320, 400, 800):
                rows = []
                source = bytearray()
                for y in range(240):
                    # Alternate long runs (including >255) with incompressible rows.
                    row = b"".join(bytes((y, 42, x % 256 if y % 2 else 1)) for x in range(width))
                    rows.append(row)
                    source.extend(struct.pack("<H", len(row)))
                    source.extend(row)
                encoded = subprocess.check_output([exe], input=source)
                self.assertLess(len(encoded), len(source))
                w, h, image = capture(Stream(width, encoded), "top", rle=True)
                self.assertEqual((w, h), (width, 480 if width == 800 else 240))
                expected = [r for r in reversed(rows) for _ in range(h // 240)]
                for bgr, rgb in zip(expected, image):
                    self.assertEqual(rgb[::3], bgr[2::3])
                    self.assertEqual(rgb[1::3], bgr[1::3])
                    self.assertEqual(rgb[2::3], bgr[::3])

    def test_invalid_frame(self):
        for raw, wire in [(0, b""), (960, bytes(4)), (960, bytes(3)),
                          (960, b"\xffabc" * 2), (960, b"\x01abc"), (963, bytes(4))]:
            with self.assertRaises(RemoteError):
                capture(Stream(320, struct.pack("<HH", raw, len(wire)) + wire), "bot", rle=True)
