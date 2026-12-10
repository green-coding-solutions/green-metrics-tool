#include "gmt-container-lib.h"

/*
 * get_container_name() for the cgroup/system providers: the cgroup name itself is used as name.
 * Linking this instead of gmt-docker-lib.o keeps libcurl and the Docker API out of these binaries.
 * The returned pointer is the passed string, so it lives as long as the caller's -s string.
 */
char* get_container_name(const char *container_id) {
    return (char*) container_id;
}
