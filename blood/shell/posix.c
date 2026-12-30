#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <unistd.h>

int32_t kc_shell_group(int32_t leader, int32_t signal_number) {
    if (leader <= 1) return -EINVAL;
    if (kill(-leader, signal_number) == 0) return 1;
    if (signal_number == 0 && errno == EPERM) return 1;
    return errno == ESRCH ? 0 : -errno;
}
