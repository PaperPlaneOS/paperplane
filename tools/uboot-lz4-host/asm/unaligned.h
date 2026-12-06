/* Stand-in for U-Boot's <asm/unaligned.h> (see compiler.h). */
#ifndef PP_UBOOT_LZ4_HOST_UNALIGNED_H
#define PP_UBOOT_LZ4_HOST_UNALIGNED_H
#include <linux/types.h>
#define get_unaligned(p) ({ __typeof__(*(p)) _v; memcpy(&_v, (p), sizeof(_v)); _v; })
#define put_unaligned(v, p) do { __typeof__(*(p)) _v = (v); memcpy((p), &_v, sizeof(_v)); } while (0)
static inline u16 get_unaligned_le16(const void *p) { return get_unaligned((const u16 *)p); }
static inline u32 get_unaligned_le32(const void *p) { return get_unaligned((const u32 *)p); }
#endif
