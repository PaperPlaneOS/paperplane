/* SPDX-License-Identifier: MIT */
/* PaperPlane's Dropbear options (packages/dropbear/build.sh). Everything not here is Dropbear's
 * default_options.h. Under Dropbear's licence (its LICENSE file; THIRD_PARTY.md). */

/* One process per connection, forked from the listener, no re-exec of /proc/self/exe: every
 * process stays "dropbear" by name, which ppssh's stop looks for. */
#define DROPBEAR_REEXEC 0
/* The host key is given with -r (GAMES/PaperPlane/ssh/), the pid file with -P. */
#define DROPBEAR_PIDFILE "/run/ppssh/pid"
/* No X server, no agent, no /etc/motd on the device. */
#define DROPBEAR_X11FWD 0
#define DROPBEAR_SVR_AGENTFWD 0
#define DO_MOTD 0
/* scp and sftp from any client: OpenSSH's sftp-server, built beside it, in /usr/sbin with the rest. */
#define DROPBEAR_SFTPSERVER 1
#define SFTPSERVER_PATH "/usr/sbin/sftp-server"
/* BusyBox's applets are in /bin and /sbin; PaperPlane's tools in /usr/sbin and /usr/bin. */
#define DEFAULT_PATH "/usr/bin:/bin"
#define DEFAULT_ROOT_PATH "/usr/sbin:/usr/bin:/sbin:/bin"
