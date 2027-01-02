/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Stands in an arm64 SDK container for the compiler proper (cc1, cc1plus, lto1) and the assembler, and starts the same
 * version of it built for this x86-64 computer (/pp-cross, tools/devenv/cross/docker). The compiler driver, the linker
 * and everything else of the build stay the container's own, so paths, options and results do too.
 *
 * Debian's cross compiler looks for headers in folders of its own. It is given the native compiler's list instead
 * (gcc -E -v), in its order, after the command line's folders. */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define TARGET "aarch64-linux-gnu"

static const char *const cxx_dirs[] = {
	"/usr/include/c++/" GCC_MAJOR, "/usr/include/" TARGET "/c++/" GCC_MAJOR, "/usr/include/c++/" GCC_MAJOR "/backward"};
static const char *const c_dirs[] = {
	"/usr/lib/gcc/" TARGET "/" GCC_MAJOR "/include", "/usr/local/include", "/usr/include/" TARGET, "/usr/include"};

int main(int argc, char **argv)
{
	const char *name = strrchr(argv[0], '/') ? strrchr(argv[0], '/') + 1 : argv[0];
	if (!strncmp(name, TARGET "-", sizeof TARGET))
		name += sizeof TARGET;
	int cxx = !strcmp(name, "cc1plus"), headers = cxx || !strcmp(name, "cc1");
	char tool[64], **out = calloc((size_t)argc + 32, sizeof *out);
	int n = 0;
	if (!out || snprintf(tool, sizeof tool, "/pp-cross/" GCC_MAJOR "/%s", name) >= (int)sizeof tool)
		return 1;
	out[n++] = "/pp-cross/lib/ld-linux-x86-64.so.2";
	out[n++] = "--library-path";
	out[n++] = "/pp-cross/lib";
	out[n++] = "--argv0";
	out[n++] = argv[0];
	out[n++] = tool;
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "-nostdinc"))
			headers = 0;
		else if (!strcmp(argv[i], "-nostdinc++"))
			cxx = 0;
		else if (!strcmp(argv[i], "-isysroot") && i + 1 < argc && strcmp(argv[i + 1], "/")) {
			fprintf(stderr, "%s: a sysroot is not supported here: build with PP_CROSS=0\n", name);
			return 1;
		}
		out[n++] = argv[i];
	}
	if (headers) {
		out[n++] = "-nostdinc";
		for (size_t i = 0; cxx && i < sizeof cxx_dirs / sizeof *cxx_dirs; i++) {
			out[n++] = "-isystem";
			out[n++] = (char *)cxx_dirs[i];
		}
		for (size_t i = 0; i < sizeof c_dirs / sizeof *c_dirs; i++) {
			out[n++] = "-isystem";
			out[n++] = (char *)c_dirs[i];
		}
	}
	execv(out[0], out);
	fprintf(stderr, "%s: %s: %s\n", name, out[0], strerror(errno));
	return 1;
}
