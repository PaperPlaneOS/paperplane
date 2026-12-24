/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ppxferd: the Wi-Fi file transfer server. Written here; no code taken
 * from elsewhere.
 *
 *   ppxferd --root DIR --bind IPV4 [--port N] --user NAME --pass-file FILE --status FILE
 *           [--token-file FILE] [--log FILE] [--systems DIR]
 *
 * Serves DIR (GAMES) over HTTP/1.1 on IPV4:N only (port 80 by default): a browser page and WebDAV class 2 for Finder
 * and Windows. All file work goes through fileops.c and its rules; PaperPlane/wifi, PaperPlane/wifi-test* and
 * PaperPlane/accounts are never served or listed (pp_fo_private).
 *
 * One process, one thread, poll(); at most MAX_CONN connections. Every request needs the user and password (Digest or
 * Basic), the session cookie a login got back (bound to the client's address, valid while this process runs) or, with
 * --token-file, ?k=TOKEN from the screen's QR code, answered with the cookie and a 303 that drops the token. The Host
 * header must be the bound address; a writing request with an Origin header must come from it.
 *
 * The status file (key=value lines, replaced whole) is the menu's view. The log has a line per request and, during an
 * upload, speed lines; never the password, the token, the Authorization header or the cookie.
 *
 * SIGTERM or SIGINT: uploads under way are aborted, the status says state=off, exit 0. Exit 2: bad arguments; 3: could
 * not bind; 4: no pass file. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/sendfile.h>
#endif

#include "fileops.h"
#include "page_files.h" /* made by embed.sh: page_html, page_css, page_js and their _len */

#define MAX_CONN 8
#define HEAD_MAX 16384          /* a request's line and headers */
#define MAX_HEADERS 64
#define TARGET_MAX 8192
#define BODY_MEM_MAX 65536      /* an XML body (PROPFIND, PROPPATCH, LOCK) is read whole */
#define PUT_BUF (256u << 10)    /* an upload is written in pieces of this */
#define READ_MAX (1u << 20)     /* read per connection per turn of the loop, for fairness */
#define T_HEAD_MS 30000         /* a request's head must arrive in this */
#define T_IDLE_MS 60000         /* a kept-alive connection with nothing to do */
#define T_IO_MS 60000           /* a body or a response that makes no progress */
#define T_DRAIN_MS 2000         /* reading what a refused request still sends, before closing */
#define CLIENT_MS 60000         /* an address counts as a client this long after its last request */
#define NONCE_TTL_S 600         /* a Digest nonce is good for this long, then stale */
#define NONCES 64               /* nonces remembered, for nc */
#define PEERS 32                /* addresses remembered, for failed logins and clients */
#define FAILS_MAX 10            /* failed logins in a row before an address waits */
#define BLOCK_MS 30000
#define STATUS_EVERY_MS 500     /* the status file while an upload runs */
#define LOG_MAX (256u << 10)    /* the log is moved to .old past this */
#define REALM "PaperPlane"
#define COOKIE "pps"            /* the session cookie's name */
#define TOKEN_MIN 16            /* the QR code's login token: at least this many symbols */
#define TOKEN_MAX 64
#define TICK_MS 1000            /* an upload's speed and the Wi-Fi are sampled this often */
#define SAMPLES_LINE 10         /* samples per log line */
#define RATES_MAX 7200          /* per-second speeds kept per upload (2 hours) */
#define STALL_BYTES 16384       /* a second with less than this received is a stall */

/* ------------------------------------------------------------------ small things */

static uint64_t mono_ms(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000 + (uint64_t)ts.tv_nsec / 1000000;
}

static uint64_t boot_ms(void)
{
	struct timespec ts;
#ifdef CLOCK_BOOTTIME
	if (clock_gettime(CLOCK_BOOTTIME, &ts) == 0) return (uint64_t)ts.tv_sec * 1000 + (uint64_t)ts.tv_nsec / 1000000;
#endif
	return mono_ms();
}

uint64_t pp_now_ms(void) { return mono_ms(); }

static int g_log_fd = -1;
static const char *g_log_path;

static void log_rotate(void)
{
	struct stat st;
	if (g_log_fd < 0 || !g_log_path || fstat(g_log_fd, &st) < 0 || (uint64_t)st.st_size < LOG_MAX) return;
	char old[PATH_MAX];
	snprintf(old, sizeof old, "%s.old", g_log_path);
	rename(g_log_path, old);
	int fd = open(g_log_path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
	if (fd >= 0) {
		close(g_log_fd);
		g_log_fd = fd;
	}
}

/* One line: uptime in ms, then the text. Control characters become '?'. */
static void logv(const char *fmt, va_list ap)
{
	char line[1200];
	int n = snprintf(line, sizeof line, "%llu ", (unsigned long long)boot_ms());
	int m = vsnprintf(line + n, sizeof line - (size_t)n - 1, fmt, ap);
	if (m < 0) return;
	size_t len = (size_t)n + ((size_t)m < sizeof line - (size_t)n - 1 ? (size_t)m : sizeof line - (size_t)n - 2);
	for (size_t i = 0; i < len; i++) {
		if ((unsigned char)line[i] < 0x20) line[i] = '?';
	}
	line[len++] = '\n';
	if (g_log_fd >= 0) {
		ssize_t w = write(g_log_fd, line, len);
		(void)w;
		log_rotate();
	}
}

static void logf_(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void logf_(const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	logv(fmt, ap);
	va_end(ap);
}

void pp_log(const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	logv(fmt, ap);
	va_end(ap);
}

void pp_log_event(const char *event, const char *fmt, ...)
{
	char rest[1000];
	va_list ap;
	va_start(ap, fmt);
	vsnprintf(rest, sizeof rest, fmt, ap);
	va_end(ap);
	logf_("%s %s", event, rest);
}

static int ci_eqn(const char *a, const char *b, size_t n)
{
	for (size_t i = 0; i < n; i++) {
		if (tolower((unsigned char)a[i]) != tolower((unsigned char)b[i])) return 0;
		if (!a[i]) return 1;
	}
	return 1;
}

static int ci_eq(const char *a, const char *b)
{
	size_t n = strlen(b);
	return strlen(a) == n && ci_eqn(a, b, n);
}

/* Equal in constant time for the length. */
static int ct_eq(const char *a, const char *b)
{
	size_t la = strlen(a), lb = strlen(b);
	unsigned d = (unsigned)(la ^ lb);
	for (size_t i = 0; i < la && i < lb; i++) d |= (unsigned char)(a[i] ^ b[i]);
	return d == 0;
}

static void fill_random(void *buf, size_t n)
{
	int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
	size_t got = 0;
	if (fd >= 0) {
		while (got < n) {
			ssize_t r = read(fd, (char *)buf + got, n - got);
			if (r <= 0) break;
			got += (size_t)r;
		}
		close(fd);
	}
	if (got < n) { /* never expected: then at least not constant */
		uint64_t x = mono_ms() ^ ((uint64_t)getpid() << 32);
		for (size_t i = got; i < n; i++) {
			x ^= x << 13; x ^= x >> 7; x ^= x << 17;
			((unsigned char *)buf)[i] = (unsigned char)x;
		}
	}
}

static void hex(const unsigned char *in, size_t n, char *out)
{
	static const char h[] = "0123456789abcdef";
	for (size_t i = 0; i < n; i++) {
		out[2 * i] = h[in[i] >> 4];
		out[2 * i + 1] = h[in[i] & 15];
	}
	out[2 * n] = 0;
}

static int hexval(int c)
{
	if (c >= '0' && c <= '9') return c - '0';
	if (c >= 'a' && c <= 'f') return c - 'a' + 10;
	if (c >= 'A' && c <= 'F') return c - 'A' + 10;
	return -1;
}

/* ------------------------------------------------------------------ MD5 (RFC 1321) */

struct md5 {
	uint32_t h[4];
	uint64_t len;
	unsigned char buf[64];
};

static const uint32_t md5_k[64] = {
	0xd76aa478, 0xe8c7b756, 0x242070db, 0xc1bdceee, 0xf57c0faf, 0x4787c62a, 0xa8304613, 0xfd469501,
	0x698098d8, 0x8b44f7af, 0xffff5bb1, 0x895cd7be, 0x6b901122, 0xfd987193, 0xa679438e, 0x49b40821,
	0xf61e2562, 0xc040b340, 0x265e5a51, 0xe9b6c7aa, 0xd62f105d, 0x02441453, 0xd8a1e681, 0xe7d3fbc8,
	0x21e1cde6, 0xc33707d6, 0xf4d50d87, 0x455a14ed, 0xa9e3e905, 0xfcefa3f8, 0x676f02d9, 0x8d2a4c8a,
	0xfffa3942, 0x8771f681, 0x6d9d6122, 0xfde5380c, 0xa4beea44, 0x4bdecfa9, 0xf6bb4b60, 0xbebfbc70,
	0x289b7ec6, 0xeaa127fa, 0xd4ef3085, 0x04881d05, 0xd9d4d039, 0xe6db99e5, 0x1fa27cf8, 0xc4ac5665,
	0xf4292244, 0x432aff97, 0xab9423a7, 0xfc93a039, 0x655b59c3, 0x8f0ccc92, 0xffeff47d, 0x85845dd1,
	0x6fa87e4f, 0xfe2ce6e0, 0xa3014314, 0x4e0811a1, 0xf7537e82, 0xbd3af235, 0x2ad7d2bb, 0xeb86d391,
};
static const unsigned char md5_r[64] = {
	7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
	4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
};

static void md5_block(struct md5 *m, const unsigned char *p)
{
	uint32_t w[16], a = m->h[0], b = m->h[1], c = m->h[2], d = m->h[3];
	for (int i = 0; i < 16; i++)
		w[i] = (uint32_t)p[4 * i] | (uint32_t)p[4 * i + 1] << 8 | (uint32_t)p[4 * i + 2] << 16 | (uint32_t)p[4 * i + 3] << 24;
	for (int i = 0; i < 64; i++) {
		uint32_t f;
		int g;
		if (i < 16) { f = (b & c) | (~b & d); g = i; }
		else if (i < 32) { f = (d & b) | (~d & c); g = (5 * i + 1) & 15; }
		else if (i < 48) { f = b ^ c ^ d; g = (3 * i + 5) & 15; }
		else { f = c ^ (b | ~d); g = (7 * i) & 15; }
		uint32_t t = d;
		d = c;
		c = b;
		uint32_t x = a + f + md5_k[i] + w[g];
		b = b + (x << md5_r[i] | x >> (32 - md5_r[i]));
		a = t;
	}
	m->h[0] += a; m->h[1] += b; m->h[2] += c; m->h[3] += d;
}

static void md5_init(struct md5 *m)
{
	m->h[0] = 0x67452301; m->h[1] = 0xefcdab89; m->h[2] = 0x98badcfe; m->h[3] = 0x10325476;
	m->len = 0;
}

static void md5_add(struct md5 *m, const void *data, size_t n)
{
	const unsigned char *p = data;
	size_t have = (size_t)(m->len & 63);
	m->len += n;
	while (n) {
		size_t k = 64 - have < n ? 64 - have : n;
		memcpy(m->buf + have, p, k);
		have += k; p += k; n -= k;
		if (have == 64) { md5_block(m, m->buf); have = 0; }
	}
}

static void md5_hex(struct md5 *m, char out[33])
{
	unsigned char pad[72], d[16];
	uint64_t bits = m->len * 8;
	size_t have = (size_t)(m->len & 63), n = (have < 56 ? 56 : 120) - have;
	memset(pad, 0, sizeof pad);
	pad[0] = 0x80;
	for (int i = 0; i < 8; i++) pad[n + (size_t)i] = (unsigned char)(bits >> (8 * i));
	md5_add(m, pad, n + 8);
	for (int i = 0; i < 4; i++)
		for (int j = 0; j < 4; j++) d[4 * i + j] = (unsigned char)(m->h[i] >> (8 * j));
	hex(d, 16, out);
}

/* MD5 of the parts joined with ':', in hex. */
static void md5_join(char out[33], int n, ...)
{
	struct md5 m;
	va_list ap;
	md5_init(&m);
	va_start(ap, n);
	for (int i = 0; i < n; i++) {
		const char *s = va_arg(ap, const char *);
		if (i) md5_add(&m, ":", 1);
		md5_add(&m, s, strlen(s));
	}
	va_end(ap);
	md5_hex(&m, out);
}

/* ------------------------------------------------------------------ a growing buffer */

struct sb {
	char *p;
	size_t n, cap;
	int oom;
};

static void sb_need(struct sb *b, size_t more)
{
	if (b->oom) return;
	if (b->n + more + 1 <= b->cap) return;
	size_t cap = b->cap ? b->cap : 1024;
	while (cap < b->n + more + 1) cap *= 2;
	char *q = realloc(b->p, cap);
	if (!q) { b->oom = 1; return; }
	b->p = q;
	b->cap = cap;
}

static void sb_put(struct sb *b, const char *s, size_t n)
{
	sb_need(b, n);
	if (b->oom) return;
	memcpy(b->p + b->n, s, n);
	b->n += n;
	b->p[b->n] = 0;
}

static void sb_str(struct sb *b, const char *s) { sb_put(b, s, strlen(s)); }

static void sb_printf(struct sb *b, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
static void sb_printf(struct sb *b, const char *fmt, ...)
{
	va_list ap;
	char tmp[512];
	va_start(ap, fmt);
	int n = vsnprintf(tmp, sizeof tmp, fmt, ap);
	va_end(ap);
	if (n < 0) return;
	if ((size_t)n < sizeof tmp) { sb_put(b, tmp, (size_t)n); return; }
	sb_need(b, (size_t)n);
	if (b->oom) return;
	va_start(ap, fmt);
	vsnprintf(b->p + b->n, (size_t)n + 1, fmt, ap);
	va_end(ap);
	b->n += (size_t)n;
}

static void sb_free(struct sb *b)
{
	free(b->p);
	memset(b, 0, sizeof *b);
}

/* Text for XML: & < > " escaped. */
static void sb_xml(struct sb *b, const char *s)
{
	for (; *s; s++) {
		switch (*s) {
		case '&': sb_str(b, "&amp;"); break;
		case '<': sb_str(b, "&lt;"); break;
		case '>': sb_str(b, "&gt;"); break;
		case '"': sb_str(b, "&quot;"); break;
		default: sb_put(b, s, 1);
		}
	}
}

/* Text for a JSON string, without the quotes. */
static void sb_json(struct sb *b, const char *s)
{
	for (; *s; s++) {
		unsigned char ch = (unsigned char)*s;
		if (ch == '"' || ch == '\\') { sb_put(b, "\\", 1); sb_put(b, s, 1); }
		else if (ch < 0x20) sb_printf(b, "\\u%04x", ch);
		else sb_put(b, s, 1);
	}
}

/* A path for a URL: each byte but unreserved ones and '/' as %XX. */
static void sb_url(struct sb *b, const char *s)
{
	static const char h[] = "0123456789ABCDEF";
	for (; *s; s++) {
		unsigned char ch = (unsigned char)*s;
		if (isalnum(ch) || strchr("-._~/", ch)) {
			sb_put(b, s, 1);
		} else {
			char e[3] = { '%', h[ch >> 4], h[ch & 15] };
			sb_put(b, e, 3);
		}
	}
}

/* ------------------------------------------------------------------ settings and peers */

static struct {
	const char *root, *status_path, *user;
	char pass[64], ha1[33];
	char token[TOKEN_MAX + 1];       /* the QR code's login token (--token-file), or empty: none */
	char ip[INET_ADDRSTRLEN];
	int port;
	char host_a[64], host_b[64];     /* the Host values the server answers: "IP" and "IP:PORT" */
	unsigned char key[16];           /* this run's key for nonces, lock tokens and session cookies */
	uint32_t nonce_next;
	uint64_t tick_at;                /* the next sample, while an upload runs; 0 otherwise */
	unsigned challenges;             /* 401s this run */
	uint64_t t_start;
	unsigned uploads_done;
	unsigned long long upload_bytes;
	unsigned downloads_done;
	int status_dirty;
	uint64_t status_at;
	struct pp_fo_ctx fo;
} g;

struct peer {
	uint32_t ip;
	unsigned fails;
	uint64_t blocked_until, last_ok, last_seen;
};
static struct peer g_peers[PEERS];

static struct peer *peer_get(uint32_t ip)
{
	struct peer *old = &g_peers[0];
	for (int i = 0; i < PEERS; i++) {
		if (g_peers[i].ip == ip && g_peers[i].last_seen) return &g_peers[i];
		if (g_peers[i].last_seen < old->last_seen) old = &g_peers[i];
	}
	memset(old, 0, sizeof *old);
	old->ip = ip;
	return old;
}

static unsigned clients_now(uint64_t now)
{
	unsigned n = 0;
	for (int i = 0; i < PEERS; i++)
		if (g_peers[i].last_ok && now - g_peers[i].last_ok < CLIENT_MS) n++;
	return n;
}

/* ------------------------------------------------------------------ Digest nonces */

struct nonce_slot {
	uint32_t id;
	int used;
	uint32_t max_nc;
	uint64_t seen;   /* bit i: nc max_nc - i was used */
};
static struct nonce_slot g_nonces[NONCES];

/* "<seconds hex8><id hex8><mac hex16>": seconds of CLOCK_MONOTONIC, a counter, and the first 8
 * bytes of MD5(key, seconds, id). */
static void nonce_make(char out[33])
{
	char head[17], key[33], mac[33];
	uint32_t t = (uint32_t)(mono_ms() / 1000), id = g.nonce_next++;
	snprintf(head, sizeof head, "%08x%08x", t, id);
	hex(g.key, sizeof g.key, key);
	md5_join(mac, 2, key, head);
	snprintf(out, 33, "%s%.16s", head, mac);
	struct nonce_slot *s = &g_nonces[id % NONCES];
	s->id = id; s->used = 1; s->max_nc = 0; s->seen = 0;
}

static uint32_t hex32(const char *p)
{
	uint32_t v = 0;
	for (int i = 0; i < 8; i++) v = v << 4 | (uint32_t)hexval(p[i]);
	return v;
}

/* 0 good, 1 stale (expired, forgotten or an nc seen before: ask again with stale=true), -1 bad. */
static int nonce_check(const char *n, unsigned long nc)
{
	char head[17], key[33], mac[33];
	if (strlen(n) != 32) return -1;
	for (int i = 0; i < 32; i++) if (hexval(n[i]) < 0) return -1;
	memcpy(head, n, 16);
	head[16] = 0;
	hex(g.key, sizeof g.key, key);
	md5_join(mac, 2, key, head);
	mac[16] = 0;
	if (!ct_eq(n + 16, mac)) return -1;
	uint32_t t = hex32(n), id = hex32(n + 8);
	uint32_t now = (uint32_t)(mono_ms() / 1000);
	if (now - t > NONCE_TTL_S) return 1;
	struct nonce_slot *s = &g_nonces[id % NONCES];
	if (!s->used || s->id != id) return 1;
	if (nc == 0 || nc > 0xffffffffUL) return -1;
	if (nc > s->max_nc) {
		uint32_t shift = (uint32_t)nc - s->max_nc;
		s->seen = shift >= 64 ? 0 : s->seen << shift;
		s->seen |= 1;
		s->max_nc = (uint32_t)nc;
		return 0;
	}
	uint32_t back = s->max_nc - (uint32_t)nc;
	if (back >= 64 || (s->seen >> back & 1)) return 1;
	s->seen |= 1ull << back;
	return 0;
}

/* ------------------------------------------------------------------ a request's head */

enum {
	M_NONE = 0, M_OPTIONS, M_GET, M_HEAD, M_PUT, M_DELETE, M_MKCOL, M_MOVE, M_COPY, M_PROPFIND, M_PROPPATCH,
	M_LOCK, M_UNLOCK, M_COUNT
};
static const char *const g_methods[M_COUNT] = {
	"", "OPTIONS", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPFIND", "PROPPATCH", "LOCK", "UNLOCK",
};
#define ALLOW "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, COPY, MOVE, PROPFIND, PROPPATCH, LOCK, UNLOCK"

/* Methods that change something: an Origin header must be this server's. */
static int writes(int m)
{
	return m == M_PUT || m == M_DELETE || m == M_MKCOL || m == M_MOVE || m == M_COPY || m == M_PROPPATCH ||
	       m == M_LOCK || m == M_UNLOCK;
}

struct req {
	int method;
	char mname[16];
	char target[TARGET_MAX];
	int http11;
	char host[128], origin[256], depth[16], overwrite[8], range[128], inm[64], timeout[64], ifh[512];
	char auth[4096];
	char cookie[1024];
	const char *ua;                  /* the client's kind, for the log: see ua_kind */
	char dest[TARGET_MAX];
	int has_host, has_origin, has_dest, has_auth, has_range, has_cl, has_inm, has_cookie;
	int expect_continue, conn_close, conn_keep, chunked;
	uint64_t cl;
};

static int tchar(int c)
{
	return isalnum(c) || (c && strchr("!#$%&'*+-.^_`|~", c));
}

/* value into dst, or -1 if it does not fit. */
static int put_val(char *dst, size_t cap, const char *v)
{
	size_t n = strlen(v);
	if (n >= cap) return -1;
	memcpy(dst, v, n + 1);
	return 0;
}

static int has_token(const char *list, const char *tok)
{
	size_t n = strlen(tok);
	for (const char *p = list; *p;) {
		while (*p == ' ' || *p == '\t' || *p == ',') p++;
		const char *e = p;
		while (*e && *e != ',') e++;
		const char *t = e;
		while (t > p && (t[-1] == ' ' || t[-1] == '\t')) t--;
		if ((size_t)(t - p) == n && ci_eqn(p, tok, n)) return 1;
		p = e;
	}
	return 0;
}

/* A User-Agent as a word for the log: the client's family only (a browser's, or any system's WebDAV client), never
 * the whole string, the operating system or the device model. */
static const char *ua_kind(const char *v)
{
	if (strstr(v, "WebDAVFS") || strstr(v, "WebDAVLib") || strstr(v, "Microsoft-WebDAV")) return "webdav";
	if (strstr(v, "Edg/") || strstr(v, "EdgiOS")) return "edge";
	if (strstr(v, "Firefox/") || strstr(v, "FxiOS")) return "firefox";
	if (strstr(v, "Chrome/") || strstr(v, "CriOS")) return "chrome";
	if (strstr(v, "Safari/")) return "safari";
	if (strstr(v, "litmus")) return "litmus";
	if (!strncmp(v, "curl/", 5)) return "curl";
	return "other";
}

/* The head (request line and headers, the blank line included, len bytes, NUL after) into r.
 * The text is changed in place. 0, or the status to refuse it with. */
static int parse_head(char *head, size_t len, struct req *r)
{
	memset(r, 0, sizeof *r);
	if (memchr(head, 0, len)) return 400;
	char *line = head, *end = strstr(head, "\r\n");
	if (!end) return 400;
	*end = 0;
	/* Request line: METHOD SP TARGET SP HTTP/1.x */
	char *sp1 = strchr(line, ' ');
	if (!sp1 || sp1 == line || sp1 - line >= (long)sizeof r->mname) return 400;
	char *tg = sp1 + 1, *sp2 = strchr(tg, ' ');
	if (!sp2 || sp2 == tg || strchr(sp2 + 1, ' ')) return 400;
	*sp1 = 0;
	*sp2 = 0;
	for (char *p = line; *p; p++) if (!tchar((unsigned char)*p)) return 400;
	memcpy(r->mname, line, (size_t)(sp1 - line) + 1);
	for (int m = 1; m < M_COUNT; m++) if (!strcmp(line, g_methods[m])) r->method = m;
	for (char *p = tg; *p; p++) if ((unsigned char)*p <= 0x20 || (unsigned char)*p >= 0x7f) return 400;
	if (put_val(r->target, sizeof r->target, tg) < 0) return 414;
	if (!strcmp(sp2 + 1, "HTTP/1.1")) r->http11 = 1;
	else if (strcmp(sp2 + 1, "HTTP/1.0")) return strncmp(sp2 + 1, "HTTP/", 5) ? 400 : 505;
	int count = 0, cl_seen = 0;
	uint64_t cl_val = 0;
	for (line = end + 2; (end = strstr(line, "\r\n")) && end != line; line = end + 2) {
		*end = 0;
		if (++count > MAX_HEADERS) return 431;
		if (strchr(line, '\r') || strchr(line, '\n')) return 400;
		char *colon = strchr(line, ':');
		if (!colon || colon == line) return 400;
		for (char *p = line; p < colon; p++) if (!tchar((unsigned char)*p)) return 400;
		*colon = 0;
		char *v = colon + 1;
		while (*v == ' ' || *v == '\t') v++;
		char *ve = v + strlen(v);
		while (ve > v && (ve[-1] == ' ' || ve[-1] == '\t')) *--ve = 0;
		for (char *p = v; *p; p++) if ((unsigned char)*p < 0x20 && *p != '\t') return 400;
		const char *n = line;
		if (ci_eq(n, "Host")) {
			if (r->has_host++ || put_val(r->host, sizeof r->host, v) < 0) return 400;
		} else if (ci_eq(n, "Authorization")) {
			if (r->has_auth++ || put_val(r->auth, sizeof r->auth, v) < 0) return 431;
		} else if (ci_eq(n, "Cookie")) {
			/* Several Cookie lines are one list; one too long for the buffer is left out, never cut. */
			size_t have = strlen(r->cookie), vl = strlen(v);
			if (have + 2 + vl < sizeof r->cookie) {
				if (have) memcpy(r->cookie + have, "; ", 2), have += 2;
				memcpy(r->cookie + have, v, vl + 1);
				r->has_cookie = 1;
			}
		} else if (ci_eq(n, "User-Agent")) {
			r->ua = ua_kind(v);
		} else if (ci_eq(n, "Origin")) {
			if (put_val(r->origin, sizeof r->origin, v) < 0) return 400;
			r->has_origin = 1;
		} else if (ci_eq(n, "Destination")) {
			if (put_val(r->dest, sizeof r->dest, v) < 0) return 414;
			r->has_dest = 1;
		} else if (ci_eq(n, "Content-Length")) {
			uint64_t x = 0;
			if (!*v || strlen(v) > 19) return 400;
			for (char *p = v; *p; p++) {
				if (!isdigit((unsigned char)*p)) return 400;
				x = x * 10 + (uint64_t)(*p - '0');
			}
			if (cl_seen && x != cl_val) return 400;
			cl_seen = 1;
			cl_val = x;
		} else if (ci_eq(n, "Transfer-Encoding")) {
			if (!ci_eq(v, "chunked") || r->chunked) return 501;
			r->chunked = 1;
		} else if (ci_eq(n, "Expect")) {
			if (!ci_eq(v, "100-continue")) return 417;
			r->expect_continue = 1;
		} else if (ci_eq(n, "Connection")) {
			if (has_token(v, "close")) r->conn_close = 1;
			if (has_token(v, "keep-alive")) r->conn_keep = 1;
		} else if (ci_eq(n, "Depth")) {
			put_val(r->depth, sizeof r->depth, v);
		} else if (ci_eq(n, "Overwrite")) {
			put_val(r->overwrite, sizeof r->overwrite, v);
		} else if (ci_eq(n, "Range")) {
			r->has_range = put_val(r->range, sizeof r->range, v) == 0;
		} else if (ci_eq(n, "If-None-Match")) {
			r->has_inm = put_val(r->inm, sizeof r->inm, v) == 0;
		} else if (ci_eq(n, "Timeout")) {
			put_val(r->timeout, sizeof r->timeout, v);
		} else if (ci_eq(n, "If")) {
			put_val(r->ifh, sizeof r->ifh, v);
		}
	}
	if (!end) return 400;
	if (cl_seen && r->chunked) return 400; /* both: refused, never guessed */
	r->has_cl = cl_seen;
	r->cl = cl_val;
	if (!r->ua) r->ua = "-";
	if (r->http11 && !r->has_host) return 400;
	if (!r->method) return 501;
	return 0;
}

/* ------------------------------------------------------------------ paths in URLs */

/* A URL's path (up to '?' or '#') %-decoded and made a path inside GAMES (pp_fo_clean). *slash: it
 * ended in '/'. 0, or a status: 400 for anything that is not a plain path. */
struct conn;
static void reply_why(struct conn *c, int status, const char *text, int err);
static char g_bad_name[1100]; /* the last name of a path url_to_rel refused, for the reason */

static int url_to_rel(const char *url, char *rel, size_t cap, int *slash, char *query, size_t qcap)
{
	char tmp[TARGET_MAX];
	size_t o = 0;
	const char *p = url;
	g_bad_name[0] = 0;
	if (query && qcap) query[0] = 0;
	if (*p != '/') return 400;
	for (; *p && *p != '?' && *p != '#'; p++) {
		int ch = (unsigned char)*p;
		if (ch == '%') {
			int h1 = hexval((unsigned char)p[1]), h2 = h1 < 0 ? -1 : hexval((unsigned char)p[2]);
			if (h1 < 0 || h2 < 0) return 400;
			ch = h1 * 16 + h2;
			p += 2;
			if (ch == 0 || ch == '/' || ch == '\\') return 400;
		}
		if (o + 1 >= sizeof tmp) return 414;
		tmp[o++] = (char)ch;
	}
	tmp[o] = 0;
	if (slash) *slash = o > 0 && tmp[o - 1] == '/';
	if (query && *p == '?') {
		const char *q = p + 1;
		size_t n = strcspn(q, "#");
		if (n >= qcap) n = qcap - 1;
		memcpy(query, q, n);
		query[n] = 0;
	}
	if (pp_fo_clean(tmp, rel, cap) == FO_OK) return 0;
	while (o > 1 && tmp[o - 1] == '/') tmp[--o] = 0;
	const char *last = strrchr(tmp, '/');
	const char *nm = last ? last + 1 : tmp;
	size_t nl = strlen(nm) < sizeof g_bad_name - 1 ? strlen(nm) : sizeof g_bad_name - 1;
	memcpy(g_bad_name, nm, nl);
	g_bad_name[nl] = 0;
	return 400;
}

/* A refused path: why, in the UI's words, when only its last name is wrong. */
static void reply_bad_path(struct conn *c, int status)
{
	enum pp_fo_name why = status == 400 && g_bad_name[0] ? pp_fo_name_check_long(g_bad_name) : NAME_OK;
	if (why != NAME_OK && strcmp(g_bad_name, ".") && strcmp(g_bad_name, "..")) {
		reply_why(c, 400, pp_fo_name_problem(why), FO_BAD_NAME);
		return;
	}
	reply_why(c, status, "Invalid location", FO_BAD_PATH);
}

/* A Destination header: "http://HOST/path" with this server's own HOST, or "/path". 0, 400, or 502 (another
 * server). */
static int dest_to_rel(const char *d, char *rel, size_t cap, int *slash)
{
	if (!strncasecmp(d, "http://", 7)) {
		const char *h = d + 7, *e = strchr(h, '/');
		size_t n = e ? (size_t)(e - h) : strlen(h);
		if (!((n == strlen(g.host_a) && !strncmp(h, g.host_a, n)) || (n == strlen(g.host_b) && !strncmp(h, g.host_b, n))))
			return 502;
		d = e ? e : "/";
	} else if (*d != '/') {
		return strstr(d, "://") ? 502 : 400;
	}
	return url_to_rel(d, rel, cap, slash, NULL, 0);
}

/* ------------------------------------------------------------------ logins */

static int b64val(int c)
{
	if (c >= 'A' && c <= 'Z') return c - 'A';
	if (c >= 'a' && c <= 'z') return c - 'a' + 26;
	if (c >= '0' && c <= '9') return c - '0' + 52;
	if (c == '+') return 62;
	if (c == '/') return 63;
	return -1;
}

/* Base64 into out (NUL-ended), or -1. */
static int b64_decode(const char *in, char *out, size_t cap)
{
	size_t o = 0;
	unsigned acc = 0;
	int bits = 0;
	for (; *in && *in != '='; in++) {
		int v = b64val((unsigned char)*in);
		if (v < 0) return -1;
		acc = acc << 6 | (unsigned)v;
		bits += 6;
		if (bits >= 8) {
			bits -= 8;
			if (o + 1 >= cap) return -1;
			out[o++] = (char)(acc >> bits & 0xff);
		}
	}
	out[o] = 0;
	return memchr(out, 0, o) ? -1 : 0;
}

struct digest {
	char username[128], realm[64], nonce[64], uri[TARGET_MAX], response[64], qop[16], nc[16], cnonce[128],
	    algorithm[16];
};

/* The name="value" pairs after "Digest ". -1 if malformed or a value does not fit. */
static int parse_digest(const char *p, struct digest *d)
{
	memset(d, 0, sizeof *d);
	for (;;) {
		while (*p == ' ' || *p == '\t' || *p == ',') p++;
		if (!*p) return 0;
		const char *ne = p;
		while (tchar((unsigned char)*ne)) ne++;
		size_t nl = (size_t)(ne - p);
		if (!nl) return -1;
		const char *v = ne;
		while (*v == ' ') v++;
		if (*v++ != '=') return -1;
		while (*v == ' ') v++;
		char val[TARGET_MAX];
		size_t o = 0;
		if (*v == '"') {
			for (v++; *v && *v != '"'; v++) {
				if (*v == '\\' && v[1]) v++;
				if (o + 1 >= sizeof val) return -1;
				val[o++] = *v;
			}
			if (*v != '"') return -1;
			v++;
		} else {
			for (; *v && *v != ',' && *v != ' '; v++) {
				if (o + 1 >= sizeof val) return -1;
				val[o++] = *v;
			}
		}
		val[o] = 0;
		struct { const char *k; char *dst; size_t cap; } f[] = {
			{ "username", d->username, sizeof d->username }, { "realm", d->realm, sizeof d->realm },
			{ "nonce", d->nonce, sizeof d->nonce }, { "uri", d->uri, sizeof d->uri },
			{ "response", d->response, sizeof d->response }, { "qop", d->qop, sizeof d->qop },
			{ "nc", d->nc, sizeof d->nc }, { "cnonce", d->cnonce, sizeof d->cnonce },
			{ "algorithm", d->algorithm, sizeof d->algorithm },
		};
		for (size_t i = 0; i < sizeof f / sizeof f[0]; i++) {
			if (strlen(f[i].k) == nl && ci_eqn(p, f[i].k, nl) && put_val(f[i].dst, f[i].cap, val) < 0) return -1;
		}
		p = v;
	}
}

enum { AUTH_OK = 0, AUTH_NONE, AUTH_BAD, AUTH_STALE };

static int check_auth(const struct req *r)
{
	const char *a = r->auth;
	if (!r->has_auth) return AUTH_NONE;
	if (!strncasecmp(a, "Basic ", 6)) {
		char up[512], want[512];
		if (b64_decode(a + 6, up, sizeof up) < 0) return AUTH_BAD;
		snprintf(want, sizeof want, "%s:%s", g.user, g.pass);
		return ct_eq(up, want) ? AUTH_OK : AUTH_BAD;
	}
	if (strncasecmp(a, "Digest ", 7)) return AUTH_BAD;
	struct digest *d = malloc(sizeof *d);
	if (!d) return AUTH_BAD;
	int rc = AUTH_BAD;
	if (parse_digest(a + 7, d) < 0) goto out;
	if (strcmp(d->username, g.user) || strcmp(d->realm, REALM) || strcmp(d->qop, "auth")) goto out;
	if (d->algorithm[0] && !ci_eq(d->algorithm, "MD5")) goto out;
	if (strlen(d->nc) != 8 || !d->cnonce[0]) goto out;
	for (int i = 0; i < 8; i++) if (hexval((unsigned char)d->nc[i]) < 0) goto out;
	/* The uri must be this request's: the whole target, or its path when a client leaves out the
	 * query. */
	size_t pl = strcspn(r->target, "?");
	if (strcmp(d->uri, r->target) && !(strlen(d->uri) == pl && !strncmp(d->uri, r->target, pl))) goto out;
	char ha2[33], want[33];
	md5_join(ha2, 2, r->mname, d->uri);
	md5_join(want, 6, g.ha1, d->nonce, d->nc, d->cnonce, d->qop, ha2);
	if (!ct_eq(want, d->response)) goto out;
	int nk = nonce_check(d->nonce, strtoul(d->nc, NULL, 16));
	rc = nk == 0 ? AUTH_OK : nk == 1 ? AUTH_STALE : AUTH_BAD;
out:
	free(d);
	return rc;
}

/* ------------------------------------------------------------------ the session cookie */

/* The cookie for a client address: MD5 of this run's key and the address. Nothing is stored: a
 * new run (a new key) makes every old cookie worthless, and it is no use from another address. */
static void session_token(const char *ipstr, char out[33])
{
	char key[33];
	hex(g.key, sizeof g.key, key);
	md5_join(out, 3, key, "session", ipstr);
}

/* 1: the request has this run's cookie for its address; 0: none; -1: a pps cookie that is not this run's (an
 * older run's, or another address's). */
static int session_check(const struct req *r, const char *ipstr)
{
	if (!r->has_cookie) return 0;
	char want[33];
	int seen = 0;
	session_token(ipstr, want);
	for (const char *p = r->cookie; *p;) {
		while (*p == ' ' || *p == ';') p++;
		const char *e = strchr(p, ';');
		size_t n = e ? (size_t)(e - p) : strlen(p);
		if (n > sizeof COOKIE && !strncmp(p, COOKIE "=", sizeof COOKIE)) {
			char v[64];
			size_t vl = n - sizeof COOKIE;
			while (vl && p[sizeof COOKIE + vl - 1] == ' ') vl--;
			seen = 1;
			if (vl == 32) {
				memcpy(v, p + sizeof COOKIE, vl);
				v[vl] = 0;
				if (ct_eq(v, want)) return 1;
			}
		}
		p += n;
	}
	return seen ? -1 : 0;
}

/* ------------------------------------------------------------------ the QR code's token */

/* The value of the first k= in a request target's query, into out (cut at cap - 1: then never a
 * match). 1 if there is one, else 0. */
static int target_k(const char *target, char *out, size_t cap)
{
	const char *q = strchr(target, '?');
	out[0] = 0;
	if (!q) return 0;
	size_t qn = strcspn(++q, "#");
	for (const char *p = q, *end = q + qn; p < end;) {
		const char *e = memchr(p, '&', (size_t)(end - p));
		if (!e) e = end;
		if (e - p >= 2 && p[0] == 'k' && p[1] == '=') {
			size_t n = (size_t)(e - p - 2);
			if (n >= cap) n = cap - 1;
			memcpy(out, p + 2, n);
			out[n] = 0;
			return 1;
		}
		p = e + 1;
	}
	return 0;
}

/* 1: the request is a GET or HEAD with this run's token in k=; 0: no k= (or no token, or another
 * method: then k= is nothing); -1: a k= that is not the token. Constant time for the length. */
static int token_check(const struct req *r, const char *target)
{
	char v[TOKEN_MAX + 2];
	if (!g.token[0] || (r->method != M_GET && r->method != M_HEAD) || !target_k(target, v, sizeof v)) return 0;
	return ct_eq(v, g.token) ? 1 : -1;
}

/* ------------------------------------------------------------------ XML bodies, just enough */

#define XPROPS 64
struct xname {
	char ns[256];
	char local[160];
};
struct xmlq {
	int kind;                 /* PROPFIND: 0 all (or no body), 1 the props named, 2 names only */
	int n;
	struct xname props[XPROPS];
	int shared;               /* LOCK: a shared lock asked for */
};

struct xns {
	int depth;
	char prefix[32];
	char uri[256];
};

static const char *ns_lookup(struct xns *st, int n, const char *prefix)
{
	for (int i = n - 1; i >= 0; i--)
		if (!strcmp(st[i].prefix, prefix)) return st[i].uri;
	return "";
}

/* Reads body (n bytes) as XML and fills q: the elements directly inside each DAV:prop, whether
 * DAV:propname, DAV:allprop or DAV:shared appear. Only what PROPFIND, PROPPATCH and LOCK need:
 * no DTD, entities left as they are. -1 if it is not well formed enough to read. */
static int xml_read(const char *body, size_t n, struct xmlq *q)
{
	struct xns st[64];
	int nst = 0, depth = 0, prop_depth = 0;
	memset(q, 0, sizeof *q);
	const char *p = body, *end = body + n;
	while (p < end) {
		if (*p != '<') { p++; continue; }
		if (end - p >= 2 && (p[1] == '?' || p[1] == '!')) {
			const char *close = NULL;
			if (end - p >= 4 && !memcmp(p, "<!--", 4)) close = memmem(p + 4, (size_t)(end - p - 4), "-->", 3);
			else if (end - p >= 9 && !memcmp(p, "<![CDATA[", 9)) close = memmem(p + 9, (size_t)(end - p - 9), "]]>", 3);
			else close = memchr(p, '>', (size_t)(end - p));
			if (!close) return -1;
			p = close + 1;
			continue;
		}
		const char *gt = memchr(p, '>', (size_t)(end - p));
		if (!gt) return -1;
		if (p[1] == '/') {
			if (depth <= 0) return -1;
			if (depth == prop_depth) prop_depth = 0;
			while (nst > 0 && st[nst - 1].depth >= depth) nst--;
			depth--;
			p = gt + 1;
			continue;
		}
		/* A start tag: <name attr="v" ...> or <.../> */
		int self = gt[-1] == '/';
		const char *s = p + 1, *te = self ? gt - 1 : gt;
		const char *ne = s;
		while (ne < te && !isspace((unsigned char)*ne)) ne++;
		char qname[160];
		if (ne == s || (size_t)(ne - s) >= sizeof qname) return -1;
		memcpy(qname, s, (size_t)(ne - s));
		qname[ne - s] = 0;
		if (++depth > 60) return -1;
		/* attributes: only xmlns ones matter */
		for (const char *a = ne; a < te;) {
			while (a < te && isspace((unsigned char)*a)) a++;
			if (a >= te) break;
			const char *an = a;
			while (a < te && *a != '=' && !isspace((unsigned char)*a)) a++;
			size_t anl = (size_t)(a - an);
			while (a < te && isspace((unsigned char)*a)) a++;
			if (a >= te || *a != '=') return -1;
			a++;
			while (a < te && isspace((unsigned char)*a)) a++;
			if (a >= te || (*a != '"' && *a != '\'')) return -1;
			char quote = *a++;
			const char *vs = a;
			while (a < te && *a != quote) a++;
			if (a >= te) return -1;
			size_t vl = (size_t)(a - vs);
			a++;
			if (anl >= 5 && !memcmp(an, "xmlns", 5) && (anl == 5 || an[5] == ':')) {
				if (nst >= 64 || vl >= sizeof st[0].uri || anl - (anl > 5 ? 6 : 5) >= sizeof st[0].prefix) return -1;
				if (anl > 5 && !vl) return -1; /* xmlns:p="" is not allowed (Namespaces in XML 1.0) */
				st[nst].depth = depth;
				memcpy(st[nst].prefix, an + (anl > 5 ? 6 : 5), anl - (anl > 5 ? 6 : 5));
				st[nst].prefix[anl - (anl > 5 ? 6 : 5)] = 0;
				memcpy(st[nst].uri, vs, vl);
				st[nst].uri[vl] = 0;
				nst++;
			}
		}
		char *colon = strchr(qname, ':');
		const char *local = colon ? colon + 1 : qname;
		if (colon) *colon = 0;
		const char *ns = ns_lookup(st, nst, colon ? qname : "");
		int dav = !strcmp(ns, "DAV:");
		if (prop_depth && depth == prop_depth + 1 && q->n < XPROPS) {
			snprintf(q->props[q->n].ns, sizeof q->props[0].ns, "%s", ns);
			snprintf(q->props[q->n].local, sizeof q->props[0].local, "%s", local);
			q->n++;
		}
		if (dav && !strcmp(local, "prop")) { q->kind = 1; if (!self) prop_depth = depth; }
		else if (dav && !strcmp(local, "propname")) q->kind = 2;
		else if (dav && !strcmp(local, "shared")) q->shared = 1;
		if (self) {
			while (nst > 0 && st[nst - 1].depth >= depth) nst--;
			depth--;
		}
		p = gt + 1;
	}
	return depth == 0 ? 0 : -1;
}

/* ------------------------------------------------------------------ connections */

enum { ST_FREE = 0, ST_HEAD, ST_BODY, ST_SEND, ST_DRAIN };
enum { B_NONE = 0, B_PUT, B_MEM };
enum { CH_SIZE = 0, CH_DATA, CH_DATA_END, CH_TRAILER, CH_DONE };

struct conn {
	int fd, st;
	uint32_t ip;
	char ipstr[INET_ADDRSTRLEN];
	char in[HEAD_MAX + 1];       /* bytes read and not yet used */
	size_t in_len;
	struct req r;
	char rel[PP_FO_REL_MAX], query[64];
	int slash;
	/* the body */
	int body, chunked, ch;
	uint64_t left, got;          /* known length: bytes still to come; chunked: in this chunk */
	char chline[96];
	size_t chlen;
	struct sb mem;
	struct pp_fo_put put;
	int put_open;
	char *pbuf;
	size_t plen;
	/* the response */
	struct sb out;
	size_t out_off;
	int ffd;
	uint64_t foff, fleft;
	int close_after, status;
	uint64_t sent, t0, deadline;
	int set_cookie;              /* this answer gives the client its session cookie */
	char note[200];              /* more for this request's log line */
	/* an upload's speed: bytes received in the second under way, and each second's */
	uint64_t sec_bytes;
	uint32_t *rates;
	size_t nrates, caprates;
	uint64_t wr_ms_max, wr_ms_total;
	long ofo0, dup0;             /* the kernel's TCP counters at the upload's start */
};

static struct conn g_conns[MAX_CONN];
static int g_listen = -1;
static volatile sig_atomic_t g_stop;
static char *g_rbuf;           /* one read buffer for every connection: there is one thread */

static void status_write(const char *state);

static const char *reason(int s)
{
	switch (s) {
	case 100: return "Continue";
	case 200: return "OK";
	case 201: return "Created";
	case 204: return "No Content";
	case 206: return "Partial Content";
	case 207: return "Multi-Status";
	case 301: return "Moved Permanently";
	case 303: return "See Other";
	case 400: return "Bad Request";
	case 401: return "Unauthorized";
	case 403: return "Forbidden";
	case 404: return "Not Found";
	case 405: return "Method Not Allowed";
	case 408: return "Request Timeout";
	case 409: return "Conflict";
	case 411: return "Length Required";
	case 412: return "Precondition Failed";
	case 413: return "Content Too Large";
	case 414: return "URI Too Long";
	case 415: return "Unsupported Media Type";
	case 416: return "Range Not Satisfiable";
	case 417: return "Expectation Failed";
	case 423: return "Locked";
	case 429: return "Too Many Requests";
	case 431: return "Request Header Fields Too Large";
	case 500: return "Internal Server Error";
	case 501: return "Not Implemented";
	case 502: return "Bad Gateway";
	case 505: return "HTTP Version Not Supported";
	case 507: return "Insufficient Storage";
	}
	return "Error";
}

static void http_date(char *out, size_t len, time_t t)
{
	static const char *const days[] = { "Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat" };
	static const char *const mons[] = { "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec" };
	struct tm tm;
	gmtime_r(&t, &tm);
	snprintf(out, len, "%s, %02d %s %04d %02d:%02d:%02d GMT", days[tm.tm_wday], tm.tm_mday, mons[tm.tm_mon],
	         tm.tm_year + 1900, tm.tm_hour, tm.tm_min, tm.tm_sec);
}

static void iso_date(char *out, size_t len, time_t t)
{
	struct tm tm;
	gmtime_r(&t, &tm);
	snprintf(out, len, "%04d-%02d-%02dT%02d:%02d:%02dZ", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour,
	         tm.tm_min, tm.tm_sec);
}

/* The status line and the headers every answer has. More headers may follow; end_head ends them. */
static void begin_head(struct conn *c, int status)
{
	c->status = status;
	sb_printf(&c->out, "HTTP/1.1 %d %s\r\n", status, reason(status));
	sb_str(&c->out, "X-Content-Type-Options: nosniff\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
	                "X-Frame-Options: DENY\r\n");
	if (c->set_cookie && status != 401) {
		char tok[33];
		session_token(c->ipstr, tok);
		sb_printf(&c->out, "Set-Cookie: " COOKIE "=%s; Path=/; HttpOnly; SameSite=Strict\r\n", tok);
	}
}

static void end_head(struct conn *c, uint64_t length)
{
	int keep = !c->close_after && !c->r.conn_close && (c->r.http11 || c->r.conn_keep) && !g_stop;
	if (!keep) c->close_after = 1;
	sb_printf(&c->out, "Content-Length: %llu\r\nConnection: %s\r\n\r\n", (unsigned long long)length,
	          keep ? "keep-alive" : "close");
}

static void start_send(struct conn *c)
{
	c->st = ST_SEND;
	c->out_off = 0;
	c->deadline = mono_ms() + T_IO_MS;
}

/* A whole answer: headers, then body (n bytes, not sent for HEAD). */
static void reply(struct conn *c, int status, const char *ctype, const char *body, size_t n, const char *extra)
{
	begin_head(c, status);
	if (ctype) sb_printf(&c->out, "Content-Type: %s\r\n", ctype);
	if (extra) sb_str(&c->out, extra);
	end_head(c, n);
	if (c->r.method != M_HEAD && n) sb_put(&c->out, body, n);
	start_send(c);
}

static void reply_text(struct conn *c, int status, const char *text)
{
	char body[300];
	int n = snprintf(body, sizeof body, "%s\n", text);
	reply(c, status, "text/plain; charset=utf-8", body, (size_t)n, NULL);
}

static void challenge(struct conn *c, int stale)
{
	char nonce[33], extra[400];
	nonce_make(nonce);
	snprintf(extra, sizeof extra,
	         "WWW-Authenticate: Digest realm=\"" REALM "\", qop=\"auth\", algorithm=MD5, nonce=\"%s\"%s\r\n"
	         "WWW-Authenticate: Basic realm=\"" REALM "\", charset=\"UTF-8\"\r\n",
	         nonce, stale ? ", stale=true" : "");
	reply(c, 401, "text/plain; charset=utf-8", "Password required\n", 18, extra);
}

/* fileops' error as an HTTP status, for one method. */
static int fo_status(int err, int method)
{
	switch (err) {
	case FO_OK: return 200;
	case FO_BAD_NAME: case FO_BAD_PATH: case FO_OTHER_CARD: return 400;
	case FO_PROTECTED: case FO_INTO_ITSELF: case FO_SAME_PLACE: case FO_NOT_SUPPORTED: return 403;
	case FO_NOT_FOUND: return method == M_PUT || method == M_MKCOL || method == M_COPY || method == M_MOVE || method == M_LOCK ? 409 : 404;
	case FO_NOT_DIR: return 409;
	case FO_EXISTS: return method == M_MKCOL || method == M_PUT ? 405 : method == M_COPY || method == M_MOVE ? 412 : 409;
	case FO_NO_SPACE: return 507;
	case FO_TOO_BIG: return 413;
	case FO_TOO_DEEP: return 414;
	}
	return 500;
}

/* The answer for a refusal: the UI's words in the body ("Name already in use"), and the short
 * reason for a count ("Skipped: 2 (Name taken)") in X-PP-Reason. */
static void reply_why(struct conn *c, int status, const char *text, int err)
{
	char body[300], extra[100];
	int n = snprintf(body, sizeof body, "%s\n", text);
	snprintf(extra, sizeof extra, "X-PP-Reason: %s\r\n", pp_fo_errshort(err));
	reply(c, status, "text/plain; charset=utf-8", body, (size_t)n, extra);
}

static void reply_fo(struct conn *c, int err)
{
	const char *text = err == FO_INTO_ITSELF && c->r.method == M_COPY ? pp_fo_strerror_copy(err) : pp_fo_strerror(err);
	reply_why(c, fo_status(err, c->r.method), text, err);
}

static void conn_close(struct conn *c)
{
	if (c->put_open) {
		pp_fo_put_abort(&c->put, &g.fo);
		c->put_open = 0;
		g.status_dirty = 2;
	}
	if (c->ffd >= 0) close(c->ffd);
	if (c->fd >= 0) close(c->fd);
	sb_free(&c->mem);
	sb_free(&c->out);
	free(c->pbuf);
	free(c->rates);
	memset(c, 0, sizeof *c);
	c->fd = -1;
	c->ffd = -1;
}

/* A target for the log: every k= value (the QR code's token, or a guess at it) as "-". */
static void log_target(const char *t, char *out, size_t cap)
{
	size_t o = 0;
	int in_query = 0;
	for (const char *p = t; *p && o + 2 < cap;) {
		if ((*p == '?' || *p == '&') && (*p == '&' ? in_query : 1)) {
			in_query = 1;
			out[o++] = *p++;
			if (p[0] == 'k' && p[1] == '=') {
				if (o + 3 >= cap) break;
				memcpy(out + o, "k=-", 3);
				o += 3;
				p += 2;
				while (*p && *p != '&' && *p != '#') p++;
			}
			continue;
		}
		out[o++] = *p++;
	}
	out[o] = 0;
}

static void log_request(struct conn *c, const char *note)
{
	char shown[320];
	log_target(c->r.target, shown, sizeof shown);
	const char *path = shown[0] ? shown : "-";
	logf_("%s %s %.300s %d bytes=%llu ms=%llu%s%s%s%s", c->ipstr, c->r.mname[0] ? c->r.mname : "-", path, c->status,
	      (unsigned long long)(c->r.method == M_PUT ? c->got : c->sent), (unsigned long long)(mono_ms() - c->t0),
	      c->note[0] ? " " : "", c->note, note ? " " : "", note ? note : "");
}

/* Ready for the next request on this connection. */
static void conn_next(struct conn *c)
{
	sb_free(&c->mem);
	sb_free(&c->out);
	free(c->pbuf);
	c->pbuf = NULL;
	c->plen = 0;
	if (c->ffd >= 0) close(c->ffd);
	c->ffd = -1;
	c->fleft = c->foff = 0;
	c->out_off = 0;
	c->body = B_NONE;
	c->chunked = 0;
	c->ch = CH_SIZE;
	c->chlen = 0;
	c->left = c->got = 0;
	c->sent = 0;
	c->status = 0;
	c->set_cookie = 0;
	c->note[0] = 0;
	free(c->rates);
	c->rates = NULL;
	c->nrates = c->caprates = 0;
	c->sec_bytes = c->wr_ms_max = c->wr_ms_total = 0;
	memset(&c->r, 0, sizeof c->r);
	c->rel[0] = c->query[0] = 0;
	c->st = ST_HEAD;
	c->deadline = mono_ms() + T_IDLE_MS;
}

/* ------------------------------------------------------------------ answers */

static void tok_uuid(char out[37])
{
	unsigned char b[16];
	char h[33];
	fill_random(b, sizeof b);
	b[6] = (b[6] & 0x0f) | 0x40;
	b[8] = (b[8] & 0x3f) | 0x80;
	hex(b, 16, h);
	snprintf(out, 37, "%.8s-%.4s-%.4s-%.4s-%.12s", h, h + 8, h + 12, h + 16, h + 20);
}

static void etag(char *out, size_t len, const struct stat *st)
{
	snprintf(out, len, "\"%llx-%llx\"", (unsigned long long)st->st_mtime, (unsigned long long)st->st_size);
}

static int is_temp_path(const char *rel)
{
	for (const char *p = rel; *p;) {
		const char *e = strchr(p, '/');
		size_t n = e ? (size_t)(e - p) : strlen(p);
		char name[32];
		if (n < sizeof name) {
			memcpy(name, p, n);
			name[n] = 0;
			if (pp_fo_is_temp_name(name)) return 1;
		}
		if (!e) break;
		p = e + 1;
	}
	return 0;
}

static void join(char *out, size_t len, const char *dir, const char *name)
{
	if (*dir) snprintf(out, len, "%s/%s", dir, name);
	else snprintf(out, len, "%s", name);
}

/* Shown and served: not private, not one of the temporary names. */
static int servable(const char *rel)
{
	return !pp_fo_private(rel) && !is_temp_path(rel);
}

/* GET of a folder with ?pp=ls: its items as JSON for the page. */
static void get_listing(struct conn *c)
{
	struct pp_fo_list l;
	int err = pp_fo_list(&g.fo, c->rel, &l);
	if (err) { reply_fo(c, err); return; }
	uint64_t avail = 0, total = 0;
	pp_fo_space(g.root, c->rel, &avail, &total);
	struct sb b = { 0 };
	sb_str(&b, "{\"path\":\"");
	sb_json(&b, c->rel);
	sb_printf(&b, "\",\"ro\":%d,\"free\":%llu,\"total\":%llu,\"items\":[", !pp_fo_can_write_in(c->rel),
	          (unsigned long long)avail, (unsigned long long)total);
	int first = 1;
	for (size_t i = 0; i < l.count; i++) {
		const char *name = l.pool + l.e[i].off;
		char rel[PP_FO_REL_MAX];
		if (l.e[i].kind == FO_KIND_OTHER) continue;
		join(rel, sizeof rel, c->rel, name);
		if (!servable(rel)) continue;
		int prot = pp_fo_protection(rel);
		sb_str(&b, first ? "[\"" : ",[\"");
		first = 0;
		sb_json(&b, name);
		sb_printf(&b, "\",%d,%llu,%lld,%d]", l.e[i].kind == FO_KIND_DIR, (unsigned long long)l.e[i].size,
		          (long long)l.e[i].mtime, prot == FO_FREE ? 0 : prot == FO_KEEP ? 1 : 2);
	}
	sb_str(&b, "]}\n");
	pp_fo_list_free(&l);
	if (b.oom) { sb_free(&b); reply_text(c, 500, "Out of memory"); return; }
	reply(c, 200, "application/json; charset=utf-8", b.p, b.n, NULL);
	sb_free(&b);
}

static const char CSP[] = "Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; "
                          "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                          "frame-ancestors 'none'\r\n";

static void get_asset(struct conn *c, const char *ctype, const unsigned char *data, unsigned len)
{
	reply(c, 200, ctype, (const char *)data, len, CSP);
}

/* bytes=A-B, A-, -N against size: 1 with *from and *len set, 0 to send it all, -1 unsatisfiable. */
static int parse_range(const char *r, uint64_t size, uint64_t *from, uint64_t *len)
{
	if (strncmp(r, "bytes=", 6) || strchr(r, ',')) return 0;
	const char *p = r + 6, *dash = strchr(p, '-');
	if (!dash) return 0;
	char *e;
	if (dash == p) {
		unsigned long long n = strtoull(dash + 1, &e, 10);
		if (*e || !dash[1] || !isdigit((unsigned char)dash[1])) return 0;
		if (!n || !size) return -1;
		if (n > size) n = size;
		*from = size - n;
		*len = n;
		return 1;
	}
	if (!isdigit((unsigned char)*p)) return 0;
	unsigned long long a = strtoull(p, &e, 10);
	if (e != dash) return 0;
	unsigned long long b = size ? size - 1 : 0;
	if (dash[1]) {
		if (!isdigit((unsigned char)dash[1])) return 0;
		b = strtoull(dash + 1, &e, 10);
		if (*e || b < a) return 0;
		if (b >= size) b = size ? size - 1 : 0;
	}
	if (a >= size) return -1;
	*from = a;
	*len = b - a + 1;
	return 1;
}

static void sb_disposition(struct sb *b, const char *name)
{
	sb_str(b, "Content-Disposition: attachment; filename=\"");
	for (const char *p = name; *p; p++) {
		unsigned char ch = (unsigned char)*p;
		sb_put(b, ch < 0x20 || ch >= 0x7f || ch == '"' || ch == '\\' || ch == '%' ? "_" : p, 1);
	}
	sb_str(b, "\"; filename*=UTF-8''");
	static const char h[] = "0123456789ABCDEF";
	for (const char *p = name; *p; p++) {
		unsigned char ch = (unsigned char)*p;
		if (isalnum(ch) || strchr("-._~", ch)) sb_put(b, p, 1);
		else { char e[3] = { '%', h[ch >> 4], h[ch & 15] }; sb_put(b, e, 3); }
	}
	sb_str(b, "\r\n");
}

static void do_get(struct conn *c)
{
	const char *q = c->query;
	if (!strcmp(q, "pp=js")) { get_asset(c, "text/javascript; charset=utf-8", page_js, page_js_len); return; }
	if (!strcmp(q, "pp=css")) { get_asset(c, "text/css; charset=utf-8", page_css, page_css_len); return; }
	int fd;
	struct stat st;
	int err = pp_fo_open(&g.fo, c->rel, &fd, &st);
	if (err) { reply_fo(c, err); return; }
	if (fd < 0) {
		if (!strcmp(q, "pp=ls")) get_listing(c);
		else get_asset(c, "text/html; charset=utf-8", page_html, page_html_len);
		return;
	}
	uint64_t size = (uint64_t)st.st_size, from = 0, len = size;
	int rr = c->r.has_range ? parse_range(c->r.range, size, &from, &len) : 0;
	char date[40], tag[64];
	http_date(date, sizeof date, st.st_mtime);
	etag(tag, sizeof tag, &st);
	if (rr < 0) {
		char extra[80];
		snprintf(extra, sizeof extra, "Content-Range: bytes */%llu\r\n", (unsigned long long)size);
		close(fd);
		reply(c, 416, "text/plain; charset=utf-8", "", 0, extra);
		return;
	}
	begin_head(c, rr ? 206 : 200);
	sb_printf(&c->out, "Content-Type: application/octet-stream\r\nAccept-Ranges: bytes\r\nLast-Modified: %s\r\nETag: %s\r\n",
	          date, tag);
	sb_disposition(&c->out, pp_fo_base(c->rel));
	if (rr)
		sb_printf(&c->out, "Content-Range: bytes %llu-%llu/%llu\r\n", (unsigned long long)from,
		          (unsigned long long)(from + len - 1), (unsigned long long)size);
	end_head(c, len);
	if (c->r.method == M_HEAD) {
		close(fd);
	} else {
		c->ffd = fd;
		c->foff = from;
		c->fleft = len;
	}
	start_send(c);
}

/* ---- PROPFIND */

static const char *const g_live[] = {
	"displayname", "getlastmodified", "creationdate", "resourcetype", "getetag", "supportedlock", "lockdiscovery",
	"getcontentlength", "getcontenttype", "quota-available-bytes", "quota-used-bytes", NULL,
};

/* One live property of the item, value only; 0 if the item has none of that name. */
static int live_prop(struct sb *b, const char *name, const char *rel, const struct stat *st, int names_only)
{
	int dir = S_ISDIR(st->st_mode);
	char t[64];
	if (!dir && (!strcmp(name, "quota-available-bytes") || !strcmp(name, "quota-used-bytes"))) return 0;
	if (dir && (!strcmp(name, "getcontentlength") || !strcmp(name, "getcontenttype"))) return 0;
	int known = 0;
	for (int i = 0; g_live[i]; i++) known |= !strcmp(g_live[i], name);
	if (!known) return 0;
	if (names_only) { sb_printf(b, "<D:%s/>", name); return 1; }
	sb_printf(b, "<D:%s>", name);
	if (!strcmp(name, "displayname")) {
		sb_xml(b, *rel ? pp_fo_base(rel) : "GAMES");
	} else if (!strcmp(name, "getlastmodified")) {
		http_date(t, sizeof t, st->st_mtime);
		sb_str(b, t);
	} else if (!strcmp(name, "creationdate")) {
		iso_date(t, sizeof t, st->st_mtime);
		sb_str(b, t);
	} else if (!strcmp(name, "resourcetype")) {
		if (dir) sb_str(b, "<D:collection/>");
	} else if (!strcmp(name, "getetag")) {
		etag(t, sizeof t, st);
		sb_xml(b, t);
	} else if (!strcmp(name, "supportedlock")) {
		sb_str(b, "<D:lockentry><D:lockscope><D:exclusive/></D:lockscope><D:locktype><D:write/></D:locktype></D:lockentry>"
		          "<D:lockentry><D:lockscope><D:shared/></D:lockscope><D:locktype><D:write/></D:locktype></D:lockentry>");
	} else if (!strcmp(name, "getcontentlength")) {
		sb_printf(b, "%llu", (unsigned long long)st->st_size);
	} else if (!strcmp(name, "getcontenttype")) {
		sb_str(b, "application/octet-stream");
	} else if (!strcmp(name, "quota-available-bytes") || !strcmp(name, "quota-used-bytes")) {
		uint64_t avail = 0, total = 0;
		pp_fo_space(g.root, rel, &avail, &total);
		sb_printf(b, "%llu", (unsigned long long)(!strcmp(name, "quota-used-bytes") ? total - avail : avail));
	}
	sb_printf(b, "</D:%s>", name);
	return 1;
}

/* An empty element for a property in its own namespace, or in none. */
static void sb_prop_name(struct sb *b, const struct xname *x)
{
	if (!x->ns[0]) {
		sb_str(b, "<");
		sb_xml(b, x->local);
		sb_str(b, " xmlns=\"\"/>");
		return;
	}
	sb_str(b, "<X:");
	sb_xml(b, x->local);
	sb_str(b, " xmlns:X=\"");
	sb_xml(b, x->ns);
	sb_str(b, "\"/>");
}

static void sb_href(struct sb *b, const char *rel, int dir)
{
	sb_str(b, "<D:href>/");
	sb_url(b, rel);
	if (dir && *rel) sb_str(b, "/");
	sb_str(b, "</D:href>");
}

static void prop_response(struct sb *b, const char *rel, const struct stat *st, const struct xmlq *q)
{
	sb_str(b, "<D:response>");
	sb_href(b, rel, S_ISDIR(st->st_mode));
	sb_str(b, "<D:propstat><D:prop>");
	if (q->kind == 1) {
		for (int i = 0; i < q->n; i++)
			if (!strcmp(q->props[i].ns, "DAV:")) live_prop(b, q->props[i].local, rel, st, 0);
	} else {
		for (int i = 0; g_live[i]; i++) live_prop(b, g_live[i], rel, st, q->kind == 2);
	}
	sb_str(b, "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>");
	if (q->kind == 1) {
		/* Those asked for that the item does not have. */
		int any = 0;
		for (int i = 0; i < q->n; i++) {
			struct sb tmp = { 0 };
			int have = !strcmp(q->props[i].ns, "DAV:") && live_prop(&tmp, q->props[i].local, rel, st, 1);
			sb_free(&tmp);
			if (have) continue;
			if (!any++) sb_str(b, "<D:propstat><D:prop>");
			if (!strcmp(q->props[i].ns, "DAV:")) sb_printf(b, "<D:%s/>", q->props[i].local);
			else sb_prop_name(b, &q->props[i]);
		}
		if (any) sb_str(b, "</D:prop><D:status>HTTP/1.1 404 Not Found</D:status></D:propstat>");
	}
	sb_str(b, "</D:response>\n");
}

static void do_propfind(struct conn *c)
{
	struct xmlq *q = calloc(1, sizeof *q);
	struct stat st;
	if (!q) { reply_text(c, 500, "Out of memory"); return; }
	int depth = 1;
	if (!strcmp(c->r.depth, "0")) depth = 0;
	else if (ci_eq(c->r.depth, "infinity")) {
		const char e[] = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:error xmlns:D=\"DAV:\"><D:propfind-finite-depth/></D:error>\n";
		reply(c, 403, "application/xml; charset=utf-8", e, sizeof e - 1, NULL);
		free(q);
		return;
	}
	if (c->mem.n && xml_read(c->mem.p, c->mem.n, q) < 0) { free(q); reply_text(c, 400, "Bad XML"); return; }
	if (q->kind == 1 && q->n == 0) q->kind = 0; /* <prop/> asked for nothing: as allprop, as many servers */
	int err = pp_fo_stat(&g.fo, c->rel, &st);
	if (err) { free(q); reply_fo(c, err); return; }
	struct sb b = { 0 };
	sb_str(&b, "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:multistatus xmlns:D=\"DAV:\">\n");
	prop_response(&b, c->rel, &st, q);
	if (depth == 1 && S_ISDIR(st.st_mode)) {
		struct pp_fo_list l;
		if (pp_fo_list(&g.fo, c->rel, &l) == FO_OK) {
			for (size_t i = 0; i < l.count && !b.oom; i++) {
				char rel[PP_FO_REL_MAX];
				struct stat cs;
				if (l.e[i].kind == FO_KIND_OTHER) continue;
				join(rel, sizeof rel, c->rel, l.pool + l.e[i].off);
				if (!servable(rel) || pp_fo_stat(&g.fo, rel, &cs) != FO_OK) continue;
				prop_response(&b, rel, &cs, q);
			}
			pp_fo_list_free(&l);
		}
	}
	sb_str(&b, "</D:multistatus>\n");
	free(q);
	if (b.oom) { sb_free(&b); reply_text(c, 500, "Out of memory"); return; }
	reply(c, 207, "application/xml; charset=utf-8", b.p, b.n, NULL);
	sb_free(&b);
}

static void do_proppatch(struct conn *c)
{
	struct xmlq *q = calloc(1, sizeof *q);
	struct stat st;
	if (!q) { reply_text(c, 500, "Out of memory"); return; }
	if (xml_read(c->mem.p ? c->mem.p : "", c->mem.n, q) < 0) { free(q); reply_text(c, 400, "Bad XML"); return; }
	int err = pp_fo_stat(&g.fo, c->rel, &st);
	if (!err && pp_fo_protection(c->rel) == FO_READONLY) err = FO_PROTECTED;
	if (err) { free(q); reply_fo(c, err); return; }
	/* Nothing is stored: every property is answered as set (Windows sets its file times after
	 * each upload, and only needs the answer). */
	struct sb b = { 0 };
	sb_str(&b, "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:multistatus xmlns:D=\"DAV:\">\n<D:response>");
	sb_href(&b, c->rel, S_ISDIR(st.st_mode));
	sb_str(&b, "<D:propstat><D:prop>");
	for (int i = 0; i < q->n; i++) sb_prop_name(&b, &q->props[i]);
	sb_str(&b, "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n</D:multistatus>\n");
	free(q);
	if (b.oom) { sb_free(&b); reply_text(c, 500, "Out of memory"); return; }
	reply(c, 207, "application/xml; charset=utf-8", b.p, b.n, NULL);
	sb_free(&b);
}

/* ---- LOCK and UNLOCK: answered, never enforced (class 2 for Finder's read-write mount) */

static void do_lock(struct conn *c)
{
	struct xmlq *q = calloc(1, sizeof *q);
	struct stat st;
	int created = 0;
	if (!q) { reply_text(c, 500, "Out of memory"); return; }
	if (c->mem.n && xml_read(c->mem.p, c->mem.n, q) < 0) { free(q); reply_text(c, 400, "Bad XML"); return; }
	int shared = q->shared;
	free(q);
	if (!*c->rel || pp_fo_protection(c->rel) == FO_READONLY) { reply_fo(c, FO_PROTECTED); return; }
	int err = pp_fo_stat(&g.fo, c->rel, &st);
	if (err == FO_NOT_FOUND) {
		/* A lock on a name not there makes an empty file (RFC 4918 section 7.3). */
		struct pp_fo_put p;
		err = pp_fo_put_begin(&g.fo, c->rel, 0, 0, 0, &p);
		if (!err) err = pp_fo_put_commit(&p, &g.fo, -1);
		if (!err) err = pp_fo_stat(&g.fo, c->rel, &st);
		created = !err;
	}
	if (err) { reply_fo(c, err); return; }
	unsigned secs = 3600;
	if (!strncasecmp(c->r.timeout, "Second-", 7)) {
		unsigned long v = strtoul(c->r.timeout + 7, NULL, 10);
		if (v && v < secs) secs = (unsigned)v;
	}
	char tok[37], extra[120];
	/* A refresh (no body, the lock's token in If): the same token back. */
	const char *old = c->mem.n ? NULL : strstr(c->r.ifh, "<opaquelocktoken:");
	if (old && strlen(old) >= 17 + 36 + 1 && old[17 + 36] == '>' && strspn(old + 17, "0123456789abcdef-") == 36) {
		memcpy(tok, old + 17, 36);
		tok[36] = 0;
	} else {
		tok_uuid(tok);
	}
	snprintf(extra, sizeof extra, "Lock-Token: <opaquelocktoken:%s>\r\n", tok);
	struct sb b = { 0 };
	sb_printf(&b, "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:prop xmlns:D=\"DAV:\"><D:lockdiscovery><D:activelock>"
	              "<D:locktype><D:write/></D:locktype><D:lockscope><D:%s/></D:lockscope><D:depth>%s</D:depth>"
	              "<D:timeout>Second-%u</D:timeout><D:locktoken><D:href>opaquelocktoken:%s</D:href></D:locktoken>"
	              "<D:lockroot>",
	          shared ? "shared" : "exclusive", S_ISDIR(st.st_mode) && strcmp(c->r.depth, "0") ? "infinity" : "0", secs, tok);
	sb_href(&b, c->rel, S_ISDIR(st.st_mode));
	sb_str(&b, "</D:lockroot></D:activelock></D:lockdiscovery></D:prop>\n");
	if (b.oom) { sb_free(&b); reply_text(c, 500, "Out of memory"); return; }
	reply(c, created ? 201 : 200, "application/xml; charset=utf-8", b.p, b.n, extra);
	sb_free(&b);
}

/* ---- the rest */

static void do_copy_move(struct conn *c)
{
	char dst[PP_FO_REL_MAX], dir[PP_FO_REL_MAX];
	int dslash = 0, replaced = 0;
	struct stat st;
	if (!c->r.has_dest) { reply_text(c, 400, "No destination"); return; }
	int s = dest_to_rel(c->r.dest, dst, sizeof dst, &dslash);
	if (s == 502) { reply_text(c, s, "Another server"); return; }
	if (s) { reply_bad_path(c, s); return; }
	if (!*c->rel || !*dst) { reply_fo(c, FO_PROTECTED); return; }
	if (!servable(dst)) { reply_fo(c, FO_PROTECTED); return; }
	/* A copy of PaperPlane itself would take what is private in it. */
	if (c->r.method == M_COPY && pp_fo_within("PaperPlane", c->rel)) { reply_fo(c, FO_PROTECTED); return; }
	int err = pp_fo_stat(&g.fo, c->rel, &st);
	if (err) { reply_text(c, fo_status(err, M_GET), pp_fo_strerror(err)); return; }
	int replace = !(c->r.overwrite[0] == 'F' || c->r.overwrite[0] == 'f');
	pp_fo_parent(dst, dir, sizeof dir);
	if (c->r.method == M_COPY) err = pp_fo_copy_to(&g.fo, c->rel, dir, pp_fo_base(dst), replace, &replaced);
	else err = pp_fo_move_to(&g.fo, c->rel, dir, pp_fo_base(dst), replace, &replaced);
	if (err) { reply_fo(c, err); return; }
	reply(c, replaced ? 204 : 201, NULL, NULL, 0, NULL);
}

static void do_mkcol(struct conn *c)
{
	char dir[PP_FO_REL_MAX];
	if (c->got) { reply_text(c, 415, "No body expected"); return; }
	if (!*c->rel) { reply_fo(c, FO_EXISTS); return; }
	enum pp_fo_name why = pp_fo_name_check_long(pp_fo_base(c->rel));
	if (why != NAME_OK) { reply_why(c, 400, pp_fo_name_problem(why), FO_BAD_NAME); return; }
	pp_fo_parent(c->rel, dir, sizeof dir);
	int err = pp_fo_mkdir(&g.fo, dir, pp_fo_base(c->rel));
	if (err == FO_BAD_NAME) { reply_why(c, 400, pp_fo_name_problem(pp_fo_name_check(pp_fo_base(c->rel))), err); return; }
	if (err) { reply_fo(c, err); return; }
	reply(c, 201, NULL, NULL, 0, NULL);
}

static void do_delete(struct conn *c)
{
	if (!*c->rel) { reply_fo(c, FO_PROTECTED); return; }
	int err = pp_fo_delete(&g.fo, c->rel);
	if (err) { reply_fo(c, err); return; }
	reply(c, 204, NULL, NULL, 0, NULL);
}

static void do_options(struct conn *c)
{
	reply(c, 200, NULL, NULL, 0, "DAV: 1, 2\r\nMS-Author-Via: DAV\r\nAllow: " ALLOW "\r\n");
}

/* ------------------------------------------------------------------ an upload's speed, the Wi-Fi */

/* A file of /proc into buf (NUL-ended): 0, or -1. */
static int read_small(const char *path, char *buf, size_t cap)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	size_t got = 0;
	if (fd < 0) return -1;
	while (got + 1 < cap) {
		ssize_t r = read(fd, buf + got, cap - 1 - got);
		if (r < 0 && errno == EINTR) continue;
		if (r <= 0) break;
		got += (size_t)r;
	}
	close(fd);
	buf[got] = 0;
	return got ? 0 : -1;
}

static char g_wbuf[16384];

/* The kernel's TCP counters (all connections; while an upload runs it is nearly all of them):
 * segments received (snmp Tcp InSegs), segments that came out of order, so one before them was
 * lost (netstat TCPOFOQueue), and segments that came again after the server had them, a sender's
 * retransmission after a timeout (TCPDSACKOldSent). -1 when unreadable. */
struct tcp_now { long segs, ofo, dup; };

static long table_value(const char *text, const char *prefix, const char *name)
{
	/* "Prefix: name1 name2 ...\nPrefix: v1 v2 ...\n" */
	size_t pl = strlen(prefix);
	const char *h = text;
	while ((h = strstr(h, prefix)) && h != text && h[-1] != '\n') h += pl;
	if (!h) return -1;
	const char *v = strchr(h, '\n');
	if (!v || strncmp(v + 1, prefix, pl)) return -1;
	v += 1 + pl;
	int idx = 0;
	size_t nl = strlen(name);
	const char *p = h + pl, *end = strchr(h, '\n');
	for (;;) {
		while (p < end && *p == ' ') p++;
		if (p >= end) return -1;
		const char *e = p;
		while (e < end && *e != ' ') e++;
		if ((size_t)(e - p) == nl && !strncmp(p, name, nl)) break;
		p = e;
		idx++;
	}
	for (int i = 0; i <= idx; i++) {
		while (*v == ' ') v++;
		if (!*v || *v == '\n') return -1;
		char *e;
		long x = strtol(v, &e, 10);
		if (e == v) return -1;
		if (i == idx) return x;
		v = e;
	}
	return -1;
}

static void tcp_read(struct tcp_now *t)
{
	t->segs = t->ofo = t->dup = -1;
	if (read_small("/proc/net/snmp", g_wbuf, sizeof g_wbuf) == 0) t->segs = table_value(g_wbuf, "Tcp:", "InSegs");
	if (read_small("/proc/net/netstat", g_wbuf, sizeof g_wbuf) == 0) {
		t->ofo = table_value(g_wbuf, "TcpExt:", "TCPOFOQueue");
		t->dup = table_value(g_wbuf, "TcpExt:", "TCPDSACKOldSent");
	}
}

static struct tcp_now g_tcp_last;

/* Samples waiting for their line: one per second while any upload runs. extra: bytes of uploads
 * that ended within the second under way. */
static uint64_t g_line_extra;
static struct {
	int n;
	uint64_t from;
	long kbps[SAMPLES_LINE];
	struct tcp_now t[SAMPLES_LINE];  /* each second's increase */
} g_line;

static void line_list(struct sb *b, const char *key, const long *v, size_t step)
{
	sb_printf(b, " %s=", key);
	for (int i = 0; i < g_line.n; i++) {
		long x = *(const long *)((const char *)v + step * (size_t)i);
		if (x < 0) sb_printf(b, "%s?", i ? "," : "");
		else sb_printf(b, "%s%ld", i ? "," : "", x);
	}
}

static void line_flush(void)
{
	if (!g_line.n) return;
	struct sb b = { 0 };
	sb_printf(&b, "rate from=%llu kBps=", (unsigned long long)g_line.from);
	for (int i = 0; i < g_line.n; i++) sb_printf(&b, "%s%ld", i ? "," : "", g_line.kbps[i]);
	if (g_line.t[0].segs >= 0) {
		line_list(&b, "segs", &g_line.t[0].segs, sizeof g_line.t[0]);
		line_list(&b, "ofo", &g_line.t[0].ofo, sizeof g_line.t[0]);
		line_list(&b, "dup", &g_line.t[0].dup, sizeof g_line.t[0]);
	}
	if (!b.oom) logf_("%s", b.p);
	sb_free(&b);
	g_line.n = 0;
}

static void rate_push(struct conn *c, uint64_t bytes)
{
	if (c->nrates >= RATES_MAX) return;
	if (c->nrates == c->caprates) {
		size_t cap = c->caprates ? c->caprates * 2 : 64;
		uint32_t *q = realloc(c->rates, cap * sizeof *q);
		if (!q) return;
		c->rates = q;
		c->caprates = cap;
	}
	c->rates[c->nrates++] = bytes > UINT32_MAX ? UINT32_MAX : (uint32_t)bytes;
}

static int cmp_u32(const void *a, const void *b)
{
	uint32_t x = *(const uint32_t *)a, y = *(const uint32_t *)b;
	return x < y ? -1 : x > y;
}

/* Once a second while uploads run: each one's bytes in that second, and the kernel's TCP counters. */
static void sample_tick(uint64_t now)
{
	uint64_t total = g_line_extra;
	g_line_extra = 0;
	for (int i = 0; i < MAX_CONN; i++) {
		struct conn *c = &g_conns[i];
		if (!c->put_open) continue;
		rate_push(c, c->sec_bytes);
		total += c->sec_bytes;
		c->sec_bytes = 0;
	}
	if (!g_line.n) g_line.from = now - TICK_MS;
	g_line.kbps[g_line.n] = (long)(total / 1024);
	struct tcp_now t, *d = &g_line.t[g_line.n];
	tcp_read(&t);
	d->segs = t.segs >= 0 && g_tcp_last.segs >= 0 ? t.segs - g_tcp_last.segs : -1;
	d->ofo = t.ofo >= 0 && g_tcp_last.ofo >= 0 ? t.ofo - g_tcp_last.ofo : -1;
	d->dup = t.dup >= 0 && g_tcp_last.dup >= 0 ? t.dup - g_tcp_last.dup : -1;
	g_tcp_last = t;
	if (++g_line.n == SAMPLES_LINE) line_flush();
}

/* The end of an upload (done or not): its speed per second (the first and last seconds are only
 * parts, so left out when there are more), the stalled seconds and its slowest write; into its log
 * line. Uploads of under 2 s have no whole
 * second: then only the writes. */
static void put_stats(struct conn *c)
{
	if (c->sec_bytes) rate_push(c, c->sec_bytes);
	g_line_extra += c->sec_bytes;
	c->sec_bytes = 0;
	/* Under 3 samples there is no whole second to tell: only the writes. */
	size_t n = c->nrates, from = 1, to = n > 2 ? n - 1 : 1;
	/* TCP: out-of-order and repeated segments meanwhile (above). */
	char tcp[96] = "";
	struct tcp_now t;
	tcp_read(&t);
	if (t.ofo >= 0 && c->ofo0 >= 0 && t.dup >= 0 && c->dup0 >= 0)
		snprintf(tcp, sizeof tcp, " ofo=+%ld dup=+%ld", t.ofo - c->ofo0, t.dup - c->dup0);
	size_t len = strlen(c->note);
	if (to > from) {
		uint32_t *v = malloc((to - from) * sizeof *v);
		if (!v) return;
		memcpy(v, c->rates + from, (to - from) * sizeof *v);
		qsort(v, to - from, sizeof *v, cmp_u32);
		unsigned stall = 0;
		for (size_t i = 0; i < to - from; i++) stall += v[i] < STALL_BYTES;
		snprintf(c->note + len, sizeof c->note - len, "%skBps=%u/%u/%u stall_s=%u write_ms=%llu/%llu%s",
		         len ? " " : "", v[0] / 1024, v[(to - from) / 2] / 1024, v[to - from - 1] / 1024, stall,
		         (unsigned long long)c->wr_ms_max, (unsigned long long)c->wr_ms_total, tcp);
		free(v);
	} else {
		snprintf(c->note + len, sizeof c->note - len, "%swrite_ms=%llu/%llu%s", len ? " " : "",
		         (unsigned long long)c->wr_ms_max, (unsigned long long)c->wr_ms_total, tcp);
	}
}

/* ------------------------------------------------------------------ uploads */

static uint64_t reserved_by_others(const struct conn *self)
{
	uint64_t r = 0;
	for (int i = 0; i < MAX_CONN; i++) {
		const struct conn *c = &g_conns[i];
		if (c != self && c->put_open && c->put.size != PP_FO_SIZE_UNKNOWN && c->put.size > c->put.done)
			r += c->put.size - c->put.done;
	}
	return r;
}

/* At the head of a PUT: everything checked before a byte of the body is read. 0, or the answer
 * is set. */
static int put_start(struct conn *c)
{
	if (!*c->rel || c->slash) { reply_text(c, 405, "Not a file"); return -1; }
	int replace = !(c->r.has_inm && !strcmp(c->r.inm, "*"));
	uint64_t size = c->r.chunked ? PP_FO_SIZE_UNKNOWN : c->r.cl;
	int err = pp_fo_put_begin(&g.fo, c->rel, size, replace, reserved_by_others(c), &c->put);
	if (err == FO_EXISTS && !replace) { reply_why(c, 412, pp_fo_strerror(err), err); return -1; }
	if (err == FO_BAD_NAME) {
		reply_why(c, 400, pp_fo_name_problem(pp_fo_name_check_long(pp_fo_base(c->rel))), err);
		return -1;
	}
	if (err) { reply_fo(c, err); return -1; }
	c->put_open = 1;
	{
		struct tcp_now t;
		tcp_read(&t);
		c->ofo0 = t.ofo;
		c->dup0 = t.dup;
		/* the first second's increase counts from here */
		if (!g.tick_at) g_tcp_last = t;
	}
	c->pbuf = malloc(PUT_BUF);
	if (!c->pbuf) { pp_fo_put_abort(&c->put, &g.fo); c->put_open = 0; reply_text(c, 500, "Out of memory"); return -1; }
	g.status_dirty = 2;
	return 0;
}

static int put_flush(struct conn *c)
{
	if (!c->plen) return FO_OK;
	/* The time each write takes (with fileops' fdatasync every 4 MiB), for the log: the socket
	 * is not read meanwhile. */
	uint64_t t = mono_ms();
	int err = pp_fo_put_write(&c->put, &g.fo, c->pbuf, c->plen);
	t = mono_ms() - t;
	c->wr_ms_total += t;
	if (t > c->wr_ms_max) c->wr_ms_max = t;
	c->plen = 0;
	if (!g.status_dirty) g.status_dirty = 1;
	return err;
}

static void put_finish(struct conn *c)
{
	int err = put_flush(c);
	uint64_t t = mono_ms();
	if (!err) err = pp_fo_put_commit(&c->put, &g.fo, -1);
	else pp_fo_put_abort(&c->put, &g.fo);
	t = mono_ms() - t;
	c->wr_ms_total += t;
	if (t > c->wr_ms_max) c->wr_ms_max = t;
	put_stats(c);
	int replaced = c->put.replace;
	c->put_open = 0;
	g.status_dirty = 2;
	if (err) { reply_fo(c, err); return; }
	g.uploads_done++;
	g.upload_bytes += c->put.done;
	reply(c, replaced ? 204 : 201, NULL, NULL, 0, NULL);
}

/* ------------------------------------------------------------------ the request, once read */

static void handle(struct conn *c)
{
	switch (c->r.method) {
	case M_OPTIONS: do_options(c); break;
	case M_GET: case M_HEAD: do_get(c); break;
	case M_PUT: put_finish(c); break;
	case M_DELETE: do_delete(c); break;
	case M_MKCOL: do_mkcol(c); break;
	case M_COPY: case M_MOVE: do_copy_move(c); break;
	case M_PROPFIND: do_propfind(c); break;
	case M_PROPPATCH: do_proppatch(c); break;
	case M_LOCK: do_lock(c); break;
	case M_UNLOCK: reply(c, 204, NULL, NULL, 0, NULL); break;
	default: reply_text(c, 501, "Not implemented");
	}
}

/* An answer before the body was read: the connection closes after it, unless no body was coming. */
static void refuse_early(struct conn *c)
{
	if (c->r.chunked || c->r.cl) c->close_after = 1;
}

/* 303 to the target's path, without its query: a relative Location, never one a browser could
 * read as another host ("//host" or "/\host": then "/"). The path is the target's own bytes,
 * printable ASCII without spaces (parse_head). */
static void token_redirect(struct conn *c, const char *target)
{
	char extra[TARGET_MAX + 32];
	size_t n = strcspn(target, "?#");
	if (target[0] != '/' || target[1] == '/' || target[1] == '\\' || n > TARGET_MAX) target = "/", n = 1;
	snprintf(extra, sizeof extra, "Location: %.*s\r\n", (int)n, target);
	reply(c, 303, "text/plain; charset=utf-8", "", 0, extra);
}

/* The head of a request is in c->in, n bytes with the blank line. */
static void on_head(struct conn *c, size_t n)
{
	char save = c->in[n];
	c->in[n] = 0;
	c->t0 = mono_ms();
	int s = parse_head(c->in, n, &c->r);
	c->in[n] = save;
	memmove(c->in, c->in + n, c->in_len - n);
	c->in_len -= n;
	if (s) {
		c->close_after = 1;
		reply_text(c, s, reason(s));
		return;
	}
	/* Host: required in HTTP/1.1 (parse_head), and when given it must be the server's address. */
	if ((c->r.has_host || c->r.http11) && !ci_eq(c->r.host, g.host_a) && !ci_eq(c->r.host, g.host_b)) {
		c->close_after = 1;
		reply_text(c, 400, "Wrong address");
		return;
	}
	uint64_t now = mono_ms();
	struct peer *p = peer_get(c->ip);
	p->last_seen = now;
	if (p->blocked_until > now) {
		c->close_after = 1;
		reply_text(c, 429, "Try again later");
		return;
	}
	/* Absolute form (a proxy's): only for the server's own address. */
	const char *target = c->r.target;
	if (!strncasecmp(target, "http://", 7)) {
		const char *h = target + 7, *e = strchr(h, '/');
		size_t hl = e ? (size_t)(e - h) : strlen(h);
		if (!((hl == strlen(g.host_a) && !strncmp(h, g.host_a, hl)) || (hl == strlen(g.host_b) && !strncmp(h, g.host_b, hl)))) {
			c->close_after = 1;
			reply_text(c, 400, "Wrong address");
			return;
		}
		target = e ? e : "/";
	}
	/* The QR code's token (GET and HEAD only): 1 this run's, -1 another, 0 none. */
	int tk = 0;
	if (c->r.method != M_OPTIONS) {
		/* The token first, then the cookie: a browser's page sends the cookie with every request,
		 * and a Digest it also sends (stale or not) is not needed then. */
		tk = token_check(&c->r, target);
		int ck = session_check(&c->r, c->ipstr);
		int a = tk == 1 || ck == 1 ? AUTH_OK : check_auth(&c->r);
		/* A token that is not this session's, with nothing else: a failed login, as a wrong
		 * password (the back-off below stops guessing). */
		if (a == AUTH_NONE && tk < 0) a = AUTH_BAD;
		if (a != AUTH_OK) {
			if (a == AUTH_BAD && ++p->fails >= FAILS_MAX) {
				p->blocked_until = now + BLOCK_MS;
				p->fails = 0;
				logf_("%s blocked for %d s after %d failed logins", c->ipstr, BLOCK_MS / 1000, FAILS_MAX);
			}
			g.challenges++;
			snprintf(c->note, sizeof c->note, "auth=%s%s%s ua=%s",
			         a == AUTH_NONE ? "none" : a == AUTH_STALE ? "stale" : "bad", tk < 0 ? " token=bad" : "",
			         ck < 0 ? " cookie=old" : "", c->r.ua ? c->r.ua : "-");
			refuse_early(c);
			challenge(c, a == AUTH_STALE);
			return;
		}
		/* A login with the token or the password: the answer gives the session cookie for what
		 * follows. */
		if (ck != 1) c->set_cookie = 1;
		if (tk)
			snprintf(c->note, sizeof c->note, "auth=%s ua=%s",
			         tk == 1 ? "token" : ck == 1 ? "cookie token=bad" : "password token=bad", c->r.ua ? c->r.ua : "-");
		p->fails = 0;
		if (!p->last_ok || now - p->last_ok >= CLIENT_MS) g.status_dirty = 2;
		p->last_ok = now;
	}
	if (writes(c->r.method) && c->r.has_origin) {
		char a[80], b[80];
		snprintf(a, sizeof a, "http://%s", g.host_a);
		snprintf(b, sizeof b, "http://%s", g.host_b);
		if (strcmp(c->r.origin, a) && strcmp(c->r.origin, b)) {
			refuse_early(c);
			reply_text(c, 403, "Not allowed from another site");
			return;
		}
	}
	if (!strcmp(target, "*") && c->r.method == M_OPTIONS) {
		do_options(c);
		return;
	}
	s = url_to_rel(target, c->rel, sizeof c->rel, &c->slash, c->query, sizeof c->query);
	if (s) {
		refuse_early(c);
		reply_bad_path(c, s);
		return;
	}
	if (!servable(c->rel)) {
		refuse_early(c);
		reply_why(c, 404, pp_fo_strerror(FO_NOT_FOUND), FO_NOT_FOUND);
		return;
	}
	/* Logged in with a k= in the address: to the same path without it, so the token leaves the
	 * address bar and the history (a dead one too). */
	if (tk) {
		refuse_early(c);
		token_redirect(c, target);
		return;
	}
	/* The body. */
	c->chunked = c->r.chunked;
	c->left = c->r.chunked ? 0 : c->r.cl;
	c->ch = CH_SIZE;
	if (c->r.method == M_PUT) {
		if (put_start(c) < 0) { refuse_early(c); return; }
		c->body = B_PUT;
	} else if (c->r.chunked || c->r.cl) {
		if (!c->r.chunked && c->r.cl > BODY_MEM_MAX) {
			c->close_after = 1;
			reply_text(c, 413, "Too large");
			return;
		}
		c->body = B_MEM;
	}
	if (c->body == B_NONE || (!c->chunked && !c->left)) {
		handle(c);
		return;
	}
	if (c->r.expect_continue) {
		static const char cont[] = "HTTP/1.1 100 Continue\r\n\r\n";
		if (send(c->fd, cont, sizeof cont - 1, MSG_NOSIGNAL) != (ssize_t)(sizeof cont - 1)) {
			conn_close(c);
			return;
		}
	}
	c->st = ST_BODY;
	c->deadline = mono_ms() + T_IO_MS;
}

/* Body bytes (decoded) for the request. 0, or -1 when an answer has been set (an error). */
static int body_data(struct conn *c, const char *p, size_t n)
{
	c->got += n;
	if (c->body == B_MEM) {
		if (c->mem.n + n > BODY_MEM_MAX) { c->close_after = 1; reply_text(c, 413, "Too large"); return -1; }
		sb_put(&c->mem, p, n);
		if (c->mem.oom) { c->close_after = 1; reply_text(c, 500, "Out of memory"); return -1; }
		return 0;
	}
	c->sec_bytes += n;
	if (c->got > PP_FO_FAT_MAX) {
		pp_fo_put_abort(&c->put, &g.fo);
		c->put_open = 0;
		c->close_after = 1;
		reply_fo(c, FO_TOO_BIG);
		return -1;
	}
	while (n) {
		size_t k = PUT_BUF - c->plen < n ? PUT_BUF - c->plen : n;
		memcpy(c->pbuf + c->plen, p, k);
		c->plen += k;
		p += k;
		n -= k;
		if (c->plen == PUT_BUF) {
			int err = put_flush(c);
			if (err) {
				pp_fo_put_abort(&c->put, &g.fo);
				c->put_open = 0;
				g.status_dirty = 2;
				c->close_after = 1;
				reply_fo(c, err);
				return -1;
			}
		}
	}
	return 0;
}

/* Raw body bytes: through the chunked decoder if needed. Returns how many were used (the rest
 * belongs to the next request), or -1 when an answer has been set. *done: the body is complete. */
static long body_feed(struct conn *c, const char *p, size_t n, int *done)
{
	size_t used = 0;
	*done = 0;
	if (!c->chunked) {
		size_t k = (uint64_t)n < c->left ? n : (size_t)c->left;
		if (k && body_data(c, p, k) < 0) return -1;
		c->left -= k;
		*done = c->left == 0;
		return (long)k;
	}
	while (used < n && c->ch != CH_DONE) {
		if (c->ch == CH_DATA) {
			size_t k = (uint64_t)(n - used) < c->left ? n - used : (size_t)c->left;
			if (body_data(c, p + used, k) < 0) return -1;
			used += k;
			c->left -= k;
			if (!c->left) { c->ch = CH_DATA_END; c->chlen = 0; }
			continue;
		}
		/* A line: the size, the CRLF after data, or a trailer. */
		char ch = p[used++];
		if (c->chlen + 1 >= sizeof c->chline) { c->close_after = 1; reply_text(c, 400, "Bad chunk"); return -1; }
		c->chline[c->chlen++] = ch;
		if (ch != '\n') continue;
		if (c->chlen < 2 || c->chline[c->chlen - 2] != '\r') { c->close_after = 1; reply_text(c, 400, "Bad chunk"); return -1; }
		c->chline[c->chlen - 2] = 0;
		size_t len = c->chlen - 2;
		c->chlen = 0;
		if (c->ch == CH_DATA_END) {
			if (len) { c->close_after = 1; reply_text(c, 400, "Bad chunk"); return -1; }
			c->ch = CH_SIZE;
		} else if (c->ch == CH_SIZE) {
			uint64_t v = 0;
			size_t i = 0;
			for (; i < len && hexval((unsigned char)c->chline[i]) >= 0; i++) {
				if (i >= 15) { c->close_after = 1; reply_fo(c, FO_TOO_BIG); return -1; }
				v = v << 4 | (uint64_t)hexval((unsigned char)c->chline[i]);
			}
			if (!i || (i < len && c->chline[i] != ';' && c->chline[i] != ' ' && c->chline[i] != '\t')) {
				c->close_after = 1;
				reply_text(c, 400, "Bad chunk");
				return -1;
			}
			if (c->body == B_PUT && c->got + v > PP_FO_FAT_MAX) {
				pp_fo_put_abort(&c->put, &g.fo);
				c->put_open = 0;
				c->close_after = 1;
				reply_fo(c, FO_TOO_BIG);
				return -1;
			}
			if (c->body == B_MEM && c->got + v > BODY_MEM_MAX) { c->close_after = 1; reply_text(c, 413, "Too large"); return -1; }
			c->left = v;
			c->ch = v ? CH_DATA : CH_TRAILER;
		} else if (c->ch == CH_TRAILER) {
			if (!len) c->ch = CH_DONE;
		}
	}
	*done = c->ch == CH_DONE;
	return (long)used;
}

/* Bytes after a head or a body: what is in c->in. */
static void use_input(struct conn *c)
{
	while (c->st == ST_HEAD || c->st == ST_BODY) {
		if (c->st == ST_HEAD) {
			char *e = c->in_len >= 4 ? memmem(c->in, c->in_len, "\r\n\r\n", 4) : NULL;
			if (!e) {
				if (c->in_len >= HEAD_MAX) {
					c->close_after = 1;
					c->t0 = mono_ms();
					reply_text(c, 431, reason(431));
				} else if (c->in_len) {
					/* the head under way: its own limit, from its first byte */
					if (c->deadline > mono_ms() + T_HEAD_MS) c->deadline = mono_ms() + T_HEAD_MS;
				}
				return;
			}
			on_head(c, (size_t)(e - c->in) + 4);
			continue;
		}
		if (!c->in_len) return;
		int done;
		long used = body_feed(c, c->in, c->in_len, &done);
		if (used < 0) return;
		memmove(c->in, c->in + used, c->in_len - (size_t)used);
		c->in_len -= (size_t)used;
		if (done) handle(c);
		else return;
	}
}

static void on_readable(struct conn *c)
{
	if (c->st == ST_DRAIN) {
		ssize_t r = read(c->fd, g_rbuf, PUT_BUF);
		if (r == 0 || (r < 0 && errno != EAGAIN && errno != EINTR)) conn_close(c);
		return;
	}
	if (c->st == ST_HEAD) {
		ssize_t r = read(c->fd, c->in + c->in_len, HEAD_MAX - c->in_len);
		if (r == 0 || (r < 0 && errno != EAGAIN && errno != EINTR)) { conn_close(c); return; }
		if (r < 0) return;
		if (!c->in_len) c->deadline = mono_ms() + T_HEAD_MS;
		c->in_len += (size_t)r;
		use_input(c);
		return;
	}
	/* ST_BODY: read on, up to READ_MAX this turn. */
	size_t total = 0;
	while (c->st == ST_BODY && total < READ_MAX) {
		ssize_t r = read(c->fd, g_rbuf, PUT_BUF);
		if (r == 0 || (r < 0 && errno != EAGAIN && errno != EINTR)) {
			/* The client went away mid-body: nothing of an upload is kept. */
			c->status = 499;
			if (c->put_open) {
				put_stats(c);
				/* The temporary file goes before the log line, so the line means it is gone. */
				pp_fo_put_abort(&c->put, &g.fo);
				c->put_open = 0;
				g.status_dirty = 2;
			}
			log_request(c, "aborted=client_gone");
			conn_close(c);
			return;
		}
		if (r < 0) return;
		total += (size_t)r;
		c->deadline = mono_ms() + T_IO_MS;
		int done;
		long used = body_feed(c, g_rbuf, (size_t)r, &done);
		if (used < 0) return;
		if (done) {
			/* What follows the body is the next request's. */
			size_t rest = (size_t)r - (size_t)used;
			if (rest > HEAD_MAX - c->in_len) rest = HEAD_MAX - c->in_len;
			memcpy(c->in + c->in_len, g_rbuf + used, rest);
			c->in_len += rest;
			handle(c);
			return;
		}
	}
}

static void on_writable(struct conn *c)
{
	while (c->out_off < c->out.n) {
		ssize_t w = send(c->fd, c->out.p + c->out_off, c->out.n - c->out_off, MSG_NOSIGNAL);
		if (w < 0) {
			if (errno == EAGAIN || errno == EINTR) return;
			conn_close(c);
			return;
		}
		c->out_off += (size_t)w;
		c->sent += (uint64_t)w;
		c->deadline = mono_ms() + T_IO_MS;
	}
	while (c->fleft) {
#ifdef __linux__
		off_t off = (off_t)c->foff;
		size_t want = c->fleft > (1u << 20) ? (1u << 20) : (size_t)c->fleft;
		ssize_t w = sendfile(c->fd, c->ffd, &off, want);
#else
		size_t want = c->fleft > PUT_BUF ? PUT_BUF : (size_t)c->fleft;
		ssize_t w = pread(c->ffd, g_rbuf, want, (off_t)c->foff);
		if (w > 0) w = send(c->fd, g_rbuf, (size_t)w, MSG_NOSIGNAL);
#endif
		if (w < 0) {
			if (errno == EAGAIN || errno == EINTR) return;
			conn_close(c);
			return;
		}
		if (w == 0) { conn_close(c); return; } /* the file got shorter */
		c->foff += (uint64_t)w;
		c->fleft -= (uint64_t)w;
		c->sent += (uint64_t)w;
		c->deadline = mono_ms() + T_IO_MS;
	}
	log_request(c, NULL);
	if (c->close_after) {
		shutdown(c->fd, SHUT_WR);
		c->st = ST_DRAIN;
		c->deadline = mono_ms() + T_DRAIN_MS;
		return;
	}
	conn_next(c);
	if (c->in_len) use_input(c);
}

/* ------------------------------------------------------------------ the status file */

static void status_write(const char *state)
{
	char tmp[PATH_MAX];
	struct sb b = { 0 };
	uint64_t now = mono_ms();
	snprintf(tmp, sizeof tmp, "%s.tmp", g.status_path);
	sb_printf(&b, "state=%s\npid=%d\n", state, (int)getpid());
	if (g.port == 80) sb_printf(&b, "url=http://%s/\n", g.ip);
	else sb_printf(&b, "url=http://%s:%d/\n", g.ip, g.port);
	sb_printf(&b, "ip=%s\nport=%d\nuser=%s\nclients=%u\n", g.ip, g.port, g.user, clients_now(now));
	int active = 0;
	const struct conn *first = NULL;
	for (int i = 0; i < MAX_CONN; i++) {
		if (g_conns[i].put_open) {
			active++;
			if (!first || g_conns[i].t0 < first->t0) first = &g_conns[i];
		}
	}
	sb_printf(&b, "uploading=%d\n", active);
	if (first) {
		char h[2 * 1024 + 1];
		hex((const unsigned char *)first->put.name, strlen(first->put.name), h);
		sb_printf(&b, "upload_name_hex=%s\nupload_done=%llu\n", h, (unsigned long long)first->put.done + first->plen);
		if (first->put.size != PP_FO_SIZE_UNKNOWN) sb_printf(&b, "upload_total=%llu\n", (unsigned long long)first->put.size);
		else sb_str(&b, "upload_total=\n");
	}
	sb_printf(&b, "uploads=%u\nuploaded_bytes=%llu\ngen=%llu\n", g.uploads_done, g.upload_bytes, (unsigned long long)now);
	int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
	if (fd >= 0) {
		ssize_t w = b.oom ? -1 : write(fd, b.p, b.n);
		close(fd);
		if (w == (ssize_t)b.n) rename(tmp, g.status_path);
		else unlink(tmp);
	}
	sb_free(&b);
	g.status_at = now;
	g.status_dirty = 0;
}

/* ------------------------------------------------------------------ the loop */

static void on_signal(int sig)
{
	(void)sig;
	g_stop = 1;
}

static struct conn *conn_free_slot(void)
{
	for (int i = 0; i < MAX_CONN; i++) if (g_conns[i].st == ST_FREE) return &g_conns[i];
	/* All in use: the kept-alive one idle longest makes room. */
	struct conn *idle = NULL;
	for (int i = 0; i < MAX_CONN; i++) {
		struct conn *c = &g_conns[i];
		if (c->st == ST_HEAD && !c->in_len && (!idle || c->deadline < idle->deadline)) idle = c;
	}
	if (idle) conn_close(idle);
	return idle;
}

static int any_idle_or_free(void)
{
	for (int i = 0; i < MAX_CONN; i++)
		if (g_conns[i].st == ST_FREE || (g_conns[i].st == ST_HEAD && !g_conns[i].in_len)) return 1;
	return 0;
}

static void on_accept(void)
{
	struct sockaddr_in sa;
	socklen_t sl = sizeof sa;
#ifdef __linux__
	int fd = accept4(g_listen, (struct sockaddr *)&sa, &sl, SOCK_NONBLOCK | SOCK_CLOEXEC);
#else
	int fd = accept(g_listen, (struct sockaddr *)&sa, &sl);
	if (fd >= 0) { fcntl(fd, F_SETFL, O_NONBLOCK); fcntl(fd, F_SETFD, FD_CLOEXEC); }
#endif
	if (fd < 0) return;
	struct conn *c = conn_free_slot();
	if (!c) { close(fd); return; }
	int one = 1;
	setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
	memset(c, 0, sizeof *c);
	c->fd = fd;
	c->ffd = -1;
	c->ip = ntohl(sa.sin_addr.s_addr);
	inet_ntop(AF_INET, &sa.sin_addr, c->ipstr, sizeof c->ipstr);
	conn_next(c);
	c->deadline = mono_ms() + T_HEAD_MS;
}

static void timeouts(uint64_t now)
{
	for (int i = 0; i < MAX_CONN; i++) {
		struct conn *c = &g_conns[i];
		if (c->st == ST_FREE || c->deadline > now) continue;
		if (c->st == ST_BODY) {
			c->status = 408;
			if (c->put_open) put_stats(c);
			log_request(c, "aborted=timeout");
		}
		conn_close(c);
	}
}

static int run(void)
{
	struct pollfd pf[MAX_CONN + 1];
	struct conn *who[MAX_CONN + 1];
	sigset_t during;
	sigemptyset(&during);
	unsigned last_clients = clients_now(mono_ms());
	while (!g_stop) {
		uint64_t now = mono_ms();
		timeouts(now);
		unsigned cl = clients_now(now);
		if (cl != last_clients) { last_clients = cl; g.status_dirty = 2; }
		/* One sample a second while an upload runs; the last line when none does. */
		int any_put = 0;
		for (int i = 0; i < MAX_CONN; i++) any_put |= g_conns[i].put_open;
		if (any_put) {
			if (!g.tick_at) {
				g.tick_at = now + TICK_MS;
			} else if (now >= g.tick_at) {
				sample_tick(now);
				g.tick_at += TICK_MS;
				if (g.tick_at <= now) g.tick_at = now + TICK_MS;
			}
		} else if (g.tick_at) {
			if (g_line_extra) sample_tick(now); /* the last second's part */
			line_flush();
			g.tick_at = 0;
		}
		if (g.status_dirty == 2 || (g.status_dirty && now - g.status_at >= STATUS_EVERY_MS)) status_write("on");
		int n = 0;
		if (any_idle_or_free()) { pf[n].fd = g_listen; pf[n].events = POLLIN; who[n++] = NULL; }
		uint64_t wake = UINT64_MAX;
		int uploading = 0;
		for (int i = 0; i < MAX_CONN; i++) {
			struct conn *c = &g_conns[i];
			if (c->st == ST_FREE) continue;
			pf[n].fd = c->fd;
			pf[n].events = c->st == ST_SEND ? POLLOUT : POLLIN;
			who[n++] = c;
			if (c->deadline < wake) wake = c->deadline;
			uploading |= c->put_open;
		}
		if (g.status_dirty && g.status_at + STATUS_EVERY_MS < wake) wake = g.status_at + STATUS_EVERY_MS;
		if (g.tick_at && g.tick_at < wake) wake = g.tick_at;
		/* An address stops counting as a client CLIENT_MS after its last request. */
		for (int i = 0; i < PEERS; i++) {
			uint64_t until = g_peers[i].last_ok + CLIENT_MS;
			if (g_peers[i].last_ok && until > now && until < wake) wake = until;
		}
		(void)uploading;
		struct timespec ts, *tp = NULL;
		if (wake != UINT64_MAX) {
			uint64_t d = wake > now ? wake - now : 0;
			ts.tv_sec = (time_t)(d / 1000);
			ts.tv_nsec = (long)(d % 1000) * 1000000;
			tp = &ts;
		}
		int r = ppoll(pf, (nfds_t)n, tp, &during);
		if (r < 0) {
			if (errno == EINTR) continue;
			logf_("poll failed: %s", strerror(errno));
			return 1;
		}
		for (int i = 0; i < n; i++) {
			if (!pf[i].revents) continue;
			if (!who[i]) { on_accept(); continue; }
			struct conn *c = who[i];
			if (c->fd != pf[i].fd || c->st == ST_FREE) continue;
			if (pf[i].revents & (POLLERR | POLLNVAL)) { conn_close(c); continue; }
			if (c->st == ST_SEND) {
				if (pf[i].revents & (POLLOUT | POLLHUP)) on_writable(c);
			} else if (pf[i].revents & (POLLIN | POLLHUP)) {
				on_readable(c);
			}
			/* An answer set while reading goes out now, without waiting for the next poll. */
			if (c->st == ST_SEND) on_writable(c);
		}
	}
	return 0;
}

/* ------------------------------------------------------------------ main */

static int usage(void)
{
	fprintf(stderr, "usage: ppxferd --root DIR --bind IPV4 [--port N] --user NAME --pass-file FILE --status FILE"
	                " [--token-file FILE] [--log FILE] [--systems DIR]\n");
	return 2;
}

#ifndef PPXFERD_NO_MAIN
/* --systems DIR: the system folders fileops keeps (pp_fo_system_folders), one for each folder in DIR,
 * the image's GAMES skeleton's Roms/ (ppxfer passes it): the folders the image builder made there from
 * the frontend's list, which follows the device's chip. The number found, or -1 (unreadable, or more
 * than SYSTEMS_MAX). */
#define SYSTEMS_MAX 64
static char g_sys_names[SYSTEMS_MAX][64];
static const char *g_sys_list[SYSTEMS_MAX + 1];

static int systems_load(const char *dir)
{
	DIR *d = opendir(dir);
	if (!d) return -1;
	int n = 0;
	struct dirent *e;
	while ((e = readdir(d))) {
		size_t len = strlen(e->d_name);
		if (e->d_name[0] == '.' || len >= sizeof g_sys_names[0]) continue;
		char p[PATH_MAX];
		struct stat st;
		if ((size_t)snprintf(p, sizeof p, "%s/%s", dir, e->d_name) >= sizeof p) continue;
		if (stat(p, &st) != 0 || !S_ISDIR(st.st_mode)) continue;
		if (n == SYSTEMS_MAX) { n = -1; break; }
		memcpy(g_sys_names[n], e->d_name, len + 1);
		g_sys_list[n] = g_sys_names[n];
		n++;
	}
	closedir(d);
	if (n < 0) return -1;
	g_sys_list[n] = NULL;
	pp_fo_system_folders = g_sys_list;
	return n;
}

int main(int argc, char **argv)
{
	const char *bind_ip = NULL, *pass_file = NULL, *token_file = NULL, *systems_dir = NULL;
	g.port = 80;
	for (int i = 1; i < argc; i++) {
		const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
		if (!v) return usage();
		if (!strcmp(a, "--root")) g.root = v;
		else if (!strcmp(a, "--bind")) bind_ip = v;
		else if (!strcmp(a, "--port")) g.port = atoi(v);
		else if (!strcmp(a, "--user")) g.user = v;
		else if (!strcmp(a, "--pass-file")) pass_file = v;
		else if (!strcmp(a, "--token-file")) token_file = v;
		else if (!strcmp(a, "--status")) g.status_path = v;
		else if (!strcmp(a, "--log")) g_log_path = v;
		else if (!strcmp(a, "--systems")) systems_dir = v;
		else return usage();
		i++;
	}
	if (!g.root || !bind_ip || !g.user || !pass_file || !g.status_path || g.port < 1 || g.port > 65535) return usage();
	if (!*g.user || strchr(g.user, ':') || strlen(g.user) > 32) return usage();
	if (g_log_path) g_log_fd = open(g_log_path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
	struct in_addr ia;
	if (inet_pton(AF_INET, bind_ip, &ia) != 1) return usage();
	inet_ntop(AF_INET, &ia, g.ip, sizeof g.ip);
	snprintf(g.host_a, sizeof g.host_a, "%s", g.ip);
	snprintf(g.host_b, sizeof g.host_b, "%s:%d", g.ip, g.port);
	g.fo.root = g.root;
	{
		int fd = open(pass_file, O_RDONLY | O_CLOEXEC);
		ssize_t n = fd >= 0 ? read(fd, g.pass, sizeof g.pass - 1) : -1;
		if (fd >= 0) close(fd);
		if (n < 0) { logf_("start failed: no pass file"); return 4; }
		g.pass[n] = 0;
		g.pass[strcspn(g.pass, "\r\n")] = 0;
		if (strlen(g.pass) < 4) { logf_("start failed: pass file too short"); return 4; }
	}
	if (token_file) {
		/* The QR code's token, as the password: read once, never logged. TOKEN_MIN to TOKEN_MAX
		 * lowercase letters and digits, or no start. */
		int fd = open(token_file, O_RDONLY | O_CLOEXEC);
		ssize_t n = fd >= 0 ? read(fd, g.token, sizeof g.token - 1) : -1;
		if (fd >= 0) close(fd);
		if (n < 0) { logf_("start failed: no token file"); return 4; }
		g.token[n] = 0;
		g.token[strcspn(g.token, "\r\n")] = 0;
		size_t tl = strlen(g.token);
		int ok = tl >= TOKEN_MIN && tl <= TOKEN_MAX;
		for (size_t i = 0; i < tl; i++) ok &= (g.token[i] >= '0' && g.token[i] <= '9') || (g.token[i] >= 'a' && g.token[i] <= 'z');
		if (!ok) { memset(g.token, 0, sizeof g.token); logf_("start failed: bad token file"); return 4; }
	}
	int systems = 0;
	if (systems_dir && (systems = systems_load(systems_dir)) < 0) { logf_("start failed: systems folder"); return 4; }
	md5_join(g.ha1, 3, g.user, REALM, g.pass);
	fill_random(g.key, sizeof g.key);
	fill_random(&g.nonce_next, sizeof g.nonce_next);
	g_rbuf = malloc(PUT_BUF);
	if (!g_rbuf) return 1;
	for (int i = 0; i < MAX_CONN; i++) { g_conns[i].fd = -1; g_conns[i].ffd = -1; }

	struct sigaction sa;
	memset(&sa, 0, sizeof sa);
	sa.sa_handler = SIG_IGN;
	sigaction(SIGPIPE, &sa, NULL);
	sa.sa_handler = on_signal;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	sigset_t block;
	sigemptyset(&block);
	sigaddset(&block, SIGTERM);
	sigaddset(&block, SIGINT);
	sigprocmask(SIG_BLOCK, &block, NULL);

	g_listen = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
	int one = 1;
	struct sockaddr_in sin;
	memset(&sin, 0, sizeof sin);
	sin.sin_family = AF_INET;
	sin.sin_port = htons((uint16_t)g.port);
	sin.sin_addr = ia;
	if (g_listen < 0 || setsockopt(g_listen, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one) < 0 ||
	    bind(g_listen, (struct sockaddr *)&sin, sizeof sin) < 0 || listen(g_listen, 16) < 0 ||
	    fcntl(g_listen, F_SETFL, O_NONBLOCK) < 0) {
		logf_("start failed: bind %s:%d: %s", g.ip, g.port, strerror(errno));
		status_write("failed");
		return 3;
	}
	int cleaned = pp_fo_cleanup(g.root);
	g.t_start = mono_ms();
	char rmem[64] = "?";
	if (read_small("/proc/sys/net/ipv4/tcp_rmem", rmem, sizeof rmem) == 0) {
		for (char *q = rmem; *q; q++) if (*q == '\t' || *q == ' ') *q = ',';
		rmem[strcspn(rmem, "\n")] = 0;
	}
	logf_("start ip=%s port=%d user=%s pid=%d cleaned=%d systems=%d token=%s tcp_rmem=%s", g.ip, g.port, g.user,
	      (int)getpid(), cleaned, systems, g.token[0] ? "yes" : "no", rmem);
	status_write("on");
	int rc = run();
	unsigned aborted = 0;
	for (int i = 0; i < MAX_CONN; i++) {
		if (g_conns[i].st == ST_FREE) continue;
		if (g_conns[i].put_open) {
			aborted++;
			g_conns[i].status = 499;
			put_stats(&g_conns[i]);
			log_request(&g_conns[i], "aborted=server_stopped");
		}
		conn_close(&g_conns[i]);
	}
	close(g_listen);
	line_flush();
	logf_("stop uploads=%u bytes=%llu aborted=%u s=%llu challenges=%u", g.uploads_done, g.upload_bytes, aborted,
	      (unsigned long long)((mono_ms() - g.t_start) / 1000), g.challenges);
	status_write("off");
	return rc;
}
#endif
