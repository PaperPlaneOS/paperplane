/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Synthetic state files, tested through the interface used by task_load_handler. */
#include <libretro.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <streams/interface_stream.h>
#include <zstd.h>

enum { chunk = 131072, size = chunk * 2 + 17 };
static unsigned char state[size] = "RASTATE\1MEM ";
static unsigned char decoded[size + 1], file[size * 2] = "#RZIPv\2#";

static void put32(unsigned char *p, unsigned n)
{
   for (int i = 0; i < 4; i++)
      p[i] = n >> (8 * i);
}

static void check(const void *bytes, size_t len, int valid)
{
   FILE *f = fopen("test.state.auto", "wb");
   assert(f && fwrite(bytes, 1, len, f) == len);
   assert(!fclose(f));
   intfstream_t *s = intfstream_open_rzip_file("test.state.auto", RETRO_VFS_FILE_ACCESS_READ);
   if (valid)
   {
      assert(s && intfstream_get_size(s) == size);
      assert(intfstream_read(s, decoded, 31) == 31);
      assert(intfstream_read(s, decoded + 31, size - 30) == size - 31);
      assert(!memcmp(decoded, state, size));
      assert(intfstream_read(s, decoded, 1) == 0);
      intfstream_rewind(s);
      assert(intfstream_read(s, decoded, size) == size);
      assert(!memcmp(decoded, state, size));
   }
   else if (s)
      assert(intfstream_read(s, decoded, size) < 0);
   if (s)
   {
      intfstream_close(s);
      free(s);
   }
}

int main(void)
{
   put32(state + 12, size - 16);
   for (unsigned i = 16; i < size; i++)
      state[i] = i * 17 + i / 311;
   check(state, size, 1);

   put32(file + 8, chunk);
   put32(file + 12, size);
   size_t len = 20;
   for (unsigned i = 0; i < size; i += chunk)
   {
      size_t n = ZSTD_compress(file + len + 4, sizeof(file) - len - 4,
            state + i, size - i < chunk ? size - i : chunk, 3);
      assert(!ZSTD_isError(n));
      put32(file + len, n);
      len += 4 + n;
   }
   check(file, len, 1);
   check(file, 8, 0);
   check(file, 23, 0);
   check(file, len - 1, 0);
   file[24] ^= 1;
   check(file, len, 0);
   file[24] ^= 1;
   put32(file + 12, size - 1);
   check(file, len, 0);
   put32(file + 12, size);
   put32(file + 20, UINT32_MAX);
   check(file, len, 0);
   put32(file + 8, UINT32_MAX);
   check(file, len, 0);

   intfstream_t *s = intfstream_open_rzip_file("test.state.auto", RETRO_VFS_FILE_ACCESS_WRITE);
   assert(s && intfstream_write(s, state, size) == size);
   assert(!intfstream_close(s));
   free(s);
   FILE *f = fopen("test.state.auto", "rb");
   assert(f);
   len = fread(file, 1, sizeof(file), f);
   fclose(f);
   assert(len > 24 && !memcmp(file, "#RZIPv\1#", 8));
   check(file, len, 1);
   check(file, len - 1, 0);
   return 0;
}
