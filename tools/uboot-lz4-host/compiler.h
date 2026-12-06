/*
 * Stand-ins for the U-Boot headers that u-boot/lib/lz4_wrapper.c and the lz4.c it includes need (U-Boot v2026.01,
 * unchanged copies in u-boot/ here), so both build on the host. Only what those two files use. Little-endian hosts
 * only, as the devices are. Used by image/common.py (decode.c).
 */
#ifndef PP_UBOOT_LZ4_HOST_COMPILER_H
#define PP_UBOOT_LZ4_HOST_COMPILER_H

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "a little-endian host is needed, as U-Boot on the device is"
#endif

/* U-Boot proper, not SPL: lz4.c's fixed-size copies are __builtin_memcpy. */
#define CONFIG_IS_ENABLED(option) 0

#endif
