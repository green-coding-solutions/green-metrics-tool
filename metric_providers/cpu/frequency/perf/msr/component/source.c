#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <errno.h>
#include <unistd.h>
#include <limits.h>
#include <stdbool.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <linux/perf_event.h>
#include "gmt-lib.h"

/*
 * Reports CPU frequencies via the perf_event_open() interface.
 *
 * Core (always):
 *   Per CPU APERF / MPERF from the kernel's "msr" PMU (free running, works on Intel and AMD,
 *   does not occupy general purpose counters).
 *   Both are opened as one event group (aperf leader, mperf sibling) and read with PERF_FORMAT_GROUP.
 *   The kernel then reads both MSRs back to back in the same IPI on the target CPU. Two separate
 *   read() calls would be two IPIs microseconds apart, so the aperf and mperf windows would be offset.
 *   On mostly idle cores (tiny delta(mperf)) that offset alone yields ratios > 1, i.e. frequencies
 *   above the possible maximum.
 *   frequency [Hz] = base_ghz * 1e9 * delta(aperf) / delta(mperf)
 *
 * Uncore (-u):
 *   Per uncore domain (package, or die on multi die packages) the current uncore ratio from
 *   MSR_UNCORE_PERF_STATUS (0x621) via /dev/cpu/<cpu>/msr, read on the first CPU of the domain.
 *   frequency [Hz] = ratio * 100 MHz
 *   This is an instantaneous snapshot and Intel only (Haswell and newer). It shows the uncore clock while the
 *   uncore is awake: reading the MSR runs on a CPU of the package and thus wakes it, so time the uncore spends
 *   clock gated in package C-states is not visible.
 *   Uncore PMU clockticks are not used: e.g. on Coffee Lake client the fixed counter behind
 *   uncore_cbox_0/clockticks does not count uncore clock cycles (it falls under full core load).
 */

#define SYSFS_PMU_DIR "/sys/bus/event_source/devices"
#define MAX_CPUS 1024
#define MAX_DOMAINS 256
#define MAX_EVENT_STR 256
#define MAX_LABEL 64

#define MSR_UNCORE_PERF_STATUS 0x621
#define UNCORE_RATIO_MASK 0x7F
#define UNCORE_RATIO_HZ 100000000ULL

struct pmu_event {
    int type;
    uint64_t config;
};

struct core {
    int cpu;
    int aperf_fd; // group leader
    int mperf_fd; // group sibling, only kept open
    uint64_t last_aperf;
    uint64_t last_mperf;
};

/*
 * One entry per discovered (package, die) pair, densely stored. The raw sysfs IDs are only kept for the labels and
 * must never be used as array indices: depending on the kernel (e.g. Linux 6.12 derives die_id from the APIC ID
 * without removing the package bits) die_id is not package local.
 */
struct uncore_domain {
    int package_id;
    int die_id;
    int cpu; // first cpu found in that domain, used to read the MSR
    int fd;
    char label[MAX_LABEL];
};

// PERF_FORMAT_GROUP layout without other read_format flags. Order is leader, then siblings in creation order
struct core_group_read_format {
    uint64_t nr;
    uint64_t aperf;
    uint64_t mperf;
};

static unsigned int msleep_time = 1000;
static double base_ghz = 2.4;
static bool uncore_flag = false;

static struct pmu_event aperf_event, mperf_event;
static struct core cores[MAX_CPUS];
static int total_cores = 0;

static struct uncore_domain domains[MAX_DOMAINS];
static int total_domains = 0;

static long perf_event_open(struct perf_event_attr *attr, pid_t pid, int cpu, int group_fd, unsigned long flags) {
    return syscall(SYS_perf_event_open, attr, pid, cpu, group_fd, flags);
}

// reads the first line of a file into buf. Returns 0 on success
static int read_line(const char *path, char *buf, size_t len) {
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    if (!fgets(buf, (int)len, f)) {
        fclose(f);
        return -1;
    }
    fclose(f);
    buf[strcspn(buf, "\n")] = '\0';
    return 0;
}

static int read_int_file(const char *path, int *out) {
    char buf[64];
    if (read_line(path, buf, sizeof(buf)) != 0) return -1;
    char *end;
    long v = strtol(buf, &end, 10);
    if (end == buf) return -1;
    *out = (int)v;
    return 0;
}

/*
 * The binary is setuid root, so every user supplied value that ends up in a sysfs path (-p PMU name,
 * -e event terms) must be a single path component. Otherwise e.g. a term like '../../../etc/shadow'
 * makes read_line() open arbitrary files as root and the error output leaks their first line.
 */
static bool is_safe_path_component(const char *s) {
    return s[0] != '\0' && strchr(s, '/') == NULL && strcmp(s, ".") != 0 && strcmp(s, "..") != 0;
}

static bool pmu_exists(const char *pmu) {
    char path[PATH_MAX];
    snprintf(path, PATH_MAX, SYSFS_PMU_DIR "/%s/type", pmu);
    return access(path, R_OK) == 0;
}

/*
 * Places `value` into config according to a sysfs format spec like
 * "config:0-7" or "config:0-7,21" or "config:24". Only `config` is supported.
 */
static int apply_format(const char *format, uint64_t value, uint64_t *config) {
    if (strncmp(format, "config:", 7) != 0) {
        fprintf(stderr, "Unsupported PMU format '%s' (only 'config' is supported)\n", format);
        return -1;
    }

    char spec[128];
    snprintf(spec, sizeof(spec), "%s", format + 7);

    int value_bit = 0;
    char *saveptr = NULL;
    for (char *tok = strtok_r(spec, ",", &saveptr); tok; tok = strtok_r(NULL, ",", &saveptr)) {
        int lo, hi;
        if (sscanf(tok, "%d-%d", &lo, &hi) != 2) {
            if (sscanf(tok, "%d", &lo) != 1) {
                fprintf(stderr, "Could not parse PMU format '%s'\n", format);
                return -1;
            }
            hi = lo;
        }
        if (lo < 0 || hi > 63 || lo > hi) {
            fprintf(stderr, "Invalid bit range in PMU format '%s'\n", format);
            return -1;
        }
        for (int bit = lo; bit <= hi; bit++, value_bit++) {
            if (value_bit < 64 && (value >> value_bit) & 1ULL) {
                *config |= (1ULL << bit);
            }
        }
    }
    return 0;
}

// turns "event=0xff,umask=0x00" into a perf event using the PMU's type and format/ directory
static int encode_event(const char *pmu, const char *event, struct pmu_event *out) {
    char path[PATH_MAX];
    if (!is_safe_path_component(pmu)) {
        fprintf(stderr, "Invalid PMU name. Must be a single path component\n");
        return -1;
    }
    snprintf(path, PATH_MAX, SYSFS_PMU_DIR "/%s/type", pmu);
    if (read_int_file(path, &out->type) != 0) {
        fprintf(stderr, "Could not read PMU type from %s\n", path);
        return -1;
    }

    char buf[MAX_EVENT_STR];
    snprintf(buf, sizeof(buf), "%s", event);

    out->config = 0;
    char *saveptr = NULL;
    for (char *term = strtok_r(buf, ",", &saveptr); term; term = strtok_r(NULL, ",", &saveptr)) {
        char *eq = strchr(term, '=');
        uint64_t value = 1; // a bare term like "edge" means 1
        if (eq) {
            *eq = '\0';
            char *end;
            value = strtoull(eq + 1, &end, 0);
            if (end == eq + 1) {
                fprintf(stderr, "Could not parse value of event term '%s'\n", term);
                return -1;
            }
        }

        if (!is_safe_path_component(term)) {
            fprintf(stderr, "Invalid event term. Must be a single path component\n");
            return -1;
        }

        char format[128];
        snprintf(path, PATH_MAX, SYSFS_PMU_DIR "/%s/format/%s", pmu, term);
        if (read_line(path, format, sizeof(format)) != 0) {
            fprintf(stderr, "PMU %s has no format term '%s'\n", pmu, term);
            return -1;
        }
        if (apply_format(format, value, &out->config) != 0) return -1;
    }
    return 0;
}

// encodes the named event from <pmu>/events/<name>
static int encode_named_event(const char *pmu, const char *name, struct pmu_event *out) {
    char path[PATH_MAX];
    char event[MAX_EVENT_STR];
    if (!is_safe_path_component(pmu) || !is_safe_path_component(name)) {
        fprintf(stderr, "Invalid PMU or event name. Must be a single path component\n");
        return -1;
    }
    snprintf(path, PATH_MAX, SYSFS_PMU_DIR "/%s/events/%s", pmu, name);
    if (read_line(path, event, sizeof(event)) != 0) {
        fprintf(stderr, "PMU %s has no event '%s' (%s)\n", pmu, name, path);
        return -1;
    }
    return encode_event(pmu, event, out);
}

static int open_event(const struct pmu_event *ev, int cpu, uint64_t read_format, int group_fd, const char *what) {
    struct perf_event_attr attr;
    memset(&attr, 0, sizeof(attr));
    attr.size = sizeof(attr);
    attr.type = (uint32_t)ev->type;
    attr.config = ev->config;
    attr.read_format = read_format;
    // msr and uncore PMUs do not support sampling or exclude_* flags

    int fd = (int)perf_event_open(&attr, -1, cpu, group_fd, 0);
    if (fd < 0) {
        fprintf(stderr, "perf_event_open failed for %s (type %d, config 0x%llx) on CPU %d: %s\n",
                what, ev->type, (unsigned long long)ev->config, cpu, strerror(errno));
        if (errno == EACCES || errno == EPERM) {
            fprintf(stderr, "Binary needs to run as root (setuid) or with CAP_PERFMON, or /proc/sys/kernel/perf_event_paranoid must be <= 0\n");
        }
        exit(1);
    }
    return fd;
}

// reads aperf and mperf of one core in a single read() on the group leader
static void read_core_group(const struct core *c, uint64_t *aperf, uint64_t *mperf) {
    struct core_group_read_format rf;
    if (read(c->aperf_fd, &rf, sizeof(rf)) != sizeof(rf)) {
        perror("perf counter group read");
        exit(1);
    }
    if (rf.nr != 2) {
        fprintf(stderr, "perf group read on CPU %d returned %llu events. Expected 2 (aperf, mperf)\n", c->cpu, (unsigned long long)rf.nr);
        exit(1);
    }
    *aperf = rf.aperf;
    *mperf = rf.mperf;
}

// Every core needs two perf fds (aperf, mperf) and every uncore domain one msr fd. On machines with more than ~500 CPUs
// this exceeds the default soft limit of 1024 open files. The binary runs setuid root, so it may also raise the hard limit
static void ensure_fd_limit(void) {
    struct rlimit rl;
    rlim_t needed = (rlim_t)(2 * total_cores + total_domains + 32); // 32 for stdio and the files opened during detection

    if (getrlimit(RLIMIT_NOFILE, &rl) != 0) {
        perror("getrlimit");
        exit(1);
    }
    if (rl.rlim_cur == RLIM_INFINITY || rl.rlim_cur >= needed) return;

    struct rlimit wanted = { needed, (rl.rlim_max == RLIM_INFINITY || rl.rlim_max >= needed) ? rl.rlim_max : needed };
    if (setrlimit(RLIMIT_NOFILE, &wanted) != 0) {
        fprintf(stderr, "Need %llu open files for %d CPUs, but the limit is %llu and could not be raised: %s\n",
                (unsigned long long)needed, total_cores, (unsigned long long)rl.rlim_cur, strerror(errno));
        exit(1);
    }
}

/* ---------------- core ---------------- */

static void detect_cores(void) {
    char path[PATH_MAX];
    int id;

    for (int i = 0; i < MAX_CPUS; i++) {
        snprintf(path, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/core_id", i);
        if (read_int_file(path, &id) != 0) continue; // CPU offline / non-contiguous numbering

        cores[total_cores].cpu = i;
        cores[total_cores].aperf_fd = -1;
        cores[total_cores].mperf_fd = -1;
        total_cores++;
    }

    if (total_cores == 0) {
        fprintf(stderr, "No CPU cores detected\n");
        exit(1);
    }
}

static void resolve_core_events(void) {
    if (!pmu_exists("msr")) {
        fprintf(stderr, "perf msr PMU not found in " SYSFS_PMU_DIR ". Are you running in a VM?\n");
        exit(1);
    }
    if (encode_named_event("msr", "aperf", &aperf_event) != 0) exit(1);
    if (encode_named_event("msr", "mperf", &mperf_event) != 0) exit(1);
}

static void open_cores(void) {
    for (int i = 0; i < total_cores; i++) {
        cores[i].aperf_fd = open_event(&aperf_event, cores[i].cpu, PERF_FORMAT_GROUP, -1, "msr/aperf");
        cores[i].mperf_fd = open_event(&mperf_event, cores[i].cpu, PERF_FORMAT_GROUP, cores[i].aperf_fd, "msr/mperf");
        read_core_group(&cores[i], &cores[i].last_aperf, &cores[i].last_mperf);
    }
}

static double sample_core(struct core *c) {
    uint64_t a, m;
    read_core_group(c, &a, &m);

    uint64_t da = a - c->last_aperf;
    uint64_t dm = m - c->last_mperf;
    c->last_aperf = a;
    c->last_mperf = m;

    double ratio = (dm != 0) ? (double)da / (double)dm : 0.0;
    return base_ghz * ratio * 1e9;
}

/* ---------------- uncore ---------------- */

static void add_uncore_domain(int package_id, int die_id, int cpu) {
    for (int d = 0; d < total_domains; d++) {
        if (domains[d].package_id == package_id && domains[d].die_id == die_id) return;
    }
    if (total_domains >= MAX_DOMAINS) {
        fprintf(stderr, "More than %d uncore domains (package/die pairs) found. Not supported.\n", MAX_DOMAINS);
        exit(1);
    }
    domains[total_domains].package_id = package_id;
    domains[total_domains].die_id = die_id;
    domains[total_domains].cpu = cpu;
    domains[total_domains].fd = -1;
    total_domains++;
}

static void detect_uncore_domains(void) {
    char path[PATH_MAX];

    for (int i = 0; i < total_cores; i++) {
        int package, die = 0;

        snprintf(path, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/physical_package_id", cores[i].cpu);
        if (read_int_file(path, &package) != 0) {
            fprintf(stderr, "Could not read package id from %s\n", path);
            exit(1);
        }

        // die_id exists since Linux 5.3. Older kernels do not know dies, so treat the package as a single die
        snprintf(path, PATH_MAX, "/sys/devices/system/cpu/cpu%d/topology/die_id", cores[i].cpu);
        if (access(path, F_OK) == 0 && read_int_file(path, &die) != 0) {
            fprintf(stderr, "Could not read die id from %s\n", path);
            exit(1);
        }

        add_uncore_domain(package, die, cores[i].cpu);
    }

    // Only add the die to the label if any package has more than one. Decided by counting domains per package and
    // not by die_id > 0, as raw die IDs need not start at 0 per package
    bool multi_die = false;
    for (int a = 0; a < total_domains && !multi_die; a++) {
        for (int b = a + 1; b < total_domains; b++) {
            if (domains[a].package_id == domains[b].package_id) {
                multi_die = true;
                break;
            }
        }
    }
    for (int d = 0; d < total_domains; d++) {
        if (multi_die) {
            snprintf(domains[d].label, MAX_LABEL, "Uncore_Package_%d_Die_%d", domains[d].package_id, domains[d].die_id);
        } else {
            snprintf(domains[d].label, MAX_LABEL, "Uncore_Package_%d", domains[d].package_id);
        }
    }
}

static void open_uncore(void) {
    char path[PATH_MAX];

    for (int i = 0; i < total_domains; i++) {
        snprintf(path, PATH_MAX, "/dev/cpu/%d/msr", domains[i].cpu);
        domains[i].fd = open(path, O_RDONLY);
        if (domains[i].fd < 0) {
            if (errno == ENOENT || errno == ENXIO) {
                fprintf(stderr, "Could not open %s. Is the msr kernel module loaded? (sudo modprobe msr)\n", path);
            } else if (errno == EIO) {
                fprintf(stderr, "CPU %d has no MSR support (%s)\n", domains[i].cpu, path);
            } else {
                fprintf(stderr, "Could not open %s: %s\n", path, strerror(errno));
                if (errno == EACCES || errno == EPERM) {
                    fprintf(stderr, "Binary needs to run as root (setuid) for uncore reporting via /dev/cpu/*/msr\n");
                }
            }
            exit(1);
        }
    }
}

static uint64_t sample_uncore(const struct uncore_domain *d) {
    uint64_t v;
    if (pread(d->fd, &v, sizeof(v), MSR_UNCORE_PERF_STATUS) != sizeof(v)) {
        fprintf(stderr, "Could not read MSR_UNCORE_PERF_STATUS (0x%x) on CPU %d: %s\n", MSR_UNCORE_PERF_STATUS, d->cpu, strerror(errno));
        exit(1);
    }
    return (v & UNCORE_RATIO_MASK) * UNCORE_RATIO_HZ;
}

/* ---------------- main ---------------- */

static int check_system(void) {
    open_cores();
    if (uncore_flag) open_uncore();

    usleep(50000);

    double hz = sample_core(&cores[0]);
    if (hz <= 0) {
        fprintf(stderr, "perf msr/aperf and msr/mperf did not progress on CPU %d\n", cores[0].cpu);
        return 1;
    }

    for (int i = 0; i < total_domains; i++) {
        if (sample_uncore(&domains[i]) == 0) {
            fprintf(stderr, "MSR_UNCORE_PERF_STATUS (0x%x) returned ratio 0 on %s. Uncore frequency via MSR is not supported on this CPU. Disable uncore reporting.\n", MSR_UNCORE_PERF_STATUS, domains[i].label);
            return 1;
        }
    }
    return 0;
}

static void measure_freq(void) {
    struct timeval now;

    open_cores();
    if (uncore_flag) open_uncore();

    while (1) {
        usleep(msleep_time * 1000);

        for (int i = 0; i < total_cores; i++) {
            double hz = sample_core(&cores[i]);

            get_time(&now);
            printf("%ld%06ld %.0f Core_%d\n", now.tv_sec, now.tv_usec, hz, cores[i].cpu);
        }

        for (int i = 0; i < total_domains; i++) {
            uint64_t hz = sample_uncore(&domains[i]);

            get_time(&now);
            printf("%ld%06ld %llu %s\n", now.tv_sec, now.tv_usec, (unsigned long long)hz, domains[i].label);
        }
        fflush(stdout); // write the complete sample in one write() call
    }
}

int main(int argc, char **argv) {
    int c;
    bool check_system_flag = false;

    while ((c = getopt(argc, argv, "hi:f:cu")) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-h] [-i milliseconds] [-f base_ghz] [-c] [-u]\n", argv[0]);
            printf("\t-h      : displays this help\n");
            printf("\t-i      : specifies the milliseconds sleep time that will be slept between measurements\n");
            printf("\t-f      : nominal (non-turbo) base clock of the CPU in GHz (default: 2.4)\n");
            printf("\t-c      : check system and exit\n");
            printf("\t-u      : additionally report the uncore frequency per package / die via MSR_UNCORE_PERF_STATUS (Intel only, needs the msr kernel module)\n\n");
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 'f':
            base_ghz = parse_double(optarg);
            break;
        case 'c':
            check_system_flag = true;
            break;
        case 'u':
            uncore_flag = true;
            break;
        default:
            fprintf(stderr, "Unknown option %c\n", c);
            exit(-1);
        }
    }

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));

    detect_cores();
    resolve_core_events();

    if (uncore_flag) {
        detect_uncore_domains();
    }

    ensure_fd_limit();

    if (check_system_flag) {
        exit(check_system());
    }

    measure_freq();

    return 0;
}
