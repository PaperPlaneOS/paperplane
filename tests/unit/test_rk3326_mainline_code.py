#!/usr/bin/env python3
"""Host tests of the RK3326 mainline U-Boot's changed library code (chips/rk3326/loader-mainline/patches): patch 1106
(LZ4 with word copies) and patch 1107 (memmove backwards in words), compiled on the host from the pinned U-Boot source
with the patches applied, against the unchanged code and the C library.

Run with: python3 -I tests/unit/test_rk3326_mainline_code.py

- LZ4: lib/lz4_wrapper.c (which includes lib/lz4.c) as U-Boot proper builds it after patch 1106 (CONFIG_XPL_BUILD
  unset: the hot path's fixed-size copies are __builtin_memcpy) and as the pinned source has it, each with small
  stand-in headers. Both decode LZ4 frames made the way the kernel's are (lz4 -9, 4 MiB independent blocks, content
  checksum) to the same bytes as the input: generated data with every short match offset, and the RK3326 kernel
  Image when a kernel build is in work/.
- memmove: the patched function, cut out of lib/string.c, against the C library's memmove for every overlap of
  0-40 bytes at every alignment of both ends, and a few long moves.

Skipped when the pinned U-Boot archive (work/src/loader-h700, tools/fetch.py) or a C compiler, patch(1) or lz4(1)
is missing. The archive is checked against its pin and read as data; only the files the patches touch are taken
from it. Host only, standard library only; writes only its scratch folder (removed afterwards); no bytecode.
"""

import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = "chips/rk3326/loader-mainline"
PATCHES = ("1106-lz4-word-copies-in-u-boot-proper.patch", "1107-memmove-backward-in-words.patch")
FILES = ("lib/Makefile", "lib/lz4.c", "lib/lz4_wrapper.c", "lib/string.c", "include/u-boot/lz4.h")
KERNEL = os.path.join(ROOT, "work", "kernel-build", "rk3326ml", "g7")

# Stand-ins for the U-Boot headers lib/lz4_wrapper.c and lib/lz4.c include (little-endian hosts, as the device).
SHIM = {
    "compiler.h": "#define CONFIG_IS_ENABLED(option) 0\n",
    "image.h": "#define LZ4F_MAGIC 0x184D2204\n",
    "linux/types.h": "#include <stddef.h>\n#include <stdint.h>\n#include <string.h>\n#include <errno.h>\n"
                     "typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef uint64_t u64;\n",
    "linux/kernel.h": "#include <linux/types.h>\n#define likely(x) __builtin_expect(!!(x), 1)\n"
                      "#define unlikely(x) __builtin_expect(!!(x), 0)\n"
                      "#define min(x, y) ((x) < (y) ? (x) : (y))\n",
    "linux/bug.h": "#define BUILD_BUG_ON(c) ((void)sizeof(char[1 - 2 * !!(c)]))\n",
    "asm/sections.h": "#define __rcode\n",
    "asm/unaligned.h": "#include <linux/types.h>\n"
                       "#define get_unaligned(p) ({ __typeof__(*(p)) _v; memcpy(&_v, (p), sizeof(_v)); _v; })\n"
                       "#define put_unaligned(v, p) do { __typeof__(*(p)) _v = (v); memcpy((p), &_v, sizeof(_v)); }"
                       " while (0)\n"
                       "static inline u16 get_unaligned_le16(const void *p) { return get_unaligned((const u16 *)p); }\n"
                       "static inline u32 get_unaligned_le32(const void *p) { return get_unaligned((const u32 *)p); }\n",
}

DECODE_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include "lz4_wrapper.c"

int main(int argc, char **argv)
{
	FILE *in = fopen(argv[1], "rb"), *out;
	long size;
	size_t limit = strtoul(argv[2], NULL, 0), dstn = limit;
	void *src, *dst;
	int ret;

	if (!in || fseek(in, 0, SEEK_END) || (size = ftell(in)) < 0 || fseek(in, 0, SEEK_SET))
		return 2;
	src = malloc(size + 1);
	dst = malloc(limit);
	if (!src || !dst || fread(src, 1, size, in) != (size_t)size)
		return 2;
	ret = ulz4fn(src, size, dst, &dstn);
	if (ret)
		return 1;
	out = fopen(argv[3], "wb");
	return !out || fwrite(dst, 1, dstn, out) != dstn || fclose(out) ? 2 : 0;
}
"""

MEMMOVE_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
typedef unsigned long ulong;
typedef uint32_t u32;
#define __rcode
#define __used
#define memmove pp_memmove
FUNCTION
#undef memmove

static unsigned char a[512] __attribute__((aligned(16))), b[512] __attribute__((aligned(16)));

static int one(size_t src, size_t dst, size_t len)
{
	size_t i;

	for (i = 0; i < sizeof(a); i++)
		a[i] = b[i] = (unsigned char)(i * 7 + 3);
	if (pp_memmove(a + dst, a + src, len) != a + dst)
		return 1;
	memmove(b + dst, b + src, len);
	return memcmp(a, b, sizeof(a)) != 0;
}

int main(void)
{
	size_t src, delta, len, n = 0;

	for (src = 0; src < 16; src++)
		for (delta = 0; delta <= 24; delta++)
			for (len = 0; len <= 40; len++, n += 2)
				if (one(src, src + delta, len) || one(src + delta, src, len)) {
					printf("bad src %zu delta %zu len %zu\n", src, delta, len);
					return 1;
				}
	for (src = 0; src < 8; src++)
		for (delta = 1; delta < 24; delta++, n++)
			if (one(src, src + delta, 400)) {
				printf("bad long src %zu delta %zu\n", src, delta);
				return 1;
			}
	printf("%zu moves\n", n);
	return 0;
}
"""


def tool(name):
    return shutil.which(name)


def read_text(path):
    with open(path) as fh:
        return fh.read()


def source_pin():
    recipe = json.loads(read_text(os.path.join(ROOT, HERE, "loader.json")))
    return json.loads(read_text(os.path.join(ROOT, recipe["sources"]["u-boot"])))["source"]


def lz4_frame(data: bytes) -> bytes:
    """An LZ4 frame as the kernel's (lz4 -9; 4 MiB independent blocks; content checksum)."""
    return subprocess.run(["lz4", "-9", "-B7", "-BI", "-q", "-c"], input=data, capture_output=True, check=True).stdout


def test_data() -> bytes:
    """About 6 MiB: text, random bytes, zero runs, and repeats of every period 1-20 (short match offsets)."""
    rng = random.Random(1106)
    parts = []
    for period in range(1, 21):
        unit = bytes(rng.randrange(256) for _ in range(period))
        parts.append(unit * (60000 // period + 1))
        parts.append(bytes(rng.randrange(256) for _ in range(rng.randrange(1, 40))))
    with open(os.path.join(ROOT, HERE, "u-boot.fragment"), "rb") as fh:
        text = fh.read()
    parts.append(text * 400)
    parts.append(rng.randbytes(1500000))
    parts.append(b"\0" * 700000)
    for _ in range(3000):
        parts.append(rng.randbytes(rng.randrange(1, 300)) * rng.randrange(1, 6))
    return b"".join(parts)


class PatchedLibraryCode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name in ("cc", "patch", "lz4"):
            if not tool(name):
                raise unittest.SkipTest(f"{name} not found")
        pin = source_pin()
        archive = os.path.join(ROOT, "work", "src", "loader-h700", pin["saved_as"])
        if not os.path.isfile(archive):
            raise unittest.SkipTest(f"no {archive} (tools/fetch.py)")
        with open(archive, "rb") as fh:
            blob = fh.read()
        if hashlib.sha256(blob).hexdigest() != pin["sha256"]:
            raise AssertionError(f"{archive} is not the pinned archive")
        cls.tmp = tempfile.mkdtemp(prefix="pp-rk3326-mainline-code-")
        cls.trees = {}
        with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
            members = {m.name: m for m in tar.getmembers()}
            contents = {}
            for rel in FILES:
                member = members[f"{pin['unpacks_to']}/{rel}"]
                if not member.isfile():
                    raise AssertionError(f"{rel} is not a file in the archive")
                contents[rel] = tar.extractfile(member).read()
        for kind in ("pinned", "patched"):
            tree = os.path.join(cls.tmp, kind)
            for rel, data in contents.items():
                os.makedirs(os.path.dirname(os.path.join(tree, rel)), exist_ok=True)
                with open(os.path.join(tree, rel), "wb") as fh:
                    fh.write(data)
            cls.trees[kind] = tree
        for name in PATCHES:
            with open(os.path.join(ROOT, HERE, "patches", name), "rb") as fh:
                run = subprocess.run(["patch", "-p1", "--fuzz=0", "--no-backup-if-mismatch", "-s"], stdin=fh,
                                     cwd=cls.trees["patched"], capture_output=True, text=True)
            if run.returncode:
                raise AssertionError(f"{name} does not apply: {run.stdout}{run.stderr}")
        shim = os.path.join(cls.tmp, "shim")
        for rel, text in SHIM.items():
            os.makedirs(os.path.dirname(os.path.join(shim, rel)), exist_ok=True)
            guard = "PP_SHIM_" + re.sub(r"\W", "_", rel).upper()
            with open(os.path.join(shim, rel), "w") as fh:
                fh.write(f"#ifndef {guard}\n#define {guard}\n{text}#endif\n")
        cls.decoders = {}
        for kind, tree in cls.trees.items():
            src = os.path.join(tree, "decode.c")
            with open(src, "w") as fh:
                fh.write(DECODE_C)
            out = os.path.join(cls.tmp, f"decode-{kind}")
            cls.compile(["-I", shim, "-I", os.path.join(tree, "include"), "-I", os.path.join(tree, "lib"),
                         "-o", out, src])
            cls.decoders[kind] = out

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def compile(cls, args):
        run = subprocess.run(["cc", "-std=gnu99", "-O2", "-fno-builtin", "-w"] + args, capture_output=True, text=True)
        if run.returncode:
            raise AssertionError(f"cc {' '.join(args)}: {run.stderr[:2000]}")

    def decode(self, kind: str, frame: bytes, limit: int) -> bytes:
        src, dst = os.path.join(self.tmp, "frame.lz4"), os.path.join(self.tmp, f"out-{kind}")
        with open(src, "wb") as fh:
            fh.write(frame)
        run = subprocess.run([self.decoders[kind], src, str(limit), dst], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, f"{kind}: ulz4fn failed")
        with open(dst, "rb") as fh:
            return fh.read()

    def test_the_patch_is_what_the_hot_path_uses(self):
        lz4 = read_text(os.path.join(self.trees["patched"], "lib/lz4.c"))
        self.assertIn("#define LZ4_memcpy(dst, src, size) __builtin_memcpy(dst, src, size)", lz4)
        self.assertEqual(len(re.findall(r"\bLZ4_memcpy\(op", lz4)), 5, "the five fixed-size copies of the hot path")
        wrapper = read_text(os.path.join(self.trees["patched"], "lib/lz4_wrapper.c"))
        self.assertIn("allow_unaligned();", wrapper)
        makefile = read_text(os.path.join(self.trees["patched"], "lib/Makefile"))
        self.assertIn("CFLAGS_lz4_wrapper.o += -mno-strict-align", makefile)

    def test_lz4_generated_data_decodes_the_same(self):
        data = test_data()
        frame = lz4_frame(data)
        for kind in ("pinned", "patched"):
            with self.subTest(kind):
                self.assertEqual(self.decode(kind, frame, 0x4000000), data)

    def test_lz4_the_kernel_decodes_the_same(self):
        image = os.path.join(KERNEL, "Image")
        if not os.path.isfile(image):
            self.skipTest(f"no kernel build in {KERNEL}")
        with open(image, "rb") as fh:
            data = fh.read()
        frame = lz4_frame(data)
        self.assertEqual(self.decode("patched", frame, 0x4000000), data)

    def test_lz4_output_room_is_still_enforced(self):
        data = test_data()[:3000000]
        frame = lz4_frame(data)
        src, dst = os.path.join(self.tmp, "short.lz4"), os.path.join(self.tmp, "short.out")
        with open(src, "wb") as fh:
            fh.write(frame)
        run = subprocess.run([self.decoders["patched"], src, str(len(data) - 1), dst], capture_output=True)
        self.assertEqual(run.returncode, 1, "ulz4fn must fail when the output room is too small")

    def test_memmove_matches_the_c_library(self):
        text = read_text(os.path.join(self.trees["patched"], "lib/string.c"))
        match = re.search(r"^__rcode __used void \*memmove\(void \*dest, const void \*src, size_t count\)\n\{.*?^\}\n",
                          text, re.M | re.S)
        self.assertIsNotNone(match, "memmove not found in lib/string.c")
        function = match.group(0)
        self.assertIn("PaperPlane: the backward copy", function)
        src = os.path.join(self.tmp, "memmove.c")
        with open(src, "w") as fh:
            fh.write(MEMMOVE_C.replace("FUNCTION", function))
        out = os.path.join(self.tmp, "memmove-test")
        self.compile(["-o", out, src])
        run = subprocess.run([out], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout)


if __name__ == "__main__":
    unittest.main()
