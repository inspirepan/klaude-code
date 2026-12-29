#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

// Retain both output pipes outside Bash's group until the test releases them.
int main(void) {
    int ready[2];
    if (pipe(ready) < 0) return 1;
    pid_t child = fork();
    if (child < 0) return 2;
    if (child != 0) {
        char signal;
        close(ready[1]);
        return read(ready[0], &signal, 1) == 1 ? 0 : 3;
    }
    close(ready[0]);
    if (setsid() < 0) _exit(4);
    int fd = open("escaped.pid", O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (fd < 0 || dprintf(fd, "%ld\n", (long)getpid()) < 0) _exit(5);
    close(fd);
    if (write(STDOUT_FILENO, "escaped-ready\n", 14) != 14) _exit(6);
    if (write(ready[1], "1", 1) != 1) _exit(7);
    close(ready[1]);
    struct timespec delay = {.tv_nsec = 10000000};
    for (int i = 0; i < 500; ++i) {
        if (access("release", F_OK) == 0) _exit(0);
        if (errno != ENOENT) _exit(8);
        nanosleep(&delay, NULL);
    }
    _exit(9);
}
