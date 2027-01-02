/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * ppxrbt - loads the XR829's Bluetooth firmware over its UART and attaches it as
 * hci0 (H4). Run by ppbt once hci_uart is loaded; it stays until it is ended,
 * and hci0 lives as long as it does.
 *
 * From xr829_bt_up of the TrimUI Smart Pro mainline port (its protocol notes
 * come from the vendor's rtk_hciattach). PaperPlane's changes: the chip's reset
 * is a GPIO line here and not an rfkill switch; the UART is closed and opened
 * again between tries, since the first program to use it after a boot gets no
 * answer; the address comes from the device tree.
 *
 *   ppxrbt [-d /dev/ttyS1] [-f fw.bin] [-a aa:bb:cc:dd:ee:ff] [-q]
 *          [-R chiplabel:line] [-g chiplabel:line | -g none] [-F 1]
 *
 *   -R  the reset line, default 7022000.pinctrl:2 (PL2), low in reset
 *   -g  the wake line, default 7022000.pinctrl:4 (PL4), kept high
 *   -a  the address; without it, the Wi-Fi's from the device tree plus 2
 *       (plus 1 is xradio's second interface), else one from the SoC's serial
 *   -F  1 turns RTS/CTS on; the Brick's CTS floats and would stall TX
 *
 * Exit codes: 0 ended by a signal once attached, 1 failed, 2 usage.
 */
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/gpio.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

/* Exit codes, see above */
#define EXIT_FAIL		1
#define EXIT_USAGE		2

/* HCI UART line discipline */
#define N_HCI			15
#define HCIUARTSETPROTO		_IOW('U', 200, int)
#define HCIUARTGETDEVICE	_IOR('U', 202, int)
#define HCI_UART_H4		0

/* BROM packets: command IDs */
#define BROM_CMD_WRITE_CHUNK	0x09	/* write one chunk of the image to RAM */
#define BROM_CMD_SET_UART	0x10	/* switch the UART to a new baud rate */
#define BROM_CMD_SET_PC		0x13	/* jump to the uploaded image */

/* Mode bits in the SET_UART argument, as sent by the vendor tool */
#define BROM_UART_MODE		0x03000000
#define BROM_FAST_BAUD		1500000
#define BROM_CHUNK_SIZE		1024
#define BROM_MAX_IMAGE		(4 * 1024 * 1024)

/* HCI: H4 packet type, opcodes and the vendor commands of the firmware */
#define HCI_COMMAND_PKT		0x01
#define HCI_EVENT_PKT		0x04
#define HCI_EV_CMD_COMPLETE	0x0e
#define HCI_OP_RESET		0x0c03
#define HCI_OP_XR_SET_BAUD	0xfc18	/* vendor: UART baud rate */
#define HCI_OP_XR_SET_BDADDR	0xfc0a	/* vendor: Bluetooth device address */
#define HCI_CMD_MAX_PARAMS	16

#define ALARM_SECONDS		40

static int fd = -1;
static int verbose = 1;

static void msleep(int ms)
{
	usleep(ms * 1000);
}

static void hexdump(const char *tag, const uint8_t *b, int n)
{
	if (!verbose)
		return;
	fprintf(stderr, "%s [%d]:", tag, n);
	for (int i = 0; i < n && i < 32; i++)
		fprintf(stderr, " %02x", b[i]);
	fprintf(stderr, "\n");
}

/* Parse a non-negative decimal number; -1 on any error. */
static int parse_int(const char *s, int *out)
{
	char *end;
	long v;

	errno = 0;
	v = strtol(s, &end, 10);
	if (errno || end == s || *end || v < 0 || v > INT_MAX)
		return -1;
	*out = v;
	return 0;
}

/* ---- GPIO lines ---- */

/*
 * Request "label:line" as an output; returns the line fd (keep it open to keep
 * the line driven) or -1.
 */
static int line_request(const char *spec, int value, const char *consumer)
{
	char label[GPIO_MAX_NAME_SIZE];
	const char *colon = strrchr(spec, ':');
	unsigned int line;

	if (!colon || colon == spec || (size_t)(colon - spec) >= sizeof(label) ||
	    sscanf(colon + 1, "%u", &line) != 1) {
		fprintf(stderr, "bad line %s (want chiplabel:line)\n", spec);
		return -1;
	}
	memcpy(label, spec, colon - spec);
	label[colon - spec] = 0;

	for (int n = 0; n < 16; n++) {
		char path[32];
		struct gpiochip_info info;
		struct gpio_v2_line_request req;
		int c, r;

		snprintf(path, sizeof(path), "/dev/gpiochip%d", n);
		c = open(path, O_RDWR | O_CLOEXEC);
		if (c < 0)
			continue;
		if (ioctl(c, GPIO_GET_CHIPINFO_IOCTL, &info) || strcmp(info.label, label)) {
			close(c);
			continue;
		}
		memset(&req, 0, sizeof(req));
		req.offsets[0] = line;
		req.num_lines = 1;
		req.config.flags = GPIO_V2_LINE_FLAG_OUTPUT;
		req.config.num_attrs = 1;
		req.config.attrs[0].attr.id = GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES;
		req.config.attrs[0].attr.values = value;
		req.config.attrs[0].mask = 1;
		snprintf(req.consumer, sizeof(req.consumer), "%s", consumer);
		r = ioctl(c, GPIO_V2_GET_LINE_IOCTL, &req);
		close(c);
		if (r) {
			perror(spec);
			return -1;
		}
		return req.fd;
	}
	fprintf(stderr, "no gpiochip labelled %s\n", label);
	return -1;
}

static int reset_fd = -1;	/* stays -1 with -R none (tests) */

/* A reset pulse; the line's fd stays open, so the chip stays out of reset. */
static int power_cycle(int low_ms)
{
	struct gpio_v2_line_values v = { .mask = 1 };

	if (reset_fd < 0)
		return 0;
	if (ioctl(reset_fd, GPIO_V2_LINE_SET_VALUES_IOCTL, &v))
		return -1;
	msleep(low_ms);
	v.bits = 1;
	return ioctl(reset_fd, GPIO_V2_LINE_SET_VALUES_IOCTL, &v) ? -1 : 0;
}

/* ---- tty I/O ---- */

static int set_baud(speed_t sp, int crtscts)
{
	struct termios t;

	if (tcgetattr(fd, &t))
		return -1;
	cfmakeraw(&t);
	t.c_cflag |= CLOCAL | CREAD;
	t.c_cflag &= ~(CSTOPB | PARENB | CRTSCTS);
	if (crtscts)
		t.c_cflag |= CRTSCTS;
	t.c_cc[VMIN] = 0;
	t.c_cc[VTIME] = 0;
	cfsetispeed(&t, sp);
	cfsetospeed(&t, sp);
	if (tcsetattr(fd, TCSANOW, &t))
		return -1;
	tcflush(fd, TCIOFLUSH);
	return 0;
}

static long now_ms(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1000L + ts.tv_nsec / 1000000;
}

/* Read up to n bytes, waiting at most to_ms in total; returns the bytes read. */
static int rd(uint8_t *b, int n, int to_ms)
{
	long end = now_ms() + to_ms;
	int got = 0;

	while (got < n) {
		struct pollfd p = { .fd = fd, .events = POLLIN };
		long left = end - now_ms();
		int r;

		if (left < 0)
			left = 0;
		r = poll(&p, 1, left);
		if (r <= 0)
			break;
		r = read(fd, b + got, n - got);
		if (r > 0)
			got += r;
		else if (r == 0 || errno != EAGAIN)
			break;
	}
	return got;
}

static int wr(const void *b, int n)
{
	const uint8_t *p = b;
	int left = n;

	while (left > 0) {
		int r = write(fd, p, left);

		if (r < 0) {
			if (errno == EAGAIN) {
				msleep(1);
				continue;
			}
			return -1;
		}
		p += r;
		left -= r;
	}
	tcdrain(fd);
	return n;
}

/* ---- BROM packets ---- */

static uint16_t csum_native(const uint8_t *b, int n)
{
	uint32_t s = 0;

	for (int i = 0; i + 1 < n; i += 2)
		s += b[i] | (b[i + 1] << 8);
	if (n & 1)
		s += b[n - 1];
	return ~s & 0xffff;
}

/*
 * Build a BROM command packet from nargs arguments of nb[i] bytes each. The
 * payload has them big endian, the checksum is taken over a header with the
 * arguments in native (little endian) order.
 */
static int brom_mkpkt(uint8_t *out, uint8_t cmd, const uint32_t *v, const int *nb, int na)
{
	uint8_t pay[32], nat[64];
	uint8_t h[64] = "BROM";
	int len = 0;
	int nlen = 0;
	uint16_t c;

	pay[len++] = cmd;
	nat[nlen++] = cmd;
	for (int i = 0; i < na; i++) {
		for (int k = 0; k < nb[i]; k++)
			pay[len++] = v[i] >> (8 * (nb[i] - 1 - k));
		for (int k = 0; k < nb[i]; k++)
			nat[nlen++] = v[i] >> (8 * k);
	}

	h[4] = 4;
	h[5] = 0;
	h[6] = 0;
	h[7] = 0;
	h[8] = len;
	h[9] = len >> 8;
	h[10] = 0;
	h[11] = 0;
	memcpy(h + 12, nat, nlen);
	c = csum_native(h, 12 + nlen);

	memcpy(out, "BROM", 4);
	out[4] = 4;
	out[5] = 0;
	out[6] = c >> 8;
	out[7] = c;
	out[8] = 0;
	out[9] = 0;
	out[10] = len >> 8;
	out[11] = len;
	memcpy(out + 12, pay, len);
	return 12 + len;
}

/* Build and send one BROM command, dumping it if what is set. */
static int brom_send(uint8_t cmd, const uint32_t *v, const int *nb, int na, const char *what)
{
	uint8_t p[64];
	int n = brom_mkpkt(p, cmd, v, nb, na);

	if (what)
		hexdump(what, p, n);
	return wr(p, n);
}

static int brom_ack(const char *what)
{
	uint8_t r[16];
	int n = rd(r, 12, 1000);

	hexdump(what, r, n);
	if (n != 12 || memcmp(r, "BROM", 4))
		return -1;
	if (r[4] & 1) {
		uint8_t e;

		rd(&e, 1, 200);
		fprintf(stderr, "%s: error byte %02x\n", what, e);
		return -1;
	}
	if (!(r[4] & 2))
		return -1;
	return 0;
}

/* tries > 0: give up after that many 0x55 bytes (each ~20 ms, plus power cycles) */
static int brom_sync(int tries, int cycle_after)
{
	uint8_t b[2];

	for (int i = 0; i < tries; i++) {
		uint8_t c = 0x55;
		int n;

		wr(&c, 1);
		msleep(20);
		n = rd(b, 2, 0);
		if (n > 0) {
			if (verbose)
				fprintf(stderr, "sync rx %d byte(s): %02x %02x (try %d)\n",
					n, b[0], n > 1 ? b[1] : 0, i);
			if (n == 1)
				n += rd(b + 1, 1, 50);
			if (n == 2 && ((b[0] == 'O' && b[1] == 'K') ||
				       (b[0] == 'K' && b[1] == 'O')))
				return 0;
		}
		if (cycle_after && (i + 1) % cycle_after == 0) {
			fprintf(stderr, "sync: no answer after %d tries, power cycle\n", i + 1);
			if (power_cycle(500))
				return -1;
			msleep(20);
			tcflush(fd, TCIOFLUSH);
		}
	}
	return -1;
}

/* Read the firmware image into a malloc'ed buffer; the file is always closed. */
static uint8_t *load_firmware(const char *path, long *size)
{
	FILE *f = fopen(path, "rb");
	uint8_t *img;
	long sz = -1;

	if (!f) {
		perror(path);
		return NULL;
	}
	if (!fseek(f, 0, SEEK_END))
		sz = ftell(f);
	if (sz <= 0 || sz > BROM_MAX_IMAGE) {
		fprintf(stderr, "%s: bad size %ld\n", path, sz);
		fclose(f);
		return NULL;
	}
	rewind(f);
	img = malloc(sz);
	if (!img) {
		perror("malloc");
		fclose(f);
		return NULL;
	}
	if (fread(img, 1, sz, f) != (size_t)sz) {
		perror(path);
		free(img);
		fclose(f);
		return NULL;
	}
	fclose(f);
	*size = sz;
	return img;
}

/* Send the image in chunks, each with a header packet and the data, both acked. */
static int brom_upload(const char *fw)
{
	uint32_t v[3];
	int nb[3] = { 4, 4, 2 };
	uint8_t *img;
	long sz;

	img = load_firmware(fw, &sz);
	if (!img)
		return -1;

	fprintf(stderr, "== upload %s (%ld bytes)\n", fw, sz);
	for (long off = 0; off < sz; off += BROM_CHUNK_SIZE) {
		int len = sz - off > BROM_CHUNK_SIZE ? BROM_CHUNK_SIZE : sz - off;

		v[0] = off;
		v[1] = len;
		v[2] = csum_native(img + off, len);
		brom_send(BROM_CMD_WRITE_CHUNK, v, nb, 3, NULL);
		if (brom_ack(off ? "chunk hdr ack" : "chunk0 hdr ack")) {
			fprintf(stderr, "fail at %ld\n", off);
			free(img);
			return -1;
		}
		wr(img + off, len);
		if (brom_ack(off ? "chunk data ack" : "chunk0 data ack")) {
			fprintf(stderr, "fail data at %ld\n", off);
			free(img);
			return -1;
		}
		if (off > 2048)
			verbose = 0;	/* quiet after the first chunks */
	}
	verbose = 1;
	free(img);
	fprintf(stderr, "upload done\n");
	return 0;
}

/* Switch the boot ROM to the fast baud rate and sync again there. */
static int brom_set_fast_uart(void)
{
	uint32_t v[1] = { BROM_UART_MODE | BROM_FAST_BAUD };
	int nb[1] = { 4 };

	brom_send(BROM_CMD_SET_UART, v, nb, 1, "SET_UART");
	if (brom_ack("SET_UART ack"))
		return -1;
	msleep(5);
	if (set_baud(B1500000, 0)) {
		perror("termios 1.5M");
		return -1;
	}
	fprintf(stderr, "== BROM sync @1.5M\n");
	if (brom_sync(200, 0)) {
		fprintf(stderr, "sync @1.5M failed\n");
		return -1;
	}
	return 0;
}

/* Start the uploaded firmware. */
static int brom_set_pc(void)
{
	uint32_t v[1] = { 0 };
	int nb[1] = { 4 };

	brom_send(BROM_CMD_SET_PC, v, nb, 1, NULL);
	return brom_ack("SET_PC ack");
}

/* ---- HCI ---- */

/* Send an HCI command and wait for its Command Complete with status 0. */
static int hci_cmd(uint16_t opcode, const uint8_t *params, int plen, const char *what)
{
	uint8_t cmd[4 + HCI_CMD_MAX_PARAMS];
	uint8_t r[64];
	int got;

	cmd[0] = HCI_COMMAND_PKT;
	cmd[1] = opcode & 0xff;
	cmd[2] = opcode >> 8;
	cmd[3] = plen;
	if (plen)
		memcpy(cmd + 4, params, plen);
	wr(cmd, 4 + plen);

	got = rd(r, 7, 1000);
	if (got >= 7) {
		/* Command Complete: 04 0e len ncmd opcode(2) status */
		int len = r[2];

		if (len > 4)
			rd(r + 7, len - 4 > 50 ? 50 : len - 4, 200);
	}
	hexdump(what, r, got);
	return (got >= 7 && r[0] == HCI_EVENT_PKT && r[1] == HCI_EV_CMD_COMPLETE &&
		r[4] == cmd[1] && r[5] == cmd[2] && r[6] == 0) ? 0 : -1;
}

struct opts {
	const char *dev;
	const char *fw;
	const char *wake_gpio;
	const char *reset_gpio;
	uint8_t bdaddr[6];
	int have_bdaddr;
	int flow;
	int reset_low_ms;
};

static int parse_bdaddr(const char *s, uint8_t *bd)
{
	unsigned int a[6];

	if (sscanf(s, "%x:%x:%x:%x:%x:%x", a, a + 1, a + 2, a + 3, a + 4, a + 5) != 6)
		return -1;
	for (int i = 0; i < 6; i++)
		bd[5 - i] = a[i];	/* little endian on the wire */
	return 0;
}

/* Returns 0, or -1 on a usage error. */
static int parse_args(int argc, char **argv, struct opts *o)
{
	int c;

	while ((c = getopt(argc, argv, "d:f:a:qr:F:g:R:")) != -1) {
		switch (c) {
		case 'd':
			o->dev = optarg;
			break;
		case 'f':
			o->fw = optarg;
			break;
		case 'q':
			verbose = 0;
			break;
		case 'F':
			if (parse_int(optarg, &o->flow))
				goto bad_value;
			break;
		case 'r':
			if (parse_int(optarg, &o->reset_low_ms))
				goto bad_value;
			break;
		case 'g':
			o->wake_gpio = optarg;
			break;
		case 'R':
			o->reset_gpio = optarg;
			break;
		case 'a':
			if (parse_bdaddr(optarg, o->bdaddr))
				goto bad_value;
			o->have_bdaddr = 1;
			break;
		default:
			return -1;
		}
	}
	return 0;

bad_value:
	fprintf(stderr, "bad value for -%c: %s\n", c, optarg);
	return -1;
}

/* Boot ROM: sync at the ROM baud rate. */
static int brom_start(void)
{
	uint8_t u[64];
	int k;

	k = rd(u, 64, 150);
	fprintf(stderr, "unsolicited rx after reset: %d bytes\n", k);
	hexdump("unsol", u, k);

	fprintf(stderr, "== BROM sync @115200\n");
	if (brom_sync(32, 16)) {
		fprintf(stderr, "sync failed\n");
		return -1;
	}
	fprintf(stderr, "BROM answered OK\n");
	return 0;
}

/* Talk HCI to the freshly started firmware and set the baud rate and address. */
static int hci_bringup(const struct opts *o)
{
	static const uint8_t baud[] = { 0x60, 0xe3, 0x16, 0x00 };	/* 1500000, LE */
	uint8_t addr[9] = { 2, 0, 6 };
	const struct { speed_t baud; int flow; } starts[] = {
		{ B115200, o->flow }, { B1500000, o->flow }, { B115200, !o->flow },
	};
	int okr = 0, flow = o->flow;

	msleep(300);	/* firmware boot time: a reset sent after only ~15 ms is lost */

	/* It starts at the ROM's rate; the rest is for a chip that is reported not to answer */
	for (unsigned int i = 0; i < sizeof(starts) / sizeof(*starts) && !okr; i++) {
		int m = 0;

		set_baud(starts[i].baud, starts[i].flow);
		msleep(10);
		ioctl(fd, TIOCMGET, &m);
		fprintf(stderr, "== HCI, start %u: RTS %d CTS %d\n", i, !!(m & TIOCM_RTS), !!(m & TIOCM_CTS));
		for (int t = 0; t < 2 && !okr; t++)
			okr = !hci_cmd(HCI_OP_RESET, NULL, 0, "HCI reset");
		flow = starts[i].flow;
	}
	if (!okr) {
		fprintf(stderr, "HCI reset failed\n");
		return -1;
	}
	hci_cmd(HCI_OP_XR_SET_BAUD, baud, sizeof(baud), "vendor baud");
	set_baud(B1500000, flow);
	msleep(100);
	if (o->have_bdaddr) {
		memcpy(addr + 3, o->bdaddr, 6);
		hci_cmd(HCI_OP_XR_SET_BDADDR, addr, sizeof(addr), "set bdaddr");
	}
	if (hci_cmd(HCI_OP_RESET, NULL, 0, "HCI reset 2")) {
		fprintf(stderr, "HCI reset 2 failed\n");
		return -1;
	}
	return 0;
}

/* Attach the tty as an HCI H4 line discipline and get the hci number. */
static int attach_h4(int *hci)
{
	int ld = N_HCI;
	int proto = HCI_UART_H4;
	int fl = fcntl(fd, F_GETFL);

	fcntl(fd, F_SETFL, fl & ~O_NONBLOCK);
	if (ioctl(fd, TIOCSETD, &ld)) {
		perror("TIOCSETD");
		return -1;
	}
	if (ioctl(fd, HCIUARTSETPROTO, (long)proto)) {
		perror("HCIUARTSETPROTO");
		return -1;
	}
	*hci = -1;
	ioctl(fd, HCIUARTGETDEVICE, hci);
	fprintf(stderr, "attached as H4 (hci%d); staying resident\n", *hci);
	return 0;
}

/* ---- the address ---- */

static int read_node(const char *path, uint8_t *b, int n)
{
	int f = open(path, O_RDONLY | O_CLOEXEC);
	int r;

	if (f < 0)
		return -1;
	r = read(f, b, n);
	close(f);
	return r;
}

/* bd in the order HCI has it, the last byte first. */
static void default_bdaddr(uint8_t *bd)
{
	static const char wifi[] = "/proc/device-tree/soc/mmc@4021000/wifi@1/local-mac-address";
	uint8_t b[64];
	int n = read_node(wifi, b, 6);

	if (n == 6 && (b[0] | b[1] | b[2] | b[3] | b[4] | b[5])) {
		for (int i = 0; i < 6; i++)
			bd[5 - i] = b[i];
		bd[0] += 2;
		return;
	}
	/* FNV-1a of the serial number the boot loader reads from the SoC */
	uint32_t h = 2166136261u;

	n = read_node("/proc/device-tree/serial-number", b, sizeof(b));
	for (int i = 0; i < n; i++)
		h = (h ^ b[i]) * 16777619u;
	bd[5] = 0x02;
	bd[4] = 0x50;
	for (int i = 0; i < 4; i++)
		bd[i] = h >> (8 * i);
}

static volatile sig_atomic_t ended;

static void on_end(int sig)
{
	(void)sig;
	ended = 1;
}

/* Stay until a signal, or until hci0 is gone. */
static int stay_resident(int hci)
{
	struct sigaction sa = { .sa_handler = on_end };
	char p[64];

	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	snprintf(p, sizeof(p), "/sys/class/bluetooth/hci%d", hci);
	while (!ended) {
		sleep(1);
		if (!ended && hci >= 0 && access(p, F_OK)) {
			fprintf(stderr, "controller gone, exiting\n");
			return EXIT_FAIL;
		}
	}
	return 0;
}

/* The chip in reset again: off, and quiet beside Wi-Fi. */
static void chip_off(void)
{
	struct gpio_v2_line_values v = { .mask = 1 };

	if (reset_fd >= 0)
		ioctl(reset_fd, GPIO_V2_LINE_SET_VALUES_IOCTL, &v);
}

static int open_uart(const char *dev)
{
	fd = open(dev, O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
	if (fd < 0 || set_baud(B115200, 0)) {
		perror(dev);
		return -1;
	}
	int rts = TIOCM_RTS;

	ioctl(fd, TIOCMBIS, &rts);	/* the chip may send */
	return 0;
}

int main(int argc, char **argv)
{
	struct opts o = {
		.dev = "/dev/ttyS1",
		.fw = "/lib/firmware/xr829/fw_xr829_bt.bin",
		.wake_gpio = "7022000.pinctrl:4",
		.reset_gpio = "7022000.pinctrl:2",
		.reset_low_ms = 20,
	};
	int hci, rc, ok = 0;

	if (parse_args(argc, argv, &o))
		return EXIT_USAGE;
	if (!o.have_bdaddr) {
		default_bdaddr(o.bdaddr);
		o.have_bdaddr = 1;
	}

	alarm(ALARM_SECONDS);	/* SIGALRM ends a wedged bring-up */
	if (strcmp(o.wake_gpio, "none") && line_request(o.wake_gpio, 1, "ppxrbt-wake") < 0)
		fprintf(stderr, "warning: the wake line is not driven\n");
	if (strcmp(o.reset_gpio, "none")) {
		reset_fd = line_request(o.reset_gpio, 0, "ppxrbt-reset");
		if (reset_fd < 0)
			return EXIT_FAIL;
	}
	atexit(chip_off);

	for (int t = 1; t <= 4 && !ok; t++) {
		if (open_uart(o.dev))
			return EXIT_FAIL;
		if (power_cycle(o.reset_low_ms))
			return EXIT_FAIL;
		ok = !brom_start();
		fprintf(stderr, "try %d: %s\n", t, ok ? "answered" : "no answer");
		if (!ok) {
			close(fd);
			msleep(100);
		}
	}
	if (!ok || brom_set_fast_uart() || brom_upload(o.fw) || brom_set_pc() ||
	    hci_bringup(&o) || attach_h4(&hci))
		return EXIT_FAIL;
	alarm(0);
	rc = stay_resident(hci);
	close(fd);	/* hci0 goes, then the chip */
	return rc;
}
