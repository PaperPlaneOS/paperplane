/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ppsntp: one SNTP query (RFC 4330 client rules), and optionally a step of the system clock.
 * Written here; no code taken from elsewhere.
 *
 *   ppsntp [-s] [-t TOTAL_MS] [-w TRY_MS] [-p PORT] [-x FILE] SERVER...
 *
 * Tries each SERVER in order (a name, or an IPv4 address), at most two addresses each, until
 * one gives a valid reply. Prints one line of key=value words on stdout and exits 0 on a valid
 * reply, 1 otherwise:
 *
 *   result=ok server=NAME addr=IP stratum=N offset_ms=+N delay_ms=N step=1|0|skipped ms=N
 *   result=REASON server=NAME tried=NAME:REASON,... ms=N
 *
 * REASON: dns_failed, no_reply, bad_reply, kod (the server said no: kiss code in code=),
 * send_failed, bad_time (the server's time is before this program was built), set_failed,
 * timeout (TOTAL_MS ran out). ms is the whole run, on the monotonic clock.
 *
 * -s steps CLOCK_REALTIME by the offset; nothing else (no adjtimex, so the kernel's own
 * 11-minute RTC update stays off). -x FILE: no step if FILE exists then (step=skipped).
 * -t bounds the whole run, name lookups included: an alarm prints result=timeout and exits.
 * Only IPv4: PaperPlane's DHCP gives only IPv4. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define NTP_PORT 123
#define NTP_LEN 48
/* 1900-01-01 to 1970-01-01. */
#define NTP_UNIX_DELTA 2208988800u
/* No server's time before this is believed: 2026-11-07T00:00:00Z, the image builder's FIXED_EPOCH. */
#define MIN_UNIX_TIME 1794009600LL
#define MAX_ADDRS 2
#ifndef SOCK_CLOEXEC /* macOS, for the host tests */
#define SOCK_CLOEXEC 0
#endif
#ifndef O_CLOEXEC
#define O_CLOEXEC 0
#endif

static char g_line[512];        /* the alarm's line up to "ms=", kept current */
static size_t g_line_len;
static int64_t g_t0_ms;

static int64_t mono_ms(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* SIGALRM: the whole run is over its time. The line's ms is the run's own, as every other line's; clock_gettime, the
 * digits by hand and write() only: async-signal-safe. */
static void on_alarm(int sig)
{
	(void)sig;
	char buf[sizeof g_line + 24], d[24];
	size_t n = g_line_len;
	int k = 0;
	memcpy(buf, g_line, n);
	int64_t ms = mono_ms() - g_t0_ms;
	if (ms < 0) ms = 0;
	do {
		d[k++] = (char)('0' + ms % 10);
		ms /= 10;
	} while (ms && k < 20);
	while (k) buf[n++] = d[--k];
	buf[n++] = '\n';
	ssize_t w = write(1, buf, n);
	(void)w;
	_exit(1);
}

/* The line and its length change together: SIGALRM is held while they are written, so the handler never copies a
 * new line with an old length. An alarm that comes meanwhile is handled when it is let go. */
static void set_alarm_line(const char *server, const char *tried)
{
	sigset_t hold, old;
	sigemptyset(&hold);
	sigaddset(&hold, SIGALRM);
	sigprocmask(SIG_BLOCK, &hold, &old);
	int r = snprintf(g_line, sizeof g_line, "result=timeout server=%s tried=%s ms=", server, tried[0] ? tried : "none");
	g_line_len = r < 0 ? 0 : (size_t)r < sizeof g_line ? (size_t)r : sizeof g_line - 1;
	sigprocmask(SIG_SETMASK, &old, NULL);
}

static uint32_t rd32(const unsigned char *p)
{
	return (uint32_t)p[0] << 24 | (uint32_t)p[1] << 16 | (uint32_t)p[2] << 8 | p[3];
}

static uint64_t rd64(const unsigned char *p)
{
	return (uint64_t)rd32(p) << 32 | rd32(p + 4);
}

/* A Unix time as an NTP timestamp, 32.32 fixed point, era taken modulo 2^32 seconds. */
static uint64_t to_ntp(const struct timespec *ts)
{
	uint64_t sec = (uint64_t)(uint32_t)((uint64_t)ts->tv_sec + NTP_UNIX_DELTA);
	uint64_t frac = ((uint64_t)ts->tv_nsec << 32) / 1000000000u;
	return sec << 32 | frac;
}

/* A signed 32.32 difference as nanoseconds. Differences are taken modulo 2^64, which is right
 * for any true difference under 68 years, across the 2036 era change too. */
static int64_t fixed_to_ns(int64_t v)
{
	int64_t sec = v >> 32; /* arithmetic: floor */
	int64_t frac = (int64_t)((uint64_t)v & 0xffffffffu);
	return sec * 1000000000LL + (frac * 1000000000LL >> 32);
}

static void random_bytes(unsigned char *b, size_t n)
{
	int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
	size_t got = 0;
	if (fd >= 0) {
		while (got < n) {
			ssize_t r = read(fd, b + got, n - got);
			if (r <= 0) break;
			got += (size_t)r;
		}
		close(fd);
	}
	if (got < n) { /* no urandom: still unpredictable enough to match this client's own reply */
		struct timespec ts;
		clock_gettime(CLOCK_MONOTONIC, &ts);
		uint64_t x = (uint64_t)ts.tv_nsec ^ (uint64_t)ts.tv_sec << 32 ^ (uint64_t)getpid() << 16;
		for (size_t i = got; i < n; i++) { x = x * 6364136223846793005ULL + 1442695040888963407ULL; b[i] = (unsigned char)(x >> 56); }
	}
}

struct result {
	const char *why;  /* NULL: ok */
	char code[8];     /* kiss code */
	int stratum;
	int64_t offset_ns, delay_ns;
};

/* Checks a reply against RFC 4330's client rules and works out offset and delay. t1 is the local
 * clock at send, t4 = t1 + the monotonic time in between, so a step of the system clock during the
 * wait cannot skew the result. */
static void check_reply(const unsigned char *p, ssize_t n, const unsigned char *nonce, uint64_t t1, uint64_t t4,
                        struct result *r)
{
	memset(r, 0, sizeof *r);
	r->why = "bad_reply";
	if (n < NTP_LEN) return;
	int li = p[0] >> 6, vn = p[0] >> 3 & 7, mode = p[0] & 7;
	if (mode != 4 || vn < 3 || vn > 4) return;
	if (memcmp(p + 24, nonce, 8) != 0) return; /* not an answer to this request */
	r->stratum = p[1];
	if (p[1] == 0) { /* kiss-o'-death: refid is four ASCII letters */
		for (int i = 0; i < 4; i++) r->code[i] = p[12 + i] >= 'A' && p[12 + i] <= 'Z' ? (char)p[12 + i] : '?';
		r->why = "kod";
		return;
	}
	if (li == 3 || p[1] > 15) return; /* not synchronised */
	uint64_t t2 = rd64(p + 32), t3 = rd64(p + 40);
	if (t2 == 0 || t3 == 0) return;
	/* Root delay and dispersion, 16.16 seconds: half the delay plus the dispersion over 16 s
	 * means the server does not know its own time (RFC 5905 MAXDISP). */
	uint64_t root = rd32(p + 4) / 2 + rd32(p + 8);
	if (root >= (uint64_t)16 << 16) return;
	int64_t a = (int64_t)(t2 - t1), b = (int64_t)(t3 - t4);
	int64_t offset = (a >> 1) + (b >> 1); /* halves first: no overflow for any offset */
	int64_t delay = (int64_t)(t4 - t1) - (int64_t)(t3 - t2);
	if (delay < 0) delay = 0;
	r->offset_ns = fixed_to_ns(offset);
	r->delay_ns = fixed_to_ns(delay);
	r->why = NULL;
}

/* One request to one address. */
static void query(const struct sockaddr_in *sa, int try_ms, struct result *r)
{
	unsigned char req[NTP_LEN], rep[NTP_LEN + 64], nonce[8];
	memset(r, 0, sizeof *r);
	int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
	if (fd < 0 || connect(fd, (const struct sockaddr *)sa, sizeof *sa) < 0) {
		if (fd >= 0) close(fd);
		r->why = "send_failed";
		return;
	}
	memset(req, 0, sizeof req);
	req[0] = 0 << 6 | 4 << 3 | 3; /* LI 0, version 4, client */
	/* The transmit timestamp is a nonce: the server copies it into the reply's originate field,
	 * which is how a reply is matched to this request. The client's own send time stays here. */
	random_bytes(nonce, sizeof nonce);
	memcpy(req + 40, nonce, 8);
	struct timespec rt1;
	clock_gettime(CLOCK_REALTIME, &rt1);
	int64_t m1 = mono_ms();
	struct timespec mt1;
	clock_gettime(CLOCK_MONOTONIC, &mt1);
	if (send(fd, req, sizeof req, 0) != (ssize_t)sizeof req) {
		close(fd);
		r->why = "send_failed";
		return;
	}
	r->why = "no_reply";
	for (;;) {
		int left = try_ms - (int)(mono_ms() - m1);
		if (left <= 0) break;
		struct pollfd pf = { .fd = fd, .events = POLLIN };
		int pr = poll(&pf, 1, left);
		if (pr < 0 && errno == EINTR) continue;
		if (pr <= 0) break;
		ssize_t n = recv(fd, rep, sizeof rep, 0);
		struct timespec mt4;
		clock_gettime(CLOCK_MONOTONIC, &mt4);
		if (n < 0) {
			/* ICMP port unreachable and the like, reported on a connected socket. */
			if (errno == EINTR || errno == EAGAIN) continue;
			break;
		}
		int64_t mono_ns = (int64_t)(mt4.tv_sec - mt1.tv_sec) * 1000000000LL + (mt4.tv_nsec - mt1.tv_nsec);
		struct timespec rt4 = rt1;
		rt4.tv_sec += mono_ns / 1000000000LL;
		rt4.tv_nsec += mono_ns % 1000000000LL;
		if (rt4.tv_nsec >= 1000000000L) { rt4.tv_sec++; rt4.tv_nsec -= 1000000000L; }
		check_reply(rep, n, nonce, to_ntp(&rt1), to_ntp(&rt4), r);
		if (!r->why || !strcmp(r->why, "kod")) break;
		/* Not an answer to this request, or not valid: keep listening until the time is up. */
	}
	close(fd);
}

static int step_clock(int64_t offset_ns)
{
	struct timespec now;
	if (clock_gettime(CLOCK_REALTIME, &now) < 0) return -1;
	int64_t ns = (int64_t)now.tv_nsec + offset_ns % 1000000000LL;
	int64_t sec = (int64_t)now.tv_sec + offset_ns / 1000000000LL;
	while (ns < 0) { ns += 1000000000LL; sec--; }
	while (ns >= 1000000000LL) { ns -= 1000000000LL; sec++; }
	if (sec < MIN_UNIX_TIME) { errno = ERANGE; return -2; }
	struct timespec to = { .tv_sec = (time_t)sec, .tv_nsec = (long)ns };
#ifdef PPSNTP_TEST
	/* Host tests: where the clock would go, instead of going there. */
	const char *f = getenv("PPSNTP_TEST_STEP_FILE");
	FILE *fh = f ? fopen(f, "w") : NULL;
	if (!fh) return -1;
	fprintf(fh, "%lld.%09ld\n", (long long)to.tv_sec, to.tv_nsec);
	fclose(fh);
	return 0;
#else
	return clock_settime(CLOCK_REALTIME, &to);
#endif
}

/* Milliseconds, rounded half away from zero. */
static long long ns_to_ms(int64_t ns)
{
	return ns >= 0 ? (ns + 500000) / 1000000 : -((-ns + 500000) / 1000000);
}

static void usage(void)
{
	fprintf(stderr, "usage: ppsntp [-s] [-t TOTAL_MS] [-w TRY_MS] [-p PORT] [-x FILE] SERVER...\n");
	exit(2);
}

static int number(const char *s, int lo, int hi)
{
	char *end;
	long v = strtol(s, &end, 10);
	if (!*s || *end || v < lo || v > hi) usage();
	return (int)v;
}

int main(int argc, char **argv)
{
	int set = 0, total_ms = 6000, try_ms = 2000, port = NTP_PORT, opt;
	const char *skip_file = NULL;
	while ((opt = getopt(argc, argv, "st:w:p:x:")) != -1) {
		switch (opt) {
		case 's': set = 1; break;
		case 't': total_ms = number(optarg, 100, 600000); break;
		case 'w': try_ms = number(optarg, 50, 600000); break;
		case 'p': port = number(optarg, 1, 65535); break;
		case 'x': skip_file = optarg; break;
		default: usage();
		}
	}
	if (optind >= argc) usage();
	g_t0_ms = mono_ms();
	signal(SIGPIPE, SIG_IGN);

	char tried[256] = "";
	const char *last_server = argv[optind];
	const char *last_why = "no_reply";
	set_alarm_line(last_server, tried);
	struct sigaction sa;
	memset(&sa, 0, sizeof sa);
	sa.sa_handler = on_alarm;
	sigaction(SIGALRM, &sa, NULL);
	/* setitimer would give ms; whole seconds rounded up are enough for a bound. */
	alarm((unsigned)((total_ms + 999) / 1000));

	for (int i = optind; i < argc; i++) {
		const char *server = argv[i];
		last_server = server;
		struct addrinfo hints, *res = NULL;
		memset(&hints, 0, sizeof hints);
		hints.ai_family = AF_INET;
		hints.ai_socktype = SOCK_DGRAM;
		struct result r = { .why = "dns_failed" };
		char addr[INET_ADDRSTRLEN] = "";
		set_alarm_line(server, tried);
		if (getaddrinfo(server, NULL, &hints, &res) == 0) {
			int n = 0;
			for (struct addrinfo *ai = res; ai && n < MAX_ADDRS; ai = ai->ai_next) {
				if (ai->ai_family != AF_INET) continue;
				struct sockaddr_in sin;
				memcpy(&sin, ai->ai_addr, sizeof sin);
				sin.sin_port = htons((uint16_t)port);
				inet_ntop(AF_INET, &sin.sin_addr, addr, sizeof addr);
				int left = total_ms - (int)(mono_ms() - g_t0_ms);
				if (left <= 0) break;
				query(&sin, left < try_ms ? left : try_ms, &r);
				n++;
				if (!r.why || !strcmp(r.why, "kod")) break;
			}
			freeaddrinfo(res);
		}
		if (!r.why) {
			const char *step = "0";
			if (set) {
				if (skip_file && access(skip_file, F_OK) == 0) {
					step = "skipped";
				} else {
					int rc = step_clock(r.offset_ns);
					if (rc == -2) r.why = "bad_time";
					else if (rc < 0) r.why = "set_failed";
					else step = "1";
				}
			} else {
				struct timespec now;
				clock_gettime(CLOCK_REALTIME, &now);
				if ((int64_t)now.tv_sec + r.offset_ns / 1000000000LL < MIN_UNIX_TIME) r.why = "bad_time";
			}
			if (!r.why) {
				alarm(0);
				long long off = ns_to_ms(r.offset_ns);
				printf("result=ok server=%s addr=%s stratum=%d offset_ms=%s%lld delay_ms=%lld step=%s ms=%lld\n", server,
				       addr, r.stratum, off >= 0 ? "+" : "", off, ns_to_ms(r.delay_ns), step,
				       (long long)(mono_ms() - g_t0_ms));
				return 0;
			}
		}
		last_why = r.why;
		size_t used = strlen(tried);
		snprintf(tried + used, sizeof tried - used, "%s%s:%s%s%s", used ? "," : "", server, r.why,
		         !strcmp(r.why, "kod") ? "/" : "", !strcmp(r.why, "kod") ? r.code : "");
		if (!strcmp(r.why, "bad_time") || !strcmp(r.why, "set_failed")) break; /* no point in another server */
		if ((int)(mono_ms() - g_t0_ms) >= total_ms) { last_why = "timeout"; break; }
	}
	alarm(0);
	printf("result=%s server=%s tried=%s ms=%lld\n", last_why, last_server, tried[0] ? tried : "none",
	       (long long)(mono_ms() - g_t0_ms));
	return 1;
}
