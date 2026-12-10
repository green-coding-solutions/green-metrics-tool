#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/time.h>
#include <time.h>
#include <getopt.h>
#include <limits.h>
#include <stdbool.h>
#include "gmt-lib.h"
#include "gmt-container-lib.h"

typedef struct net_io_t {
    unsigned long long int r_bytes;
    unsigned long long int t_bytes;
} net_io_t;

// All variables are made static, because we believe that this will
// keep them local in scope to the file and not make them persist in state
// between Threads.
// in any case, none of these variables should change between threads
static int user_id = -1;
static unsigned int msleep_time=1000;

// /proc/net/dev has ~130 bytes per interface. 64 KiB fits several hundred interfaces
#define NET_DEV_BUFFER_SIZE 65536
static char net_dev_buffer[NET_DEV_BUFFER_SIZE];

/*
 * /proc/<pid>/net/dev shows the network namespace of <pid>, so we do not need to setns() into it.
 * The file is opened once at startup and the fd is kept. A pread() at offset 0 makes the kernel
 * generate fresh content on every call. The open file holds a reference to the network namespace,
 * so it stays readable even if <pid> itself exits during the measurement.
 */
static int open_net_dev(container_t *container) {
    char path[PATH_MAX];

    if (container->pid == 0) {
        fprintf(stderr, "Error - No PID found for container %s (%s). Maybe the container is not running anymore?\n", container->name, container->id);
        exit(1);
    }

    snprintf(path, PATH_MAX, "/proc/%u/net/dev", container->pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd == -1) {
        fprintf(stderr, "Error - Could not open %s for container %s (%s): %s. Maybe the container is not running anymore or /proc is mounted with hidepid?\n", path, container->name, container->id, strerror(errno));
        exit(1);
    }
    return fd;
}

static net_io_t read_net_dev(int fd, container_t *container) {
    net_io_t net_io = {0};
    size_t total = 0;
    ssize_t bytes_read;

    // A single pread usually returns the whole file, but the kernel does not guarantee that. Read until EOF
    while ((bytes_read = pread(fd, net_dev_buffer + total, NET_DEV_BUFFER_SIZE - 1 - total, total)) > 0) {
        total += bytes_read;
        if (total >= NET_DEV_BUFFER_SIZE - 1) {
            fprintf(stderr, "Error - /proc/%u/net/dev of container %s is larger than %d bytes\n", container->pid, container->name, NET_DEV_BUFFER_SIZE - 1);
            exit(1);
        }
    }
    if (bytes_read == -1) {
        fprintf(stderr, "Error - Could not read /proc/%u/net/dev of container %s (%s): %s\n", container->pid, container->name, container->id, strerror(errno));
        exit(1);
    }
    net_dev_buffer[total] = '\0';

    // skip the two header lines
    char *line = strchr(net_dev_buffer, '\n');
    if (line != NULL) line = strchr(line + 1, '\n');
    if (line == NULL) {
        fprintf(stderr, "Error - Unexpected format of /proc/%u/net/dev of container %s. Header not found\n", container->pid, container->name);
        exit(1);
    }
    line++;

    // Format per line: "  <ifname>: <16 counters>". Interface names cannot contain ':' or whitespace
    // We are not counting dropped packets, as we believe they will at least show up in the
    // sender side as not dropped.
    // Since we are iterating over all relevant docker containers we should catch these packets at least in one /proc/net/dev file
    while (*line != '\0') {
        char *colon = strchr(line, ':');
        char *line_end = strchr(line, '\n');
        if (colon == NULL || (line_end != NULL && colon > line_end)) {
            fprintf(stderr, "Could not match network interface pattern\n");
            exit(1);
        }

        char *ifname = line;
        while (*ifname == ' ') ifname++;
        bool is_lo = (colon - ifname == 2 && ifname[0] == 'l' && ifname[1] == 'o');

        // fields: 0 = rx bytes, 8 = tx bytes
        unsigned long long int fields[9];
        char *pos = colon + 1;
        for (int i = 0; i < 9; i++) {
            char *endptr;
            errno = 0;
            fields[i] = strtoull(pos, &endptr, 10);
            if (endptr == pos || errno != 0) {
                fprintf(stderr, "Could not match network interface pattern\n");
                exit(1);
            }
            pos = endptr;
        }

        // rx and tx are both reported (and later summed) on purpose, also for traffic between two containers of the run,
        // where the same bytes show up as tx in one container and rx in the other. GMT benchmarks the containers on one
        // machine, but accounts for them as if every container ran on a physically distant machine. In that
        // deployment the traffic would go over the network once for the sender and once for the receiver.
        if (!is_lo) {
            net_io.r_bytes += fields[0];
            net_io.t_bytes += fields[8];
        }

        if (line_end == NULL) break;
        line = line_end + 1;
    }

    return net_io;
}

/*
 * When a container exits Docker removes its interfaces. Our open net/dev fd keeps the now empty network namespace
 * alive though, so the summed counters would drop. As the counters only ever increase, a smaller value than in the
 * previous sample means an interface is gone, which we treat as container exit.
 */
static void output_stats(container_t *containers, int *net_dev_fds, net_io_t *last_net_io, int length) {

    struct timeval now;
    int i;

    get_time(&now);

    for(i=0; i<length; i++) {
        net_io_t net_io = read_net_dev(net_dev_fds[i], &containers[i]);
        if (net_io.r_bytes < last_net_io[i].r_bytes || net_io.t_bytes < last_net_io[i].t_bytes) {
            fprintf(stderr, "Error - Network counters of container %s (%s) decreased. Maybe the container is not running anymore?\n", containers[i].name, containers[i].id);
            exit(1);
        }
        last_net_io[i] = net_io;
        printf("%ld%06ld %llu %llu %s\n", now.tv_sec, now.tv_usec, net_io.r_bytes, net_io.t_bytes, containers[i].id);
    }
    fflush(stdout); // write the complete sample in one write() call
    usleep(msleep_time*1000);
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;
    int optarg_len;
    char *containers_string = NULL;  // Dynamic buffer to store optarg
    container_t *containers = NULL;

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));
    user_id = getuid(); // used to find the cgroup path of rootless docker containers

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
            printf("\t-c      : check system and exit\n");
            printf("\n");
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
        check_path("/proc/self/net/dev");
        exit(check_path("/sys/fs/cgroup/cgroup.procs"));
    }

    int length = parse_containers("cgroup.procs", user_id, &containers, containers_string, true);

    int *net_dev_fds = malloc(length * sizeof(int));
    net_io_t *last_net_io = malloc(length * sizeof(net_io_t));
    if (!net_dev_fds || !last_net_io) {
        fprintf(stderr, "Could not allocate memory for file descriptors\n");
        exit(1);
    }
    // Open and read every file once before sampling starts, so permission or format problems fail at startup
    for (int i = 0; i < length; i++) {
        net_dev_fds[i] = open_net_dev(&containers[i]);
        last_net_io[i] = read_net_dev(net_dev_fds[i], &containers[i]);
    }

    while(1) {
        output_stats(containers, net_dev_fds, last_net_io, length);
    }

    free(containers); // since tools is only aborted by CTRL+C this is never called, but memory is freed on program end

    return 0;
}
