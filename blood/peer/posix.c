// Only POSIX calls and the C ABI live here. Blood owns connections and frames.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <spawn.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

uint32_t kc_peer_uid(void) { return getuid(); }

static int peer_path(char *out, size_t size, const uint8_t *path, size_t len) {
    if (len >= size) return ENAMETOOLONG;
    if (!len || memchr(path, 0, len)) return EINVAL;
    memcpy(out, path, len);
    out[len] = 0;
    return 0;
}

static int peer_close_error(int fd) {
    int error = errno;
    close(fd);
    return -error;
}

static int peer_nonblocking(int fd) {
    if (fd < 0) return -errno;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0) return peer_close_error(fd);
#ifdef SO_NOSIGPIPE
    int enabled = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0) return peer_close_error(fd);
#endif
    return fd;
}

static int peer_socket(struct sockaddr_un *addr, const uint8_t *path, size_t len) {
    memset(addr, 0, sizeof(*addr));
    addr->sun_family = AF_UNIX;
#ifdef __APPLE__
    addr->sun_len = sizeof(*addr);
#endif
    int error = peer_path(addr->sun_path, sizeof(addr->sun_path), path, len);
    if (error) return -error;
    return peer_nonblocking(socket(AF_UNIX, SOCK_STREAM, 0));
}

int32_t kc_peer_listen(const uint8_t *path, size_t len) {
    struct sockaddr_un addr;
    int fd = peer_socket(&addr, path, len);
    if (fd < 0) return fd;
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) return peer_close_error(fd);
    if (chmod(addr.sun_path, 0600) < 0 || listen(fd, SOMAXCONN) < 0) {
        int error = errno;
        close(fd);
        unlink(addr.sun_path);
        return -error;
    }
    return fd;
}

int32_t kc_peer_connect(const uint8_t *path, size_t len) {
    struct sockaddr_un addr;
    int fd = peer_socket(&addr, path, len);
    if (fd < 0) return fd;
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 && errno != EINPROGRESS) {
        return peer_close_error(fd);
    }
    return fd;
}

int32_t kc_peer_accept(int32_t listener) {
    return peer_nonblocking(accept(listener, NULL, NULL));
}

// Zero means retry on readiness. EOF and errors are negative.
static int64_t peer_transfer(ssize_t count) {
    if (count > 0) return count;
    if (!count) return -EPIPE;
    if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return 0;
    return -errno;
}

int64_t kc_peer_read(int32_t fd, uint8_t *buf, size_t len) {
    return peer_transfer(recv(fd, buf, len, 0));
}

int64_t kc_peer_write(int32_t fd, const uint8_t *buf, size_t len) {
#ifdef MSG_NOSIGNAL
    return peer_transfer(send(fd, buf, len, MSG_NOSIGNAL));
#else
    return peer_transfer(send(fd, buf, len, 0));
#endif
}

void kc_peer_wait(const int32_t *readers, size_t nr, const int32_t *writers, size_t nw, int32_t timeout_ms) {
    struct pollfd local[16];
    size_t count = nr + nw;
    struct pollfd *items = count <= 16 ? local : calloc(count, sizeof(*items));
    if (!items) return;
    for (size_t i = 0; i < nr; i++) items[i] = (struct pollfd){.fd = readers[i], .events = POLLIN};
    for (size_t i = 0; i < nw; i++) items[nr + i] = (struct pollfd){.fd = writers[i], .events = POLLOUT};
    int ready = poll(items, (nfds_t)count, timeout_ms);
    // macOS cannot poll /dev/tty. Wait for peers without spinning until the next input check.
    if (ready == 1 && nr && items[0].fd == STDIN_FILENO && (items[0].revents & POLLNVAL)) {
        (void)poll(items + 1, (nfds_t)(count - 1), timeout_ms < 10 ? timeout_ms : 10);
    }
    if (items != local) free(items);
}

void kc_peer_close(int32_t fd) {
    if (fd >= 0) close(fd);
}

int32_t kc_peer_exited(int64_t pid) {
    if (pid <= 0 || pid > INT32_MAX) return 1;
    pid_t result;
    do {
        result = waitpid((pid_t)pid, NULL, WNOHANG);
    } while (result < 0 && errno == EINTR);
    return result != 0;
}

int64_t kc_peer_spawn(const uint8_t *exe, size_t exe_len, const uint8_t *input, size_t input_len,
                      const uint8_t *log, size_t log_len, const uint8_t *cwd, size_t cwd_len) {
    char binary[PATH_MAX], payload[PATH_MAX], output[PATH_MAX], directory[PATH_MAX];
    int error = peer_path(binary, sizeof(binary), exe, exe_len);
    if (!error) error = peer_path(payload, sizeof(payload), input, input_len);
    if (!error) error = peer_path(output, sizeof(output), log, log_len);
    if (!error) error = peer_path(directory, sizeof(directory), cwd, cwd_len);
    if (error) return -error;

    size_t count = 0;
    while (environ[count]) count++;
    char **env = calloc(count + 1, sizeof(*env));
    if (!env) return -ENOMEM;
    for (size_t i = 0, j = 0; i < count; i++) {
        if (strncmp(environ[i], "OSC7577_TOKEN=", sizeof("OSC7577_TOKEN=") - 1)) env[j++] = environ[i];
    }

    pid_t pid = -1;
    char *args[] = {binary, "__worker", payload, NULL};
    posix_spawnattr_t attr;
    posix_spawn_file_actions_t files;
    error = posix_spawnattr_init(&attr);
    if (error) goto done;
    error = posix_spawn_file_actions_init(&files);
    if (error) goto destroy_attr;
    short flags = POSIX_SPAWN_SETSID;
#ifdef POSIX_SPAWN_CLOEXEC_DEFAULT
    flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#else
    error = posix_spawn_file_actions_addclosefrom_np(&files, 3);
#endif
    if (!error) error = posix_spawnattr_setflags(&attr, flags);
    if (!error) error = posix_spawn_file_actions_addopen(&files, 0, "/dev/null", O_RDONLY, 0);
    if (!error) error = posix_spawn_file_actions_addopen(&files, 1, output, O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (!error) error = posix_spawn_file_actions_adddup2(&files, 1, 2);
#if defined(__APPLE__) && __ENVIRONMENT_MAC_OS_X_VERSION_MIN_REQUIRED__ >= 260000
    if (!error) error = posix_spawn_file_actions_addchdir(&files, directory);
#else
    if (!error) error = posix_spawn_file_actions_addchdir_np(&files, directory);
#endif
    if (!error) error = posix_spawn(&pid, binary, &files, &attr, args, env);
    posix_spawn_file_actions_destroy(&files);
destroy_attr:
    posix_spawnattr_destroy(&attr);
done:
    free(env);
    return error ? -error : (int64_t)pid;
}
