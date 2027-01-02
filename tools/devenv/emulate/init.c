// SPDX-License-Identifier: GPL-3.0-or-later
/* The first program of an emulated start (tools/dev emulate), in the start-up archive QEMU hands the kernel. It stands
 * in for what QEMU's machine lacks, then starts the image's own /init on the image's own root, which is unchanged:
 *   - the gamepad and the power key, made with uinput under the device's names, fed by the window's keyboard
 *   - the whole kernel log on the serial port (QEMU's console log); the screen shows what a device's screen shows
 *   - the image's own SSH server, once GAMES is mounted, and QEMU's name server: a device has both with Wi-Fi, and
 *     there is none here
 * /emulate.conf (tools/devenv/emulate/emulate.py init_conf) says the names and codes, one item a line. */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#define KEYBOARD "QEMU Virtio Keyboard"
#define POWER_OFF_KEY KEY_F12 /* tools/dev emulate stop */
#define PADS 2                /* the gamepad, then the power and volume keys */

static struct uinput_setup g_setup[PADS];
static int g_fd[PADS];
static struct { int pad, to; } g_map[KEY_CNT];
static char g_ssh_key[1200], g_mesa[1200];

static void say(const char *what, const char *detail)
{
	int fd = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);
	if (fd < 0) return;
	dprintf(fd, "<4>emulate: %s%s%s\n", what, detail ? ": " : "", detail ? detail : "");
	close(fd);
}

/* PID 1 must not end: the reason stays on the screen and in the console log. */
static void stop(const char *what)
{
	say(what, strerror(errno));
	for (;;) pause();
}

/* pad N BUS VENDOR PRODUCT VERSION NAME | key N FROM TO | mesa FILE | sshkey LINE */
static void read_conf(void)
{
	char line[1200];
	FILE *f = fopen("/emulate.conf", "re");
	if (!f) stop("/emulate.conf");
	while (fgets(line, sizeof line, f)) {
		int n, from, to, at = 0;
		unsigned bus, vendor, product, version;
		line[strcspn(line, "\n")] = 0;
		if (sscanf(line, "pad %d %x %x %x %x %n", &n, &bus, &vendor, &product, &version, &at) == 5 && at &&
		    n >= 0 && n < PADS) {
			g_setup[n].id = (struct input_id){ (__u16)bus, (__u16)vendor, (__u16)product, (__u16)version };
			snprintf(g_setup[n].name, sizeof g_setup[n].name, "%s", line + at);
		} else if (sscanf(line, "key %d %d %d", &n, &from, &to) == 3 && n >= 0 && n < PADS && from > 0 &&
		           from < KEY_CNT && to > 0 && to < KEY_CNT) {
			g_map[from].pad = n;
			g_map[from].to = to;
		} else if (!strncmp(line, "mesa ", 5)) {
			snprintf(g_mesa, sizeof g_mesa, "%s", line + 5);
		} else if (!strncmp(line, "sshkey ", 7)) {
			snprintf(g_ssh_key, sizeof g_ssh_key, "%s", line + 7);
		}
	}
	fclose(f);
}

/* The image's Mesa has only the devices' GPU drivers. The same Mesa with the driver of QEMU's GPU covers that one file of
 * the root, for this start only. */
static void cover_mesa(void)
{
	static const char dir[] = "/root/usr/lib/aarch64-linux-gnu";
	DIR *d = opendir(dir);
	struct dirent *e;
	while (d && (e = readdir(d))) {
		char path[400];
		if (strncmp(e->d_name, "libgallium-", 11)) continue;
		snprintf(path, sizeof path, "%s/%s", dir, e->d_name);
		if (strcmp(e->d_name, g_mesa)) say("games do not start: the emulator has no graphics driver for", e->d_name);
		else if (mount("/gallium.so", path, NULL, MS_BIND, NULL) < 0) say(path, strerror(errno));
	}
	if (d) closedir(d);
}

static void make_pads(void)
{
	for (int n = 0; n < PADS; n++) {
		int fd = open("/dev/uinput", O_WRONLY | O_CLOEXEC);
		if (fd < 0 || ioctl(fd, UI_SET_EVBIT, EV_KEY) < 0) stop("/dev/uinput");
		for (int k = 0; k < KEY_CNT; k++)
			if (g_map[k].to && g_map[k].pad == n && ioctl(fd, UI_SET_KEYBIT, g_map[k].to) < 0) stop("a button");
		if (ioctl(fd, UI_DEV_SETUP, &g_setup[n]) < 0 || ioctl(fd, UI_DEV_CREATE) < 0) stop("a gamepad");
		g_fd[n] = fd;
	}
}

static int open_keyboard(void)
{
	DIR *d = opendir("/dev/input");
	struct dirent *e;
	int found = -1;
	while (d && found < 0 && (e = readdir(d))) {
		char path[300], name[80] = "";
		if (strncmp(e->d_name, "event", 5)) continue;
		snprintf(path, sizeof path, "/dev/input/%s", e->d_name);
		int fd = open(path, O_RDONLY | O_CLOEXEC);
		/* Grabbed, so neither the menu nor the text console sees the keyboard itself. */
		if (fd >= 0 && ioctl(fd, EVIOCGNAME(sizeof name - 1), name) >= 0 && !strcmp(name, KEYBOARD) &&
		    ioctl(fd, EVIOCGRAB, 1) == 0) found = fd;
		else if (fd >= 0) close(fd);
	}
	if (d) closedir(d);
	return found;
}

/* One line for the image's own shell. */
static void run(const char *line)
{
	pid_t pid = fork();
	if (pid == 0) {
		int fd = open("/dev/null", O_RDWR);
		setsid();
		for (int i = 0; i < 3 && fd >= 0; i++) dup2(fd, i);
		setenv("PATH", "/sbin:/bin", 1);
		execl("/bin/sh", "sh", "-c", line, NULL);
		_exit(127);
	}
	int st = 0;
	while (pid > 0 && waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
	if (pid < 0 || st) say(line, "failed");
}

static void feed_pads(int kbd)
{
	struct input_event ev;
	while (read(kbd, &ev, sizeof ev) == sizeof ev) {
		if (ev.type != EV_KEY || ev.value == 2 || ev.code >= KEY_CNT) continue; /* 2: the keyboard's repeat */
		if (ev.code == POWER_OFF_KEY && ev.value) run("/lib/paperplane/shutdown.sh poweroff");
		if (!g_map[ev.code].to) continue;
		struct input_event out[2] = { { .type = EV_KEY, .code = (__u16)g_map[ev.code].to, .value = ev.value },
		                              { .type = EV_SYN, .code = SYN_REPORT } };
		if (write(g_fd[g_map[ev.code].pad], out, sizeof out) != sizeof out) say("key", strerror(errno));
	}
	say("keyboard", strerror(errno));
}

static void copy_kernel_log(int from, int to)
{
	char rec[8192];
	for (;;) {
		ssize_t n = read(from, rec, sizeof rec - 1);
		if (n < 0 && errno == EPIPE) continue; /* records lost to the ring buffer */
		if (n <= 0) return;
		rec[n] = 0;
		/* "level,sequence,microseconds,flags;text\n key=value\n": the time and the text */
		unsigned long long us = 0;
		char *text = strchr(rec, ';');
		if (!text) continue;
		sscanf(rec, "%*u,%*u,%llu", &us);
		text[1 + strcspn(text + 1, "\n")] = 0;
		dprintf(to, "[%5llu.%06llu] %s\r\n", us / 1000000, us % 1000000, text + 1);
	}
}

static int games_mounted(void)
{
	char line[1024];
	int yes = 0;
	FILE *f = fopen("/proc/mounts", "re");
	while (f && !yes && fgets(line, sizeof line, f)) yes = strstr(line, " /mnt/games ") != NULL;
	if (f) fclose(f);
	return yes;
}

static void start_ssh(void)
{
	while (!games_mounted()) usleep(200000);
	/* /etc/resolv.conf leads there. */
	run("mkdir -p /run/ppwifi && echo nameserver 10.0.2.3 >/run/ppwifi/resolv.conf");
	/* ppssh's own start. Its commands start the server only with Wi-Fi on, and "on" saves the choice on GAMES. */
	run("PPSSH_SOURCE_ONLY=1; . /lib/paperplane/ppssh; cmd_start");
	/* The emulator's own key, in the tmpfs home ppssh has just filled: nothing is written on the card. */
	mkdir("/run/user/0/.ssh", 0700);
	int fd = open("/run/user/0/.ssh/authorized_keys", O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
	if (fd >= 0 && g_ssh_key[0]) dprintf(fd, "%s\n", g_ssh_key);
	if (fd >= 0) close(fd);
	say("SSH start done", NULL);
}

/* The value of WORD= on the kernel's command line. */
static void word_of(const char *cmdline, const char *word, char *out, size_t len)
{
	size_t n = strlen(word);
	for (const char *p = cmdline; *p; p += strcspn(p, " \n"), p += strspn(p, " \n"))
		if (!strncmp(p, word, n)) snprintf(out, len, "%.*s", (int)strcspn(p + n, " \n"), p + n);
}

int main(int argc, char **argv)
{
	char cmdline[4096] = "", root[64] = "/dev/mmcblk0p2", type[16] = "ext4";
	(void)argc;
	mount("devtmpfs", "/dev", "devtmpfs", 0, "mode=0755");
	mount("proc", "/proc", "proc", 0, NULL);
	int fd = open("/proc/cmdline", O_RDONLY | O_CLOEXEC);
	if (fd < 0 || read(fd, cmdline, sizeof cmdline - 1) < 0) stop("/proc/cmdline");
	close(fd);
	word_of(cmdline, "root=", root, sizeof root);
	word_of(cmdline, "rootfstype=", type, sizeof type);
	umount("/proc");

	int kmsg = open("/dev/kmsg", O_RDONLY | O_CLOEXEC), serial = open("/dev/ttyAMA0", O_WRONLY | O_NOCTTY | O_CLOEXEC);
	if (kmsg >= 0 && serial >= 0 && fork() == 0) { copy_kernel_log(kmsg, serial); _exit(0); }
	read_conf();
	make_pads();
	int kbd = -1;
	for (int i = 0; i < 100 && (kbd = open_keyboard()) < 0; i++) usleep(50000);
	if (kbd < 0) say("no keyboard", NULL);
	for (int i = 0; i < 600 && access(root, F_OK); i++) usleep(50000);
	if (mount(root, "/root", type, MS_RDONLY, NULL) < 0) stop(root);
	cover_mesa();
	if (mount("/dev", "/root/dev", NULL, MS_MOVE, NULL) < 0 || chdir("/root") < 0 ||
	    mount(".", "/", NULL, MS_MOVE, NULL) < 0 || chroot(".") < 0 || chdir("/") < 0) stop("the image's root");
	if (kbd >= 0 && fork() == 0) { feed_pads(kbd); _exit(0); }
	if (fork() == 0) { start_ssh(); _exit(0); }
	/* PID 1's standard streams, as the kernel gives them to /init. */
	fd = open("/dev/console", O_RDWR);
	for (int i = 0; i < 3 && fd >= 0; i++) dup2(fd, i);
	if (fd > 2) close(fd);
	argv[0] = "/init";
	execv("/init", argv);
	stop("/init");
}
