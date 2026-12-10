#include <stdio.h>
#include <stdlib.h>
#include <sys/types.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <errno.h>
#include <inttypes.h>
#include <unistd.h>
#include <math.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <time.h>
#include <limits.h>
#include <stdbool.h>
#include "gmt-lib.h"

// Package scoped register. Unlike the per-core IA32_THERM_STATUS (0x19C) it reflects all cores of the package:
// - Bit 0: Pkg Thermal Status - PROCHOT# of the package is currently active
// - Bit 10: Pkg Power Limitation Status - the package power limit is currently forcing one or more cores below the OS-requested P-state
// Both are live status bits (read-only). The matching log bits (1 / 11) are not used: bit 1 is cleared by the kernel (therm_throt.c)
// and clearing bit 11 would require MSR writes. Requires CPUID.06H:EAX[6] (pts flag in /proc/cpuinfo)
#define IA32_PACKAGE_THERM_STATUS 0x1B1
#define PKG_THERMAL_THROTTLING_STATUS_BIT (1 << 0)
#define PKG_POWER_LIMIT_STATUS_BIT (1 << 10)

static unsigned int msleep_time = 1000;

static int open_msr(int core) {
    char msr_filename[PATH_MAX];
    int fd;

    snprintf(msr_filename, PATH_MAX, "/dev/cpu/%d/msr", core);
    fd = open(msr_filename, O_RDONLY);
    if (fd < 0) {
        if (errno == ENXIO) {
            fprintf(stderr, "rdmsr: No CPU %d\n", core);
            exit(2);
        } else if (errno == EIO) {
            fprintf(stderr, "rdmsr: CPU %d doesn't support MSRs\n", core);
            exit(3);
        } else {
            perror("rdmsr:open");
            exit(127);
        }
    }
    return fd;
}

static long long read_msr(int fd, unsigned int which) {
    long long data;
    if (pread(fd, &data, sizeof data, which) != sizeof data) {
        perror("rdmsr:pread");
        fprintf(stderr, "Error reading MSR %x\n", which);
        exit(127);
    }
    return data;
}

#define MAX_CPUS 1024
#define MAX_PACKAGES 256 // capacity of the dense package storage, not a limit on the package IDs

static int total_packages = 0;
// Packages are stored densely in discovery order. The raw physical_package_id from sysfs is only kept for the
// output label and never used as array index, as it is not guaranteed to be contiguous or below MAX_PACKAGES
static int package_cpu[MAX_PACKAGES]; // first cpu found in that package, used to read the MSR
static int package_id[MAX_PACKAGES];

static void detect_packages(void) {
    char filename[PATH_MAX];
    FILE *fff;
    int package;
    int i;

    for (i = 0; i < MAX_CPUS; i++) {
        snprintf(filename, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/physical_package_id", i);
        fff = fopen(filename, "r");
        if (fff == NULL) continue; // CPU offline / non-contiguous numbering
        if (fscanf(fff, "%d", &package) != 1) {
            perror("read_package");
            exit(127);
        }
        fclose(fff);

        bool known = false;
        for (int p = 0; p < total_packages; p++) {
            if (package_id[p] == package) {
                known = true;
                break;
            }
        }
        if (!known) {
            if (total_packages >= MAX_PACKAGES) {
                fprintf(stderr, "More than %d CPU packages found. Not supported.\n", MAX_PACKAGES);
                exit(127);
            }
            package_id[total_packages] = package;
            package_cpu[total_packages] = i;
            total_packages++;
        }
    }

    if (total_packages == 0) {
        fprintf(stderr, "No CPU packages detected\n");
        exit(1);
    }

}

static int check_system() {
    int fd = open_msr(0);
    if (fd < 0) {
        fprintf(stderr, "Couldn't open MSR 0\n");
        exit(1);
    }
    read_msr(fd, IA32_PACKAGE_THERM_STATUS);
    close(fd);
    return 0;
}

static void measure_throttling() {
    int fd[total_packages];
    struct timeval now;
    long long result;
    int thermal_throttling_status;
    int power_limit_throttling_status;

    for (int i = 0; i < total_packages; i++) {
        fd[i] = open_msr(package_cpu[i]);
    }

    while (1) {
        for (int j = 0; j < total_packages; j++) {
            result = read_msr(fd[j], IA32_PACKAGE_THERM_STATUS); // any CPU of the package returns the package value
            thermal_throttling_status = 0;
            power_limit_throttling_status = 0;
            if (result & PKG_THERMAL_THROTTLING_STATUS_BIT) {
                thermal_throttling_status = 1;
            } 

            if (result & PKG_POWER_LIMIT_STATUS_BIT) {
                power_limit_throttling_status = 1;
            }

            get_time(&now);
            printf("%ld%06ld %d %d Package_%d\n", now.tv_sec, now.tv_usec, thermal_throttling_status, power_limit_throttling_status, package_id[j]);
        }
        fflush(stdout); // write the complete sample in one write() call
        usleep(msleep_time * 1000);
    }

    for (int l = 0; l < total_packages; l++) {
        close(fd[l]);
    }
}

int main(int argc, char **argv) {
    int c;
    bool check_system_flag = false;

    while ((c = getopt(argc, argv, "hi:c")) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-h] [-i milliseconds] [-c]\n", argv[0]);
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 'c':
            check_system_flag = true;
            break;
        default:
            fprintf(stderr, "Unknown option %c\n", c);
            exit(-1);
        }
    }

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));
    detect_packages();

    if (check_system_flag) {
        exit(check_system());
    }

    measure_throttling();

    return 0;
}
