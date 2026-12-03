/*
 * Stand-in for U-Boot's <common.h>, so that tools/uboot-lz4-host/u-boot/lib/lz4_wrapper.c (and the lz4.c it
 * includes) build unchanged on the host. Only what those two files use. Little-endian hosts
 * only, like the device. Used by image/common.py (decode.c).
 */
#ifndef PP_UBOOT_LZ4_HOST_COMMON_H
#define PP_UBOOT_LZ4_HOST_COMMON_H

#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "a little-endian host is needed, as U-Boot on the device is"
#endif

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;

#define __packed __attribute__((packed))
#define likely(x) __builtin_expect(!!(x), 1)
#define unlikely(x) __builtin_expect(!!(x), 0)
#define le16_to_cpu(x) ((u16)(x))
#define le32_to_cpu(x) ((u32)(x))
#define min(x, y) ((x) < (y) ? (x) : (y))

#endif
