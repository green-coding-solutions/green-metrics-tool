#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <fcntl.h>
#include <unistd.h>
#include <stdlib.h>
#include <sys/sysinfo.h>
#include <sys/time.h>
#include <limits.h>
#include <stdbool.h>
#include <errno.h>
#include "gmt-lib.h"

/*
 * Reports per core frequency via APERF/MPERF (averaged over the sampling interval)
 * and, with -u, the uncore frequency per uncore domain (package, or die on multi die packages)
 * via MSR_UNCORE_PERF_STATUS (0x621).
 * The uncore value is an instantaneous snapshot and Intel only (Haswell and newer).
 */

#define MAX_CPUS 1024
#define MAX_PACKAGES 16
#define MAX_DIES 16

#define MSR_APERF 0xE8
#define MSR_MPERF 0xE7
#define MSR_UNCORE_PERF_STATUS 0x621
#define UNCORE_RATIO_MASK 0x7F
#define UNCORE_RATIO_HZ 100000000ULL

static unsigned int msleep_time = 1000;
static double base_ghz = 2.4;
static bool uncore_flag = false;

static int total_cores = 0;
static int *cpu_map = NULL;

// (package id, die id) -> first cpu in that uncore domain, -1 if none. die_id is relative to the package.
static int uncore_map[MAX_PACKAGES][MAX_DIES];
static bool multi_die = false;

static void uncore_label(char *buf, size_t len, int package, int die) {
    // Same scheme as cpu.frequency.perf.component: only add the die if any package has more than one
    if (multi_die) snprintf(buf, len, "Uncore_Package_%d_Die_%d", package, die);
    else snprintf(buf, len, "Uncore_Package_%d", package);
}

static int open_msr(int core) {
    char path[PATH_MAX];
    snprintf(path, PATH_MAX, "/dev/cpu/%d/msr", core);

    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        if (errno == ENXIO) {
            fprintf(stderr, "No CPU %d\n", core);
            exit(2);
        } else if (errno == EIO) {
            fprintf(stderr, "CPU %d no MSR support\n", core);
            exit(3);
        } else {
            perror("open msr");
            exit(127);
        }
    }
    return fd;
}

static long long read_msr(int fd, unsigned int which) {
    long long data;
    if (pread(fd, &data, sizeof(data), which) != sizeof(data)) {
        perror("msr read");
        exit(127);
    }
    return data;
}

static void detect_cores(void) {
    cpu_map = malloc(sizeof(int) * MAX_CPUS);

    int id, die;
    char path[PATH_MAX];

    for (int p = 0; p < MAX_PACKAGES; p++) for (int d = 0; d < MAX_DIES; d++) uncore_map[p][d] = -1;

    for (int i = 0; i < MAX_CPUS; i++) {
        snprintf(path, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/core_id", i);

        FILE *f = fopen(path, "r");
        if (!f) continue; // CPU offline / non-contiguous numbering

        if (fscanf(f, "%d", &id) != 1) {
            fclose(f);
            fprintf(stderr, "Could not read cpu topology %s. Was expecting integer, found no match in file.\n", path);
            exit(127);
        }
        fclose(f);

        cpu_map[total_cores++] = i;

        if (!uncore_flag) continue;

        snprintf(path, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/physical_package_id", i);
        f = fopen(path, "r");
        if (!f || fscanf(f, "%d", &id) != 1) {
            if (f) fclose(f);
            fprintf(stderr, "Could not read package id from %s\n", path);
            exit(127);
        }
        fclose(f);

        if (id < 0 || id >= MAX_PACKAGES) {
            fprintf(stderr, "Package ID %d exceeds maximum supported packages (%d)\n", id, MAX_PACKAGES);
            exit(127);
        }

        // die_id exists since Linux 5.3. Older kernels do not know dies, so treat the package as a single die
        die = 0;
        snprintf(path, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/die_id", i);
        f = fopen(path, "r");
        if (f) {
            if (fscanf(f, "%d", &die) != 1) {
                fclose(f);
                fprintf(stderr, "Could not read die id from %s\n", path);
                exit(127);
            }
            fclose(f);
        }
        if (die < 0 || die >= MAX_DIES) {
            fprintf(stderr, "Die ID %d exceeds maximum supported dies per package (%d)\n", die, MAX_DIES);
            exit(127);
        }
        if (die > 0) multi_die = true;

        if (uncore_map[id][die] == -1) {
            uncore_map[id][die] = i;
        }
    }

    if (total_cores == 0) {
        fprintf(stderr, "No CPU cores detected\n");
        exit(1);
    }

}

static int test_uncore_msr(void) {
    for (int p = 0; p < MAX_PACKAGES; p++) {
        for (int d = 0; d < MAX_DIES; d++) {
            if (uncore_map[p][d] == -1) continue;

            int fd = open_msr(uncore_map[p][d]);
            long long ratio = read_msr(fd, MSR_UNCORE_PERF_STATUS) & UNCORE_RATIO_MASK;
            close(fd);

            if (ratio == 0) {
                fprintf(stderr, "MSR_UNCORE_PERF_STATUS (0x%x) returned ratio 0 on package %d die %d. Uncore frequency via MSR is not supported on this CPU. Disable uncore reporting.\n", MSR_UNCORE_PERF_STATUS, p, d);
                return -1;
            }
        }
    }
    return 0;
}

static int test_msr(void) {
    int fd = open_msr(0);

    long long a1 = read_msr(fd, MSR_APERF);
    long long m1 = read_msr(fd, MSR_MPERF);

    usleep(10000);

    long long a2 = read_msr(fd, MSR_APERF);
    long long m2 = read_msr(fd, MSR_MPERF);

    close(fd);

    if ((a2 == a1) || (m2 == m1)) {
        fprintf(stderr, "MSR test failed (no counter progression)\n");
        return -1;
    }

    if (uncore_flag) {
        return test_uncore_msr();
    }

    return 0;
}

static void measure_freq(void) {
    int fd[total_cores];
    int uncore_fd[MAX_PACKAGES][MAX_DIES];
    char uncore_labels[MAX_PACKAGES][MAX_DIES][48];

    for (int p = 0; p < MAX_PACKAGES; p++) {
        for (int d = 0; d < MAX_DIES; d++) {
            uncore_fd[p][d] = (uncore_map[p][d] == -1) ? -1 : open_msr(uncore_map[p][d]);
            uncore_label(uncore_labels[p][d], sizeof(uncore_labels[p][d]), p, d);
        }
    }

    uint64_t last_aperf[MAX_CPUS];
    uint64_t last_mperf[MAX_CPUS];

    for (int i = 0; i < total_cores; i++) {
        fd[i] = open_msr(cpu_map[i]);

        last_aperf[i] = read_msr(fd[i], MSR_APERF);
        last_mperf[i] = read_msr(fd[i], MSR_MPERF);
    }

    while (1) {
        usleep(msleep_time * 1000);

        for (int i = 0; i < total_cores; i++) {
            uint64_t a = read_msr(fd[i], MSR_APERF);
            uint64_t m = read_msr(fd[i], MSR_MPERF);

            uint64_t da = a - last_aperf[i];
            uint64_t dm = m - last_mperf[i];

            last_aperf[i] = a;
            last_mperf[i] = m;

            double ratio = (dm != 0) ? (double)da / (double)dm : 0.0;
            double freq_hz = base_ghz * ratio * 1e9;

            struct timeval now;
            get_time(&now);

            uint64_t ts =
                (uint64_t)now.tv_sec * 1000000ULL +
                (uint64_t)now.tv_usec;

            printf("%llu %.0f Core_%d\n",
                   (unsigned long long)ts,
                   freq_hz,
                   cpu_map[i]);
        }

        for (int p = 0; p < MAX_PACKAGES; p++) {
            for (int d = 0; d < MAX_DIES; d++) {
                if (uncore_fd[p][d] == -1) continue;

                uint64_t ratio = read_msr(uncore_fd[p][d], MSR_UNCORE_PERF_STATUS) & UNCORE_RATIO_MASK;

                struct timeval now;
                get_time(&now);

                printf("%llu %llu %s\n",
                       (unsigned long long)now.tv_sec * 1000000ULL + (unsigned long long)now.tv_usec,
                       (unsigned long long)(ratio * UNCORE_RATIO_HZ),
                       uncore_labels[p][d]);
            }
        }
    }
}

int main(int argc, char **argv) {
    int c;
    bool test_flag = false;

    while ((c = getopt(argc, argv, "hi:f:cu")) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-h] [-i msleep] [-f base_ghz] [-u] [-c]\n", argv[0]);
            printf("\t-u      : additionally report the uncore frequency per package / die (Intel only)\n");
            exit(0);

        case 'u':
            uncore_flag = true;
            break;

        case 'i':
            msleep_time = parse_int(optarg);
            break;

        case 'f':
            base_ghz = parse_double(optarg);
            break;

        case 'c':
            test_flag = true;
            break;

        default:
            fprintf(stderr, "Unknown option %c\n", c);
            exit(-1);
        }
    }

    setvbuf(stdout, NULL, _IONBF, 0);

    detect_cores();

    if (test_flag) {
        return test_msr();
    }

    measure_freq();
    return 0;
}