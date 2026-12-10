/* SPDX-License-Identifier: GPL-3.0-or-later */
/* A bounded fuzz run of ppxferd's request handling (tests/behaviour/test_xfer.py, class Fuzz).
 *
 *   xfer_fuzz ROOT SECONDS SEED
 *
 * Built with ppxferd.c included (PPXFERD_NO_MAIN) and AddressSanitizer and UBSan, in a Linux
 * container. Mutates a set of real requests (random bytes, cuts, copies, splices) and feeds each
 * to: the head parser, the URL and Destination decoders, the token's k= reader and the log's
 * copy of a target, the Digest parser and check, the XML
 * reader, the Range parser, the chunked body decoder, and a whole connection (a socketpair) whose
 * requests reach the handlers on the folder ROOT. Any crash, leak or undefined behaviour stops it
 * with the sanitizer's report; otherwise it prints how many inputs ran. */
#define PPXFERD_NO_MAIN
#include "../tools/xfer/ppxferd.c"

static uint64_t rng = 88172645463325252ull;
static uint64_t rnd(void) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return rng; }

static const char *const seeds[] = {
	"GET / HTTP/1.1\r\nHost: 192.0.2.7\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"GET /Roms/game.zip?pp=ls HTTP/1.1\r\nHost: 192.0.2.7\r\nRange: bytes=1-3\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"PUT /Roms/new.gba HTTP/1.1\r\nHost: 192.0.2.7:80\r\nContent-Length: 5\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\nhello",
	"PUT /Roms/c.bin HTTP/1.1\r\nHost: 192.0.2.7\r\nTransfer-Encoding: chunked\r\nExpect: 100-continue\r\n"
	"Authorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n5\r\nhello\r\n3;x=y\r\nabc\r\n0\r\nT: v\r\n\r\n",
	"PROPFIND /Roms/ HTTP/1.1\r\nHost: 192.0.2.7\r\nDepth: 1\r\nContent-Length: 160\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n"
	"<?xml version=\"1.0\"?><D:propfind xmlns:D=\"DAV:\" xmlns:Z=\"urn:x\"><D:prop><D:getcontentlength/><Z:a/></D:prop></D:propfind>  ",
	"PROPPATCH /Roms/game.zip HTTP/1.1\r\nHost: 192.0.2.7\r\nContent-Length: 150\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n"
	"<D:propertyupdate xmlns:D=\"DAV:\"><D:set><D:prop><x:a xmlns:x=\"u\">1</x:a></D:prop></D:set><!-- c --><![CDATA[x]]></D:propertyupdate>",
	"LOCK /Roms/x.txt HTTP/1.1\r\nHost: 192.0.2.7\r\nTimeout: Second-600\r\nIf: (<opaquelocktoken:01234567-89ab-cdef-0123-456789abcdef>)\r\n"
	"Authorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"MOVE /Roms/game.zip HTTP/1.1\r\nHost: 192.0.2.7\r\nDestination: http://192.0.2.7/Roms/GAME.ZIP\r\nOverwrite: F\r\n"
	"Authorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"COPY /Roms HTTP/1.1\r\nHost: 192.0.2.7\r\nDestination: /Inbox/r%20s\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"MKCOL /Inbox/New%20folder HTTP/1.1\r\nHost: 192.0.2.7\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"DELETE /Inbox/New%20folder/ HTTP/1.1\r\nHost: 192.0.2.7\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
	"GET /Roms/game.zip HTTP/1.1\r\nHost: 192.0.2.7\r\nAuthorization: Digest username=\"paperplane\", realm=\"PaperPlane\", "
	"nonce=\"0000000100000002aaaaaaaaaaaaaaaa\", uri=\"/Roms/game.zip\", qop=auth, nc=00000001, cnonce=\"ab\", "
	"response=\"0123456789abcdef0123456789abcdef\", algorithm=MD5\r\n\r\n",
	"OPTIONS * HTTP/1.1\r\nHost: 192.0.2.7\r\n\r\nOPTIONS / HTTP/1.0\r\nConnection: keep-alive\r\n\r\n",
	/* The QR code's login: the token, a wrong one, and one with the password. */
	"GET /Roms/?x=1&k=7m2pq9x4tk3hv8wd HTTP/1.1\r\nHost: 192.0.2.7\r\n\r\nHEAD //x/?k=7m2pq9x4tk3hv8wd HTTP/1.1\r\n"
	"Host: 192.0.2.7\r\n\r\n",
	"GET /?k=wrong&k=7m2pq9x4tk3hv8wd HTTP/1.1\r\nHost: 192.0.2.7\r\nAuthorization: Basic cGFwZXJwbGFuZTpzZWNyZXQ=\r\n\r\n",
};
#define NSEEDS (sizeof seeds / sizeof seeds[0])

static size_t mutate(char *buf, size_t cap)
{
	const char *s = seeds[rnd() % NSEEDS];
	size_t n = strlen(s);
	if (n > cap) n = cap;
	memcpy(buf, s, n);
	int rounds = 1 + (int)(rnd() % 8);
	for (int r = 0; r < rounds; r++) {
		switch (rnd() % 7) {
		case 0: if (n) buf[rnd() % n] = (char)rnd(); break;                       /* a random byte */
		case 1: if (n) buf[rnd() % n] ^= (char)(1u << (rnd() % 8)); break;         /* a bit */
		case 2: if (n > 1) { size_t at = rnd() % n, k = rnd() % (n - at); memmove(buf + at, buf + at + k, n - at - k); n -= k; } break;
		case 3: { /* a piece of itself, repeated */
			if (!n) break;
			size_t at = rnd() % n, k = 1 + rnd() % (n - at), to = rnd() % (n + 1), times = 1 + rnd() % 64;
			char piece[256];
			if (k > sizeof piece) k = sizeof piece;
			memcpy(piece, buf + at, k);
			for (size_t t = 0; t < times && n + k <= cap; t++) {
				memmove(buf + to + k, buf + to, n - to);
				memcpy(buf + to, piece, k);
				n += k;
			}
			break;
		}
		case 4: { /* a splice from another seed */
			const char *o = seeds[rnd() % NSEEDS];
			size_t ol = strlen(o), at = rnd() % (n + 1), from = rnd() % ol, k = rnd() % (ol - from + 1);
			if (n + k > cap) break;
			memmove(buf + at + k, buf + at, n - at);
			memcpy(buf + at, o + from, k);
			n += k;
			break;
		}
		case 5: { /* an interesting token */
			static const char *const tok[] = { "%", "%2", "%00", "%2f", "..", "/../", "\r\n", "\r\n\r\n", "\n", "~1",
			                                   "PAPERP~1", "PaperPlane/wifi", ".pp-tmp-01234567", "ffffffffffffffff",
			                                   "4294967296", "-", "bytes=", "<", ">", "xmlns:a=\"\"", "\"", "\\", ":" };
			const char *t = tok[rnd() % (sizeof tok / sizeof tok[0])];
			size_t k = strlen(t), at = rnd() % (n + 1);
			if (n + k > cap) break;
			memmove(buf + at + k, buf + at, n - at);
			memcpy(buf + at, t, k);
			n += k;
			break;
		}
		case 6: n = n ? rnd() % n : 0; break; /* cut short */
		}
	}
	return n;
}

static void drain(int fd)
{
	char b[65536];
	while (read(fd, b, sizeof b) > 0) {}
}

static void one_connection(const char *data, size_t n)
{
	int sv[2];
	if (socketpair(AF_UNIX, SOCK_STREAM, 0, sv) < 0) return;
	fcntl(sv[0], F_SETFL, O_NONBLOCK);
	fcntl(sv[1], F_SETFL, O_NONBLOCK);
	struct conn *c = &g_conns[0];
	memset(c, 0, sizeof *c);
	c->fd = sv[0];
	c->ffd = -1;
	c->ip = 0xC0000201;
	snprintf(c->ipstr, sizeof c->ipstr, "192.0.2.1");
	conn_next(c);
	size_t at = 0;
	for (int turns = 0; turns < 64 && c->st != ST_FREE; turns++) {
		if (c->st == ST_HEAD || c->st == ST_BODY) {
			size_t room = HEAD_MAX - c->in_len, k = n - at < room ? n - at : room;
			if (!k) break;
			if (c->st == ST_BODY) {
				int done;
				long used = body_feed(c, data + at, k, &done);
				if (used < 0) { at += k; continue; }
				at += (size_t)used;
				if (done) handle(c);
				continue;
			}
			memcpy(c->in + c->in_len, data + at, k);
			c->in_len += k;
			at += k;
			use_input(c);
		} else if (c->st == ST_SEND) {
			on_writable(c);
			drain(sv[1]);
		} else {
			break;
		}
	}
	if (c->st != ST_FREE) conn_close(c);
	close(sv[1]);
}

int main(int argc, char **argv)
{
	if (argc != 4) { fprintf(stderr, "usage: xfer_fuzz ROOT SECONDS SEED\n"); return 2; }
	g.root = argv[1];
	g.fo.root = g.root;
	g.user = "paperplane";
	snprintf(g.pass, sizeof g.pass, "secret");
	snprintf(g.ip, sizeof g.ip, "192.0.2.7");
	g.port = 80;
	snprintf(g.host_a, sizeof g.host_a, "192.0.2.7");
	snprintf(g.host_b, sizeof g.host_b, "192.0.2.7:80");
	md5_join(g.ha1, 3, g.user, REALM, g.pass);
	snprintf(g.token, sizeof g.token, "7m2pq9x4tk3hv8wd");
	g.status_path = "/tmp/xfer-fuzz-status";
	g_log_path = "/tmp/xfer-fuzz.log";
	g_log_fd = open(g_log_path, O_WRONLY | O_CREAT | O_TRUNC | O_APPEND, 0644);
	rng ^= strtoull(argv[3], NULL, 10) * 2654435761u;
	g_rbuf = malloc(PUT_BUF);
	uint64_t end = mono_ms() + strtoull(argv[2], NULL, 10) * 1000;
	char *buf = malloc(HEAD_MAX * 2);
	unsigned long count = 0;
	struct req *r = malloc(sizeof *r);
	while (mono_ms() < end) {
		size_t n = mutate(buf, HEAD_MAX * 2 - 1);
		buf[n] = 0;
		count++;
		/* The head parser alone, on a copy cut at the first blank line. */
		char *h = malloc(n + 1);
		memcpy(h, buf, n + 1);
		char *e = strstr(h, "\r\n\r\n");
		if (e) { e[4] = 0; parse_head(h, (size_t)(e + 4 - h), r); }
		free(h);
		/* The decoders, on the text as it is. */
		char rel[PP_FO_REL_MAX], query[64];
		int slash;
		url_to_rel(buf[0] == '/' ? buf : "/x", rel, sizeof rel, &slash, query, sizeof query);
		dest_to_rel(buf, rel, sizeof rel, &slash);
		char kv[TOKEN_MAX + 2], shown[320];
		target_k(buf, kv, sizeof kv);
		log_target(buf, shown, sizeof shown);
		struct digest *d = malloc(sizeof *d);
		parse_digest(buf, d);
		free(d);
		memset(r, 0, sizeof *r);
		snprintf(r->auth, sizeof r->auth, "%s%s", (rnd() & 1) ? "Digest " : "Basic ", buf);
		r->has_auth = 1;
		snprintf(r->mname, sizeof r->mname, "GET");
		snprintf(r->target, sizeof r->target, "/Roms/game.zip");
		check_auth(r);
		struct xmlq *xq = malloc(sizeof *xq);
		xml_read(buf, n, xq);
		free(xq);
		uint64_t from, len;
		parse_range(buf, rnd() % 100000, &from, &len);
		/* A whole connection; failed logins forgotten, so the back-off never stops the run. */
		memset(g_peers, 0, sizeof g_peers);
		one_connection(buf, n);
	}
	printf("inputs=%lu\n", count);
	free(buf);
	free(r);
	free(g_rbuf);
	return 0;
}
