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
#include <nvml.h>
#include "gmt-lib.h"


// All variables are made static, because we believe that this will
// keep them local in scope to the file and not make them persist in state
// between Threads.
// in any case, none of these variables should change between threads
static unsigned int msleep_time=1000;

static void output_stats() {
    struct timeval now;
    nvmlReturn_t result;
    unsigned int device_count;
//    nvmlUtilization_t utilization;
//    nvmlMemory_t memory;
    unsigned int power_usage;
//    unsigned int power_limit;

    result = nvmlInit();
    if (result != NVML_SUCCESS) {
        fprintf(stderr, "Failed to initialize NVML: %s\n", nvmlErrorString(result));
        exit(1);
    }

    result = nvmlDeviceGetCount(&device_count);
    if (result != NVML_SUCCESS) {
        fprintf(stderr, "Failed to get device count: %s\n", nvmlErrorString(result));
        nvmlShutdown();
        exit(1);
    }

    if (device_count == 0) {
        fprintf(stderr, "No NVIDIA cards found\n");
        nvmlShutdown();
        exit(1);
    }

    nvmlDevice_t devices[device_count];
    char names[device_count][NVML_DEVICE_NAME_BUFFER_SIZE];

    for (unsigned int i = 0; i < device_count; i++) {
        result = nvmlDeviceGetHandleByIndex(i, &devices[i]);
        if (result != NVML_SUCCESS) {
            fprintf(stderr, "Failed to get handle for GPU %u: %s\n", i, nvmlErrorString(result));
            nvmlShutdown();
            exit(1);
        }
        result = nvmlDeviceGetName(devices[i], names[i], sizeof(names[i]));
        if (result != NVML_SUCCESS) {
            fprintf(stderr, "Failed to get name for GPU %u: %s\n", i, nvmlErrorString(result));
            nvmlShutdown();
            exit(1);
        }
    }

    while (1) {
        get_time(&now);

        for (unsigned int i = 0; i < device_count; i++) {

//            nvmlDeviceGetUtilizationRates(devices[i], &utilization);
//            printf("  Utilization: %u%%\n", utilization.gpu);

//            nvmlDeviceGetMemoryInfo(devices[i], &memory);
//            printf("  Memory: %llu MiB / %llu MiB\n", memory.used / 1024 / 1024, memory.total / 1024 / 1024);

//            nvmlDeviceGetEnforcedPowerLimit(devices[i], &power_limit); // mW

            result = nvmlDeviceGetPowerUsage(devices[i], &power_usage); // mW
            if (result != NVML_SUCCESS) {
                fprintf(stderr, "Failed to get power usage for GPU %u (%s): %s\n", i, names[i], nvmlErrorString(result));
                nvmlShutdown();
                exit(1);
            }
            printf("%ld%06ld %u \"%s-%u\"\n", now.tv_sec, now.tv_usec, power_usage, names[i], i);

        }
        fflush(stdout); // write the complete sample in one write() call
        usleep(msleep_time*1000);
    }


}


static int check_system() {
    nvmlReturn_t result;
    nvmlDevice_t device;
    unsigned int power_usage;
    unsigned int device_count;

    result = nvmlInit();
    if (result != NVML_SUCCESS) {
        fprintf(stderr, "Failed to initialize NVML: %s\n", nvmlErrorString(result));
        return 1;
    }

    result = nvmlDeviceGetCount(&device_count);
    if (result != NVML_SUCCESS) {
        fprintf(stderr, "Failed to get device count: %s\n", nvmlErrorString(result));
        nvmlShutdown();
        exit(1);
    }

    if (device_count <= 0) {
        fprintf(stderr, "No NVIDIA cards found\n");
        nvmlShutdown();
        exit(1);

    }

    // All cards are read during the measurement, so all of them must support power readings
    for (unsigned int i = 0; i < device_count; i++) {
        result = nvmlDeviceGetHandleByIndex(i, &device);
        if (result != NVML_SUCCESS) {
            fprintf(stderr, "Failed to get handle for GPU %u: %s\n", i, nvmlErrorString(result));
            nvmlShutdown();
            exit(1);
        }
        result = nvmlDeviceGetPowerUsage(device, &power_usage);
        if (result != NVML_SUCCESS) {
            fprintf(stderr, "Failed to get power usage for GPU %u: %s\n", i, nvmlErrorString(result));
            nvmlShutdown();
            exit(1);
        }
    }
    nvmlShutdown();

    return 0;
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;

    static struct option long_options[] =
    {
        {"help", no_argument, NULL, 'h'},
        {"interval", required_argument, NULL, 'i'},
        {"check", no_argument, NULL, 'c'},
        {NULL, 0, NULL, 0}
    };

    while ((c = getopt_long(argc, argv, "i:hc", long_options, NULL)) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-i msleep_time] [-h]\n\n",argv[0]);
            printf("\t-h      : displays this help\n");
            printf("\t-i      : specifies the milliseconds sleep time that will be slept between measurements\n");
            printf("\t-c      : check system and exit\n");
            printf("\n");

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
        exit(check_system());
    }

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));

    output_stats();

    nvmlShutdown();

    return 0;
}