#include "gmt-lib.h"

#include <stdio.h>
#include <stdlib.h>
#include <ctype.h>
#include <errno.h>
#include <unistd.h>
#include <limits.h>
#include <time.h>
#include <math.h>
#include <stdbool.h>
#include <sys/time.h>

// Classifies a block device so callers only count I/O that lands on an actual (whole) disk.
// - /sys/dev/block missing: sysfs is not mounted / accessible -> hard error, as we would silently report 0 otherwise
// - /sys/dev/block/M:m missing: hidden disk (e.g. NVMe native multipath per-path device nvmeXcYnZ).
//   device_add_disk() only assigns a devt when GENHD_FL_HIDDEN is clear, so no link is created for hidden disks.
//   Their I/O is remapped from the visible device, so counting them would account the same bytes twice.
// - 'partition' attribute present: partition. I/O is already accounted on the parent disk
// - 'hidden' attribute present and 1: hidden disk. Safety net in case a kernel ever registers hidden disks
// - otherwise: whole disk. Older kernels have no 'hidden' attribute, so a missing attribute means "not hidden"
block_dev_type_t get_block_device_type_sysfs(unsigned int major_number, unsigned int minor_number) {
    char path[PATH_MAX];

    if (access("/sys/dev/block", F_OK) != 0) {
        fprintf(stderr, "Error - /sys/dev/block is not accessible. Is sysfs mounted? Errno: %d\n", errno);
        exit(1);
    }

    snprintf(path, sizeof(path), "/sys/dev/block/%u:%u", major_number, minor_number);
    if (access(path, F_OK) != 0) {
        return BLOCK_DEV_HIDDEN;
    }

    snprintf(path, sizeof(path), "/sys/dev/block/%u:%u/partition", major_number, minor_number);
    if (access(path, F_OK) == 0) {
        return BLOCK_DEV_PARTITION;
    }

    snprintf(path, sizeof(path), "/sys/dev/block/%u:%u/hidden", major_number, minor_number);
    FILE *fd = fopen(path, "r");
    if (fd != NULL) {
        int hidden = 0;
        int matched = fscanf(fd, "%d", &hidden);
        fclose(fd);
        if (matched == 1 && hidden == 1) {
            return BLOCK_DEV_HIDDEN;
        }
    }

    return BLOCK_DEV_DISK;
}

int check_path(const char* path) {
    FILE* fd = fopen(path, "r");

    if (fd == NULL) {
        fprintf(stderr, "Couldn't open %s\n", path);
        exit(1);
    }
    fclose(fd);
    return 0;
}

unsigned int parse_int(char *argument) {
    unsigned long number = 0;
    char *endptr;
    const char *first_char = argument;

    while (isspace((unsigned char)*first_char)) first_char++;
    if (*first_char == '-') { // strtoul silently wraps negative numbers around, e.g. -1 becomes UINT_MAX
        fprintf(stderr, "Error: Could not parse argument '%s' - Number must not be negative\n", argument);
        exit(1);
    }

    errno = 0;  // Reset errno before the call
    number = strtoul(argument, &endptr, 10);

    if (endptr == argument) {
        fprintf(stderr, "Error: Could not parse argument '%s' - No digits were found\n", argument);
        exit(1);
    } else if (*endptr != '\0') {
        fprintf(stderr, "Error: Could not parse argument '%s' - Invalid characters after number\n", argument);
        exit(1);
    } else if (errno == ERANGE || number > UINT_MAX) { // unsigned long is 64 bit on most platforms, so check the unsigned int range too
        fprintf(stderr, "Error: Could not parse argument '%s' - Number out of range\n", argument);
        exit(1);
    }

    return (unsigned int) number;
}

double parse_double(char *argument) {
    double number = 0.0;
    char *endptr;

    errno = 0;
    number = strtod(argument, &endptr);

    if (errno == ERANGE && (number == HUGE_VAL || number == -HUGE_VAL)) {
        fprintf(stderr, "Error: Could not parse float argument - out of range\n");
        exit(1);
    } else if (errno != 0 && number == 0.0) {
        fprintf(stderr, "Error: Could not parse float argument - invalid number\n");
        exit(1);
    } else if (endptr == argument) {
        fprintf(stderr, "Error: Could not parse float argument - no digits found\n");
        exit(1);
    } else if (*endptr != '\0') {
        fprintf(stderr, "Error: Could not parse float argument - invalid trailing characters\n");
        exit(1);
    }

    return number;
}

// Minimum allowed sampling interval, derived from the kernel's clock tick rate.
// /proc/stat counters are only updated once per tick (USER_HZ, typically 100Hz
// on Linux == 10ms per tick). Sampling faster than this can result in two reads
// landing within the same tick, producing a zero delta and a division by zero
// (SIGFPE) in providers that compute a ratio from consecutive /proc/stat reads.
unsigned int get_min_sleep_time_ms(void) {
    long ticks_per_sec = sysconf(_SC_CLK_TCK);
    if (ticks_per_sec <= 0) {
        fprintf(stderr, "Error - could not determine kernel clock tick rate via sysconf(_SC_CLK_TCK)\n");
        exit(1);
    }
    // ms per tick, rounded up so we never accept an interval that could
    // legitimately produce a zero-delta read
    return (unsigned int)((1000 + ticks_per_sec - 1) / ticks_per_sec);
}

// Rejects sampling intervals faster than the kernel updates /proc/stat.
// Otherwise two consecutive reads can land in the same tick, producing a
// zero total delta and a division-by-zero (SIGFPE) further down the line.
void validate_min_sleep_time(unsigned int msleep_time, unsigned int min_msleep_time_ms) {
    if (msleep_time < min_msleep_time_ms) {
        fprintf(stderr,
            "Error - requested sampling interval (%u ms) is below the kernel's "
            "clock tick period (%u ms). /proc/stat is only updated once per tick, "
            "so sampling faster than this can produce a zero-delta read and crash "
            "with a division by zero. Use -i %u or higher.\n",
            msleep_time, min_msleep_time_ms, min_msleep_time_ms);
        exit(1);
    }
}

// All metric providers timestamp with CLOCK_REALTIME, the same clock that Python's time.time() / time.time_ns()
// uses for phases and notes in the ScenarioRunner. GMT relies on both being in sync. Do not switch this to a
// monotonic clock + offset: CLOCK_MONOTONIC_RAW drifts away from CLOCK_REALTIME by the kernel's NTP frequency
// correction, and CLOCK_MONOTONIC / CLOCK_BOOTTIME diverge when the clock is set.
// If the clock is set backwards during a run, timestamps become non-monotonic and the run fails in
// BaseMetricProvider._check_monotonic() - which is wanted as the phase timestamps would be broken too.
void get_time(struct timeval *now) {
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) {
        perror("clock_gettime CLOCK_REALTIME");
        exit(EXIT_FAILURE);
    }

    now->tv_sec = ts.tv_sec;
    now->tv_usec = ts.tv_nsec / 1000; // microseconds precision
}
