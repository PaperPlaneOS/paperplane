/* Stand-in for U-Boot's <linux/bug.h> (see compiler.h). */
#ifndef PP_UBOOT_LZ4_HOST_BUG_H
#define PP_UBOOT_LZ4_HOST_BUG_H
#define BUILD_BUG_ON(c) ((void)sizeof(char[1 - 2 * !!(c)]))
#endif
