// Only process and descriptor operations live here. Blood owns all MCP state.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

// Each field has a trailing NUL. Empty arguments must survive the round trip.
static char **mcp_vector(const uint8_t *data, size_t len) {
    if (len && data[len - 1]) return NULL;
    size_t count = 0;
    for (size_t i = 0; i < len; i++) count += data[i] == 0;
    char **items = calloc(count + 1, sizeof(*items));
    if (!items) return NULL;
    for (size_t i = 0, j = 0; i < len; i++) {
        if (!i || !data[i - 1]) items[j++] = (char *)(data + i);
    }
    return items;
}

static int mcp_descriptors(int fds[2], int parent) {
    if (fcntl(fds[0], F_SETFD, FD_CLOEXEC) < 0 || fcntl(fds[1], F_SETFD, FD_CLOEXEC) < 0 ||
        fcntl(fds[parent], F_SETFL, O_NONBLOCK) < 0) return errno;
    return 0;
}

int32_t kc_mcp_spawn(const uint8_t *args, size_t args_len, const uint8_t *env, size_t env_len,
                     const uint8_t *cwd, size_t cwd_len, int32_t *writer, int32_t *reader) {
    if (!args_len || args[0] != '/' || !cwd_len || cwd[0] != '/' || cwd[cwd_len - 1]) return -EINVAL;
    char **argv = mcp_vector(args, args_len);
    char **envp = mcp_vector(env, env_len);
    pid_t pid = -1;
    int in[2] = {-1, -1}, out[2] = {-1, -1};
    int error = ENOMEM;
    if (!argv || !envp) goto done;
    // A local socket pair allows per-write SIGPIPE suppression on the child's stdin.
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, in) < 0 || pipe(out) < 0) {
        error = errno;
        goto done;
    }
    error = mcp_descriptors(in, 1);
    if (!error) error = mcp_descriptors(out, 0);
#ifdef SO_NOSIGPIPE
    int enabled = 1;
    if (!error && setsockopt(in[1], SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0) error = errno;
#endif
    if (error) goto done;

    posix_spawn_file_actions_t files;
    posix_spawnattr_t attr;
    error = posix_spawnattr_init(&attr);
    if (error) goto done;
    error = posix_spawn_file_actions_init(&files);
    if (error) goto destroy_attr;
    short flags = POSIX_SPAWN_SETPGROUP;
#ifdef POSIX_SPAWN_CLOEXEC_DEFAULT
    flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
    error = posix_spawnattr_setflags(&attr, flags);
    if (!error) error = posix_spawnattr_setpgroup(&attr, 0);
    if (!error) error = posix_spawn_file_actions_adddup2(&files, in[0], STDIN_FILENO);
    if (!error) error = posix_spawn_file_actions_adddup2(&files, out[1], STDOUT_FILENO);
    if (!error) error = posix_spawn_file_actions_addopen(&files, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
#ifndef POSIX_SPAWN_CLOEXEC_DEFAULT
    if (!error) error = posix_spawn_file_actions_addclosefrom_np(&files, 3);
#endif
#if defined(__APPLE__) && __ENVIRONMENT_MAC_OS_X_VERSION_MIN_REQUIRED__ >= 260000
    if (!error) error = posix_spawn_file_actions_addchdir(&files, (const char *)cwd);
#else
    if (!error) error = posix_spawn_file_actions_addchdir_np(&files, (const char *)cwd);
#endif
    if (!error) error = posix_spawn(&pid, argv[0], &files, &attr, argv, envp);
    posix_spawn_file_actions_destroy(&files);
destroy_attr:
    posix_spawnattr_destroy(&attr);
done:
    free(argv);
    free(envp);
    if (in[0] >= 0) close(in[0]);
    if (out[1] >= 0) close(out[1]);
    if (error) {
        if (in[1] >= 0) close(in[1]);
        if (out[0] >= 0) close(out[0]);
        return -error;
    }
    *writer = in[1];
    *reader = out[0];
    return pid;
}

// Zero means try again. A negative count means EOF or a permanent error.
static int64_t mcp_io(ssize_t n) {
    if (n > 0) return n;
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) return 0;
    return -1;
}

int64_t kc_mcp_read(int32_t fd, uint8_t *buf, size_t len) {
    return mcp_io(read(fd, buf, len));
}

int64_t kc_mcp_write(int32_t fd, const uint8_t *bytes, size_t len) {
#ifdef MSG_NOSIGNAL
    return mcp_io(send(fd, bytes, len, MSG_NOSIGNAL));
#else
    return mcp_io(send(fd, bytes, len, 0));
#endif
}

void kc_mcp_close(int32_t fd) {
    if (fd >= 0) close(fd);
}

void kc_mcp_signal(int32_t pid, int32_t sig) {
    if (pid > 1) kill(-pid, sig);
}

// Only explicit session shutdown uses a nonzero timeout.
int32_t kc_mcp_reap(int32_t pid, int32_t timeout_ms) {
    if (pid <= 1) return 1;
    for (;;) {
        int rc = waitpid(pid, NULL, timeout_ms < 0 ? 0 : WNOHANG);
        if (rc == pid) {
            kill(-pid, SIGKILL);
            return 1;
        }
        if (rc < 0 && errno != EINTR) return 1;
        if (!timeout_ms) return 0;
        if (rc == 0) {
            struct timespec delay = {.tv_nsec = 5000000};
            nanosleep(&delay, NULL);
            timeout_ms = timeout_ms > 5 ? timeout_ms - 5 : 0;
        }
    }
}
