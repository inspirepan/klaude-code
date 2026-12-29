#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <unistd.h>

// Only called by the worker that owns the freshly spawned process group.
int32_t kc_shell_group(int32_t leader, int32_t signal_number) {
    if (leader <= 1) return -EINVAL;
    if (kill(-leader, signal_number) == 0) return 1;
    // A group can briefly report EPERM during exit on Darwin. Keep polling it.
    if (signal_number == 0 && errno == EPERM) return 1;
    return errno == ESRCH ? 0 : -errno;
}
