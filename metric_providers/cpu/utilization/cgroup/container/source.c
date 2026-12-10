#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <unistd.h>
#include <sys/time.h>
#include <time.h>
#include <string.h> // for strtok
#include <getopt.h>
#include <limits.h>
#include <stdbool.h>
#include "gmt-lib.h"
#include "gmt-container-lib.h"

// All variables are made static, because we believe that this will
// keep them local in scope to the file and not make them persist in state
// between Threads.
// in any case, none of these variables should change between threads
static int user_id = -1;
static long int user_hz;
static unsigned int msleep_time=1000;
static unsigned int min_msleep_time_ms = 0;

static long int read_cpu_proc(char* path, int mode) {
    FILE* fd = fopen(path, "r");

    long int user_time, nice_time, system_time, idle_time, iowait_time, irq_time, softirq_time;

    if ( fd == NULL) {
        fprintf(stderr, "Error - Could not open path %s for reading. Maybe the container is not running anymore? Errno: %d\n", path, errno);
        exit(1);
    }

    // technically here is also steal_time, guest_time, guest_nice time
    // but these values are not compatible with old systems (to be fair: < linux 2.6)
    // but they are zero in our non-virtualized setups anyway
    // and if you are in a virtualized environment we make the case, that this is not time we see as the utilization of the looked at system. It happended outside
    // gmt reporters are to capture the work done. Not all time executed somewhere out of scope
    int match_result = fscanf(fd, "cpu %ld %ld %ld %ld %ld %ld %ld", &user_time, &nice_time, &system_time, &idle_time, &iowait_time, &irq_time, &softirq_time);
    fclose(fd);

    if (match_result != 7) {
        fprintf(stderr, "Could not match cpu usage pattern\n");
        exit(1);
    }

    // printf("Read: cpu %ld %ld %ld %ld %ld %ld %ld %ld %ld\n", user_time, nice_time, system_time, idle_time, iowait_time, irq_time, softirq_time);
    if(idle_time <= 0) fprintf(stderr, "Idle time strange value %ld \n", idle_time);


    // after this multiplication we are on microseconds
    // integer division is deliberately, cause we don't loose precision as *1000000 is done before
    return ((user_time+nice_time+system_time+idle_time+iowait_time+irq_time+softirq_time)*1000000)/user_hz;
}


static long int read_cpu_cgroup(char* path, int mode, char* container_name) {
    FILE* fd = fopen(path, "r");

    long int cpu_usage = -1;

    if ( fd == NULL) {
        fprintf(stderr, "Error - Could not open path %s (%s) for reading. Maybe the container is not running anymore? Errno: %d\n", path, container_name, errno);
        exit(1);
    }

    // in cgroups usage_usec and user_usec includes nice time! (this is not the case for user_time in /proc/stat)
    int match_result = fscanf(fd, "usage_usec %ld", &cpu_usage);
    fclose(fd);

    if (match_result != 1) {
        fprintf(stderr, "Could not match usage_sec\n");
        exit(1);
    }

    return cpu_usage;
}

static void read_all(container_t* containers, int length, long int *cpu_readings, long int *main_cpu_reading) {
    for(int i=0; i<length; i++) {
        cpu_readings[i]=read_cpu_cgroup(containers[i].path, 1, containers[i].name);
    }
    *main_cpu_reading = read_cpu_proc("/proc/stat", 0);
}

// The before readings are the after readings of the previous interval, so no CPU time is lost between intervals
static void output_stats(container_t* containers, int length,
                         long int *cpu_readings_before, long int *main_cpu_reading_before_ptr) {

    long int main_cpu_reading_before = *main_cpu_reading_before_ptr;
    long int main_cpu_reading_after, main_cpu_reading;
    long int cpu_readings_after[length];
    long int container_reading;

    struct timeval now;
    int i;

    usleep(msleep_time*1000);

    read_all(containers, length, cpu_readings_after, &main_cpu_reading_after);

    // The timestamp marks the end of the interval the deltas describe, as phase_stats expects
    get_time(&now);

    // Display Energy Readings
    // This is in a seperate loop, so that all energy readings are done beforehand as close together as possible
    for(i=0; i<length; i++) {
        container_reading = cpu_readings_after[i] - cpu_readings_before[i];
        main_cpu_reading = main_cpu_reading_after - main_cpu_reading_before;

        // printf("Main CPU Reading: %ld - Container CPU Reading: %ld\n", main_cpu_reading, container_reading);

        long int reading;
        if(main_cpu_reading >= 0) {
            if(container_reading == 0 || main_cpu_reading == 0) {
                reading = 0;
            }
            else if(container_reading > 0) {
                reading = (container_reading*10000) / main_cpu_reading; // Deliberate integer conversion. Precision with 0.01% is good enough
            }
            else {
                fprintf(stderr, "Error - container CPU usage negative: %ld", container_reading);
                exit(1);
            }
        }
        else {
            fprintf(stderr, "Error - main CPU reading returning strange data: %ld\nBefore: %ld, After %ld", main_cpu_reading, main_cpu_reading_before, main_cpu_reading_after);
            exit(1);
        }

        printf("%ld%06ld %ld %s\n", now.tv_sec, now.tv_usec, reading, containers[i].id);
    }
    fflush(stdout); // write the complete sample in one write() call

    for(i=0; i<length; i++) {
        cpu_readings_before[i] = cpu_readings_after[i];
    }
    *main_cpu_reading_before_ptr = main_cpu_reading_after;
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;
    int optarg_len;
    char *containers_string = NULL;  // Dynamic buffer to store optarg
    container_t *containers = NULL;

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));
    user_hz = sysconf(_SC_CLK_TCK);
    user_id = getuid();
    min_msleep_time_ms = get_min_sleep_time_ms(); // must run before we validate -i

    static struct option long_options[] =
    {
        {"help", no_argument, NULL, 'h'},
        {"interval", required_argument, NULL, 'i'},
        {"containers", required_argument, NULL, 's'},
        {"check", no_argument, NULL, 'c'},
        {NULL, 0, NULL, 0}
    };

    while ((c = getopt_long(argc, argv, "i:s:hc", long_options, NULL)) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-i msleep_time] [-h]\n\n",argv[0]);
            printf("\t-h      : displays this help\n");
            printf("\t-s      : string of container IDs or cgroup names separated by comma\n");
            printf("\t-i      : specifies the milliseconds sleep time that will be slept between measurements\n");
            printf("\t          (must be >= kernel tick period, currently %u ms)\n\n", min_msleep_time_ms);
            printf("\t-c      : check system and exit\n");
            printf("\n");

            struct timespec res;
            double resolution;

            printf("\tEnvironment variables:\n");
            printf("\tUserHZ\t\t%ld\n", user_hz);
            clock_getres(CLOCK_REALTIME, &res);
            resolution = res.tv_sec + (((double)res.tv_nsec)/1.0e9);
            printf("\tSystemHZ\t%ld\n", (unsigned long)(1/resolution + 0.5));
            printf("\tCLOCKS_PER_SEC\t%ld\n", CLOCKS_PER_SEC);
            printf("\tMinSampleMS\t%u\n", min_msleep_time_ms);
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 's':
            optarg_len = strlen(optarg);
            containers_string = (char *)malloc(optarg_len + 1);  // Allocate memory
            if (!containers_string) {
                fprintf(stderr, "Could not allocate memory for containers string\n");
                exit(1);
            }
            memcpy(containers_string, optarg, optarg_len);
            containers_string[optarg_len] = '\0'; // Ensure NUL termination if max length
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
        check_path("/proc/stat");
        exit(check_path("/sys/fs/cgroup/cpu.stat"));
    }

    validate_min_sleep_time(msleep_time, min_msleep_time_ms);

    int length = parse_containers("cpu.stat", user_id, &containers, containers_string, false);

    long int cpu_readings_previous[length];
    long int main_cpu_reading_previous;
    read_all(containers, length, cpu_readings_previous, &main_cpu_reading_previous);
    while(1) {
        output_stats(containers, length, cpu_readings_previous, &main_cpu_reading_previous);
    }

    free(containers); // since tools is only aborted by CTRL+C this is never called, but memory is freed on program end

    return 0;
}
