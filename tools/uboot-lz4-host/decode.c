/*
 * U-Boot's own LZ4 decoder (lib/lz4_wrapper.c and lib/lz4.c of U-Boot v2026.01, the source of both chips' loaders:
 * unchanged copies in u-boot/ here) on the host.
 * image/common.py builds and runs it on every Image-lz4.uimg it puts on BOOT and
 * compares the output with the kernel (image/boot/rockchip.py and image/boot/extlinux.py).
 *
 *     decode PAYLOAD OUT_LIMIT OUTPUT
 *
 * PAYLOAD is the uImage's data (the LZ4 frame). OUT_LIMIT is the output room, as bootm gives
 * it (CONFIG_SYS_BOOTM_LEN). Writes what ulz4fn wrote to OUTPUT. Exit status 0 only if
 * ulz4fn returned 0: any other result makes bootm reset the board (boot/bootm.c).
 * Build: cc -std=gnu99 -I tools/uboot-lz4-host -I tools/uboot-lz4-host/u-boot/include
 *        -I tools/uboot-lz4-host/u-boot/lib -o decode decode.c
 */
#include <stdio.h>
#include <stdlib.h>

#include "lz4_wrapper.c"

int main(int argc, char **argv)
{
	FILE *in, *out;
	long size;
	size_t srcn, dstn, limit;
	void *src, *dst;
	int ret;

	if (argc != 4) {
		fprintf(stderr, "usage: %s PAYLOAD OUT_LIMIT OUTPUT\n", argv[0]);
		return 2;
	}
	in = fopen(argv[1], "rb");
	if (!in || fseek(in, 0, SEEK_END) || (size = ftell(in)) < 0 || fseek(in, 0, SEEK_SET))
		return 2;
	srcn = (size_t)size;
	limit = strtoul(argv[2], NULL, 0);
	src = malloc(srcn ? srcn : 1);
	dst = malloc(limit ? limit : 1);
	if (!src || !dst || fread(src, 1, srcn, in) != srcn)
		return 2;
	fclose(in);
	dstn = limit;
	ret = ulz4fn(src, srcn, dst, &dstn);
	printf("ulz4fn returned %d, %zu bytes out\n", ret, dstn);
	if (ret)
		return 1;
	out = fopen(argv[3], "wb");
	if (!out || fwrite(dst, 1, dstn, out) != dstn || fclose(out))
		return 2;
	return 0;
}
