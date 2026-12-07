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
#define MAX_UNCORE_DOMAINS 256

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

/*
 * One entry per discovered (package, die) pair, densely stored. The raw sysfs IDs are only kept for the labels and
 * must never be used as array indices: depending on the kernel (e.g. Linux 6.12 derives die_id from the APIC ID
 * without removing the package bits) die_id is not package local and package 4 with four dies can expose die_id 16.
 */
struct uncore_domain {
    int package_id;
    int die_id;
    int cpu; // first cpu found in that domain, used to read the MSR
    char label[48];
};
static struct uncore_domain uncore_domains[MAX_UNCORE_DOMAINS];
static int total_uncore_domains = 0;

static void add_uncore_domain(int package_id, int die_id, int cpu) {
    for (int d = 0; d < total_uncore_domains; d++) {
        if (uncore_domains[d].package_id == package_id && uncore_domains[d].die_id == die_id) return;
    }
    if (total_uncore_domains >= MAX_UNCORE_DOMAINS) {
        fprintf(stderr, "More than %d uncore domains (package/die pairs) found. Not supported.\n", MAX_UNCORE_DOMAINS);
        exit(127);
    }
    uncore_domains[total_uncore_domains].package_id = package_id;
    uncore_domains[total_uncore_domains].die_id = die_id;
    uncore_domains[total_uncore_domains].cpu = cpu;
    total_uncore_domains++;
}

static void build_uncore_labels(void) {
    // Same scheme as cpu.frequency.perf.component: only add the die if any package has more than one.
    // Decided by counting domains per package and not by die_id > 0, as raw die IDs need not start at 0 per package
    bool multi_die = false;
    for (int a = 0; a < total_uncore_domains && !multi_die; a++) {
        for (int b = a + 1; b < total_uncore_domains; b++) {
            if (uncore_domains[a].package_id == uncore_domains[b].package_id) {
                multi_die = true;
                break;
            }
        }
    }
    for (int d = 0; d < total_uncore_domains; d++) {
        if (multi_die) {
            snprintf(uncore_domains[d].label, sizeof(uncore_domains[d].label), "Uncore_Package_%d_Die_%d", uncore_domains[d].package_id, uncore_domains[d].die_id);
        } else {
            snprintf(uncore_domains[d].label, sizeof(uncore_domains[d].label), "Uncore_Package_%d", uncore_domains[d].package_id);
        }
    }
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

        add_uncore_domain(id, die, i);
    }

    if (uncore_flag) build_uncore_labels();

    if (total_cores == 0) {
        fprintf(stderr, "No CPU cores detected\n");
        exit(1);
    }

}

static int test_uncore_msr(void) {
    for (int d = 0; d < total_uncore_domains; d++) {
        int fd = open_msr(uncore_domains[d].cpu);
        long long ratio = read_msr(fd, MSR_UNCORE_PERF_STATUS) & UNCORE_RATIO_MASK;
        close(fd);

        if (ratio == 0) {
            fprintf(stderr, "MSR_UNCORE_PERF_STATUS (0x%x) returned ratio 0 on package %d die %d. Uncore frequency via MSR is not supported on this CPU. Disable uncore reporting.\n", MSR_UNCORE_PERF_STATUS, uncore_domains[d].package_id, uncore_domains[d].die_id);
            return -1;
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
    int uncore_fd[MAX_UNCORE_DOMAINS];

    for (int d = 0; d < total_uncore_domains; d++) {
        uncore_fd[d] = open_msr(uncore_domains[d].cpu);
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

        for (int d = 0; d < total_uncore_domains; d++) {
            uint64_t ratio = read_msr(uncore_fd[d], MSR_UNCORE_PERF_STATUS) & UNCORE_RATIO_MASK;

            struct timeval now;
            get_time(&now);

            printf("%llu %llu %s\n",
                   (unsigned long long)now.tv_sec * 1000000ULL + (unsigned long long)now.tv_usec,
                   (unsigned long long)(ratio * UNCORE_RATIO_HZ),
                   uncore_domains[d].label);
        }
        fflush(stdout); // write the complete sample in one write() call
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

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));

    detect_cores();

    if (test_flag) {
        return test_msr();
    }

    measure_freq();
    return 0;
}