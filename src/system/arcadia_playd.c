/* arcadia_playd.c - Fast static C framebuffer & evdev TCP daemon for Project Arcadia
 *
 * Replaces Python /tmp/play_agent.py (36% CPU, 11 MiB RSS, ~4.4 FPS) with a tiny
 * static mipsel-linux-musl daemon (<1 MiB RSS, 30-60 FPS at 160x120 / 320x240):
 *   - Zero-copy mmap("/dev/fb0") + FBIOGET_VSCREENINFO (panning yoffset + bpp)
 *   - On-device 1x / 2x / 4x downsampling + 32bpp alpha==0 QA audit
 *   - Direct pre-opened /dev/input/event0 (r36s-keys) & /dev/input/event1 (serializer-keys)
 *   - Persistent TCP_NODELAY dual-stack socket on port 9896 (USB NCM en10)
 *
 * Protocol (line commands over persistent TCP):
 *   SNAP [scale:1|2|4]  -> "OK <w> <h> <bpp> <bytes> <zero_alpha_pct>\n" + raw pixels
 *   KEY <dev> <code> <val> -> "OK\n"
 *   PRESS <dev> <code> <hold_ms> -> "OK\n"
 *   PING                -> "PONG\n"
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fb.h>
#include <linux/input.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t g_stop = 0;
static int g_fb_fd = -1;
static uint8_t *g_fb_map = NULL;
static size_t g_fb_len = 0;
static int g_ev_fd[2] = { -1, -1 };
static uint8_t g_out_buf[640 * 480 * 4];

static void on_sig(int s) { (void)s; g_stop = 1; }

static int write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0) {
        ssize_t n = send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        p += (size_t)n;
        len -= (size_t)n;
    }
    return 0;
}

static int read_line(int fd, char *buf, size_t cap) {
    size_t pos = 0;
    while (pos + 1 < cap) {
        char c = 0;
        ssize_t n = recv(fd, &c, 1, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return (pos > 0) ? (int)pos : -1;
        if (c == '\r') continue;
        if (c == '\n') break;
        buf[pos++] = c;
    }
    buf[pos] = '\0';
    return (int)pos;
}

static void open_hw(void) {
    g_fb_fd = open("/dev/fb0", O_RDONLY | O_CLOEXEC);
    if (g_fb_fd >= 0) {
        struct fb_fix_screeninfo fi;
        if (ioctl(g_fb_fd, FBIOGET_FSCREENINFO, &fi) == 0 && fi.smem_len > 0) {
            void *m = mmap(NULL, fi.smem_len, PROT_READ, MAP_SHARED, g_fb_fd, 0);
            if (m != MAP_FAILED) {
                g_fb_map = (uint8_t *)m;
                g_fb_len = fi.smem_len;
            }
        }
    }
    g_ev_fd[0] = open("/dev/input/event0", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
    g_ev_fd[1] = open("/dev/input/event1", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
}

static void inject_key(int dev, int code, int val) {
    if (dev < 0 || dev > 1 || g_ev_fd[dev] < 0) return;
    struct input_event ev[2];
    memset(ev, 0, sizeof ev);
    ev[0].type = EV_KEY;
    ev[0].code = (uint16_t)code;
    ev[0].value = val;
    ev[1].type = EV_SYN;
    ev[1].code = SYN_REPORT;
    ev[1].value = 0;
    ssize_t r = write(g_ev_fd[dev], ev, sizeof ev);
    (void)r;
}

static void sleep_ms(int ms) {
    if (ms <= 0) return;
    struct timespec ts;
    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    while (clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, &ts) == EINTR && !g_stop) {}
}

static int handle_snap(int cfd, int scale) {
    if (scale != 1 && scale != 2 && scale != 4) scale = 1;
    if (g_fb_fd < 0 || !g_fb_map) {
        const char *err = "ERR no_fb\n";
        return write_all(cfd, err, strlen(err));
    }
    struct fb_var_screeninfo vi;
    struct fb_fix_screeninfo fi;
    if (ioctl(g_fb_fd, FBIOGET_VSCREENINFO, &vi) != 0 ||
        ioctl(g_fb_fd, FBIOGET_FSCREENINFO, &fi) != 0) {
        const char *err = "ERR ioctl\n";
        return write_all(cfd, err, strlen(err));
    }
    uint32_t sw = vi.xres, sh = vi.yres, bpp = vi.bits_per_pixel;
    uint32_t stride = fi.line_length;
    uint32_t yoff = vi.yoffset;
    if ((bpp != 16 && bpp != 32) || sw == 0 || sh == 0 || sw > 640 || sh > 480) {
        const char *err = "ERR fmt\n";
        return write_all(cfd, err, strlen(err));
    }
    uint32_t dw = sw / (uint32_t)scale;
    uint32_t dh = sh / (uint32_t)scale;
    size_t px_bytes = bpp / 8;
    size_t out_len = (size_t)dw * (size_t)dh * px_bytes;
    if (out_len > sizeof(g_out_buf)) {
        const char *err = "ERR size\n";
        return write_all(cfd, err, strlen(err));
    }

    uint32_t nonblack = 0, zero_alpha = 0;
    if (bpp == 16) {
        uint16_t *dst = (uint16_t *)g_out_buf;
        for (uint32_t y = 0; y < dh; y++) {
            size_t row_off = (size_t)(y * (uint32_t)scale + yoff) * stride;
            if (row_off + (size_t)sw * 2 > g_fb_len) break;
            const uint16_t *src = (const uint16_t *)(g_fb_map + row_off);
            if (scale == 1) {
                memcpy(dst + (size_t)y * dw, src, (size_t)dw * 2);
            } else {
                uint16_t *dr = dst + (size_t)y * dw;
                for (uint32_t x = 0; x < dw; x++) dr[x] = src[x * (uint32_t)scale];
            }
        }
    } else {
        uint32_t *dst = (uint32_t *)g_out_buf;
        for (uint32_t y = 0; y < dh; y++) {
            size_t row_off = (size_t)(y * (uint32_t)scale + yoff) * stride;
            if (row_off + (size_t)sw * 4 > g_fb_len) break;
            const uint32_t *src = (const uint32_t *)(g_fb_map + row_off);
            uint32_t *dr = dst + (size_t)y * dw;
            for (uint32_t x = 0; x < dw; x++) {
                uint32_t p = src[x * (uint32_t)scale];
                dr[x] = p;
                if ((p & 0x00FFFFFFu) != 0) {
                    nonblack++;
                    if ((p >> 24) == 0) zero_alpha++;
                }
            }
        }
    }

    double za_pct = (nonblack > 0) ? (100.0 * (double)zero_alpha / (double)nonblack) : 0.0;
    char hdr[128];
    int hn = snprintf(hdr, sizeof hdr, "OK %u %u %u %zu %.2f\n", dw, dh, bpp, out_len, za_pct);
    if (write_all(cfd, hdr, (size_t)hn) != 0) return -1;
    return write_all(cfd, g_out_buf, out_len);
}

static void serve_client(int cfd) {
    int one = 1;
    setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    char line[256];
    while (!g_stop && read_line(cfd, line, sizeof line) >= 0) {
        if (!strncmp(line, "SNAP", 4)) {
            int sc = 1;
            if (line[4] == ' ') sc = atoi(line + 5);
            if (handle_snap(cfd, sc) != 0) break;
        } else if (!strncmp(line, "KEY ", 4)) {
            int dev = 1, code = 0, val = 0;
            if (sscanf(line + 4, "%d %d %d", &dev, &code, &val) == 3) {
                inject_key(dev, code, val);
                if (write_all(cfd, "OK\n", 3) != 0) break;
            } else if (write_all(cfd, "ERR args\n", 9) != 0) break;
        } else if (!strncmp(line, "PRESS ", 6)) {
            int dev = 1, code = 0, ms = 80;
            if (sscanf(line + 6, "%d %d %d", &dev, &code, &ms) >= 2) {
                inject_key(dev, code, 1);
                sleep_ms(ms);
                inject_key(dev, code, 0);
                if (write_all(cfd, "OK\n", 3) != 0) break;
            } else if (write_all(cfd, "ERR args\n", 9) != 0) break;
        } else if (!strcmp(line, "PING")) {
            if (write_all(cfd, "PONG\n", 5) != 0) break;
        } else if (!strcmp(line, "QUIT")) {
            break;
        } else if (line[0] != '\0') {
            if (write_all(cfd, "ERR unknown\n", 12) != 0) break;
        }
    }
}

int main(int argc, char **argv) {
    int port = 9896;
    if (argc >= 2) port = atoi(argv[1]);
    if (port <= 0 || port > 65535) port = 9896;

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    signal(SIGPIPE, SIG_IGN);
    open_hw();

    int sfd = socket(AF_INET6, SOCK_STREAM, 0);
    if (sfd < 0) return 1;
    int one = 1, zero = 0;
    setsockopt(sfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    setsockopt(sfd, IPPROTO_IPV6, IPV6_V6ONLY, &zero, sizeof zero);
    /* Security (B8): bind strictly to USB NCM gadget interface (default usb0) so
     * evdev injection & framebuffer capture are never reachable over Wi-Fi. */
    const char *ifname = (argc >= 3 && argv[2][0]) ? argv[2] : "usb0";
    if (setsockopt(sfd, SOL_SOCKET, SO_BINDTODEVICE, ifname, (socklen_t)(strlen(ifname) + 1)) != 0) {
        perror("SO_BINDTODEVICE(usb0)");
        close(sfd);
        return 1;
    }

    struct sockaddr_in6 addr;
    memset(&addr, 0, sizeof addr);
    addr.sin6_family = AF_INET6;
    addr.sin6_addr = in6addr_any;
    addr.sin6_port = htons((uint16_t)port);
    if (bind(sfd, (struct sockaddr *)&addr, sizeof addr) != 0) {
        perror("bind");
        return 1;
    }
    if (listen(sfd, 4) != 0) {
        perror("listen");
        return 1;
    }
    while (!g_stop) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        serve_client(cfd);
        close(cfd);
    }
    close(sfd);
    if (g_fb_map) munmap(g_fb_map, g_fb_len);
    if (g_fb_fd >= 0) close(g_fb_fd);
    if (g_ev_fd[0] >= 0) close(g_ev_fd[0]);
    if (g_ev_fd[1] >= 0) close(g_ev_fd[1]);
    return 0;
}
