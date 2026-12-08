#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <unistd.h>
#include <sys/time.h>
#include <time.h>
#include <stdbool.h>
#include "gmt-lib.h"

typedef struct procfs_time_t { // struct is a specification and this static makes no sense here
    unsigned long user_time;
    unsigned long nice_time;
    unsigned long system_time;
    unsigned long idle_time;
    unsigned long iowait_time;
    unsigned long irq_time;
    unsigned long softirq_time;
    // technically here is also steal_time, guest_time, guest_nice time
    // but these values are not compatible with old systems (to be fair: < linux 2.6)
    // but they are zero in our non-virtualized setups anyway
    // and if you are in a virtualized environment we make the case, that this is not time we see as the utilization of the looked at system. It happended outside
    // gmt reporters are to capture the work done. Not all time executed somewhere out of scope
} procfs_time_t;


// All variables are made static, because we believe that this will
// keep them local in scope to the file and not make them persist in state
// between Threads.
// TODO: If this code ever gets multi-threaded please review this assumption to
// not pollute another threads state
static unsigned int msleep_time=1000;
static unsigned int min_msleep_time_ms = 0;

// Delta of a single /proc/stat field. Counters can decrease (e.g. iowait, see the kernel proc docs).
// Negative deltas are set to 0 like top does, so that the utilization always stays in 0-100%.
// See https://github.com/thlorenz/procps/blob/faa41f864a599854ceafa4ea634b29a6924bbbe6/deps/procps/top/top.c#L5017
// and https://github.com/giampaolo/psutil/issues/1210
static long int clamped_delta(unsigned long after, unsigned long before) {
    return after > before ? (long int)(after - before) : 0;
}

static void read_cpu_proc(procfs_time_t* procfs_time_struct) {

    FILE* fd = fopen("/proc/stat", "r");
    if ( fd == NULL) {
        fprintf(stderr, "Error - file %s failed to open: errno: %d\n", "/proc/stat/", errno);
        exit(1);
    }

    // see explanation above in procfs_time_struct why we do not caputure steal_time etc.
    int match_result = fscanf(fd, "cpu %ld %ld %ld %ld %ld %ld %ld", &procfs_time_struct->user_time, &procfs_time_struct->nice_time, &procfs_time_struct->system_time, &procfs_time_struct->idle_time, &procfs_time_struct->iowait_time, &procfs_time_struct->irq_time, &procfs_time_struct->softirq_time);
    if (match_result != 7) {
        fprintf(stderr, "Could not match cpu usage pattern\n");
        exit(1);
    }

    // debug
    // printf("Read: cpu %ld %ld %ld %ld %ld %ld %ld %ld %ld\n", procfs_time_struct->user_time, procfs_time_struct->nice_time, procfs_time_struct->system_time, procfs_time_struct->idle_time, procfs_time_struct->iowait_time, procfs_time_struct->irq_time, procfs_time_struct->softirq_time);

    fclose(fd);
}


// main_cpu_reading_before is the after reading of the previous interval, so no ticks are lost between intervals
static void output_stats(procfs_time_t *main_cpu_reading_before_ptr) {

    procfs_time_t main_cpu_reading_before = *main_cpu_reading_before_ptr;
    procfs_time_t main_cpu_reading_after;
    struct timeval now;

    usleep(msleep_time*1000);

    read_cpu_proc(&main_cpu_reading_after); // will set main_cpu_reading_after

    // The timestamp marks the end of the interval the deltas describe, as phase_stats expects
    get_time(&now);

    // main output to Stdout
    // Every captured /proc/stat field is reported as its own line with the delta in ticks over the interval.
    // No aggregation is done here. The utilization (and the share of every field) is calculated in the provider.py
    printf("%ld%06ld %ld user\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.user_time, main_cpu_reading_before.user_time));
    printf("%ld%06ld %ld nice\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.nice_time, main_cpu_reading_before.nice_time));
    printf("%ld%06ld %ld system\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.system_time, main_cpu_reading_before.system_time));
    printf("%ld%06ld %ld idle\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.idle_time, main_cpu_reading_before.idle_time));
    printf("%ld%06ld %ld iowait\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.iowait_time, main_cpu_reading_before.iowait_time));
    printf("%ld%06ld %ld irq\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.irq_time, main_cpu_reading_before.irq_time));
    printf("%ld%06ld %ld softirq\n", now.tv_sec, now.tv_usec, clamped_delta(main_cpu_reading_after.softirq_time, main_cpu_reading_before.softirq_time));
    fflush(stdout); // write the complete sample in one write() call

    *main_cpu_reading_before_ptr = main_cpu_reading_after;
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));

    min_msleep_time_ms = get_min_sleep_time_ms(); // must run before we validate -i

    while ((c = getopt (argc, argv, "i:hc")) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-i msleep_time] [-h]\n\n",argv[0]);
            printf("\t-h      : displays this help\n");
            printf("\t-i      : specifies the milliseconds sleep time that will be slept between measurements\n");
            printf("\t          (must be >= kernel tick period, currently %u ms)\n", min_msleep_time_ms);
            printf("\t-c      : check system and exit\n");
            printf("\n");

            struct timespec res;
            double resolution;

            printf("\tEnvironment variables:\n");
            clock_getres(CLOCK_REALTIME, &res);
            resolution = res.tv_sec + (((double)res.tv_nsec)/1.0e9);
            printf("\tSystemHZ\t%ld\n", (unsigned long)(1/resolution + 0.5));
            printf("\tCLOCKS_PER_SEC\t%ld\n", CLOCKS_PER_SEC);
            printf("\tMinSampleMS\t%u\n", min_msleep_time_ms);
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 'c':
            check_system_flag = true;
            break;
        default:
            fprintf(stderr,"Unknown option %c\n",c);
            exit(-1);
        }
    }

    if(check_system_flag){
        exit(check_path("/proc/stat"));
    }

    validate_min_sleep_time(msleep_time, min_msleep_time_ms);

    procfs_time_t main_cpu_reading_previous;
    read_cpu_proc(&main_cpu_reading_previous);
    while(1) {
        output_stats(&main_cpu_reading_previous);
    }

    return 0;
}