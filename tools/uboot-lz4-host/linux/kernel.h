/* Stand-in for U-Boot's <linux/kernel.h> (see compiler.h). */
#ifndef PP_UBOOT_LZ4_HOST_KERNEL_H
#define PP_UBOOT_LZ4_HOST_KERNEL_H
#include <linux/types.h>
#define likely(x) __builtin_expect(!!(x), 1)
#define unlikely(x) __builtin_expect(!!(x), 0)
#define min(x, y) ((x) < (y) ? (x) : (y))
#endif
