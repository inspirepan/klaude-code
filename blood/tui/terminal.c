// POSIX terminal access. Input decoding and all display state live in Blood.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <stdbool.h>
#include <string.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <sys/select.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

static struct termios saved;
static bool enabled, registered;

void kc_tui_leave(void) {
    if (!enabled) return;
    // Flush outstanding terminal replies before returning to canonical input.
    while (tcsetattr(STDIN_FILENO, TCSAFLUSH, &saved) < 0 && errno == EINTR) {}
    enabled = false;
}

bool kc_tui_enter(void) {
    if (enabled || !isatty(STDOUT_FILENO) || !isatty(STDIN_FILENO)) return false;
    // An interrupted editor may leave its own raw mode on the terminal.
    if (!registered && tcgetattr(STDIN_FILENO, &saved)) return false;
    if (!registered && atexit(kc_tui_leave)) return false;
    registered = true;
    struct termios mode = saved;
    mode.c_iflag &= ~(BRKINT | ICRNL | INLCR | IGNCR | INPCK | ISTRIP | IXON);
    mode.c_lflag &= ~(ECHO | ICANON | IEXTEN | ISIG);
    mode.c_cflag |= CS8;
    mode.c_cc[VMIN] = 1;
    mode.c_cc[VTIME] = 0;
    enabled = tcsetattr(STDIN_FILENO, TCSANOW, &mode) == 0;
    return enabled;
}

int32_t kc_tui_read(uint8_t *buf, size_t capacity, int32_t timeout_ms) {
    // On macOS, poll reports POLLNVAL for /dev/tty even when stdin is valid.
    fd_set input;
    FD_ZERO(&input);
    FD_SET(STDIN_FILENO, &input);
    struct timeval timeout = {.tv_sec = timeout_ms / 1000, .tv_usec = (timeout_ms % 1000) * 1000};
    int ready = select(STDIN_FILENO + 1, &input, NULL, NULL, timeout_ms < 0 ? NULL : &timeout);
    if (ready <= 0) return ready == 0 || errno == EINTR ? 0 : -1;
    ssize_t n = read(STDIN_FILENO, buf, capacity);
    if (n < 0 && (errno == EINTR || errno == EAGAIN)) return 0;
    return n > 0 ? (int32_t)n : -1;
}

uint64_t kc_tui_size(void) {
    struct winsize ws;
    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) < 0 || !ws.ws_col || !ws.ws_row)
        return (80u << 16) | 24u;
    return ((uint64_t)ws.ws_col << 16) | ws.ws_row;
}

uint64_t kc_tui_millis(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

// The terminal token must not be inherited by tools or editors.
int32_t kc_tui_take_token(uint8_t *out, size_t cap) {
    const char *value = getenv("OSC7577_TOKEN");
    if (!value) return 0;
    size_t len = strlen(value);
    if (len > cap) len = 0;
    memcpy(out, value, len);
    return unsetenv("OSC7577_TOKEN") == 0 ? (int32_t)len : -1;
}
