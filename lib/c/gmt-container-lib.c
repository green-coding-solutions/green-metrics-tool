#include "gmt-container-lib.h"
#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <string.h>
#include <limits.h>
#include <unistd.h>
#include <errno.h>

/*
 * Some providers using this lib are installed setuid root. The container ID / cgroup name ends up in
 * /sys/fs/cgroup paths and in the Docker API URL, so it must not be able to escape these.
 * Slashes are allowed, as the full cgroup name mode needs them (e.g. system.slice/foo.service),
 * but no absolute paths, no '..' segments and no characters that alter the URL.
 */
static bool is_safe_container_id(const char* id) {
    if (id[0] == '\0' || id[0] == '/') return false;
    if (strpbrk(id, "?#%\\") != NULL) return false;

    const char* segment = id;
    while (segment != NULL) {
        const char* next = strchr(segment, '/');
        size_t len = next ? (size_t)(next - segment) : strlen(segment);
        if (len == 2 && segment[0] == '.' && segment[1] == '.') return false;
        segment = next ? next + 1 : NULL;
    }
    return true;
}

int parse_containers(const char* cgroup_controller, int user_id, container_t** containers, char* containers_string, bool get_container_pid) {
    if(containers_string == NULL) {
        fprintf(stderr, "Please supply at least one container id or cgroup name with -s XXXX\n");
        exit(1);
    }

    *containers = malloc(sizeof(container_t));
    if (!*containers) {
        fprintf(stderr, "Could not allocate memory for containers string\n");
        exit(1);
    }
    char *id = strtok(containers_string,",");
    int length = 0;

    for (; id != NULL; id = strtok(NULL, ",")) {
        //printf("Token: %s\n", id);
        // detect_cgroup_path() builds paths of up to ~120 chars + id + controller into PATH_MAX. Longer ids would be truncated silently
        if (strlen(id) > PATH_MAX - 256) {
            fprintf(stderr, "Container ID or cgroup name is too long (%zu characters)\n", strlen(id));
            exit(1);
        }
        if (!is_safe_container_id(id)) {
            fprintf(stderr, "Invalid container ID or cgroup name. Must be a relative path without '..' segments and without the characters ?#%%\\\n");
            exit(1);
        }

        length++;
        container_t* resized = realloc(*containers, length * sizeof(container_t));
        if (!resized) {
            fprintf(stderr, "Could not allocate memory for containers string\n");
            exit(1);
        }
        *containers = resized;
        (*containers)[length-1].id = id; // the exact string that passed is_safe_container_id(). Truncating it could create a '..' segment

        (*containers)[length-1].name = get_container_name(id);
        (*containers)[length-1].path = detect_cgroup_path(cgroup_controller, user_id, (*containers)[length-1]);
        (*containers)[length-1].pid = 0;
        if (get_container_pid) {
            FILE* fd = fopen((*containers)[length-1].path, "r");
            if (fd == NULL) {
                fprintf(stderr, "Could not open %s to read the PID of container %s: %s\n", (*containers)[length-1].path, (*containers)[length-1].name, strerror(errno));
                exit(1);
            }
            int match_result = fscanf(fd, "%u", &(*containers)[length-1].pid);
            fclose(fd);
            if (match_result != 1 || (*containers)[length-1].pid == 0) {
                fprintf(stderr, "Could not match container PID for container %s. Maybe the container has no running processes anymore?\n", (*containers)[length-1].name);
                exit(1);
            }
        }
    }

    if(length == 0) {
        fprintf(stderr, "Please supply at least one container id or cgroup name with -s XXXX\n");
        exit(1);
    }
    return length;
}

char* detect_cgroup_path(const char* controller, int user_id, container_t container) {
    char* path = malloc(PATH_MAX);
    if (path == NULL) {
        fprintf(stderr, "Could not allocate memory for detect_cgroup_path\n");
        exit(1);
    }

    FILE* fd = NULL;

    // Try cgroups v2 with systemd slices (typically in rootless mode)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/user.slice/docker-%s.scope/%s",
             user_id, user_id, container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 with systemd but non-slice mountpoints (typically in non-rootless mode)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/system.slice/docker-%s.scope/%s",
             container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 without slice mountpoints (used in Github codespaces)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/docker/%s/%s",
             container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 without slice mountpoints and in subdir (used in Github actions)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/actions_job/%s/%s",
             container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 with session slices (typically for Window Managers)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/session.slice/%s/%s",
             user_id, user_id, container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 with user slices (typically for Session applications like gdm)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/user.slice/user-%d.slice/%s/%s",
             user_id, container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 with app slices (typically for user controlled systemd units)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/app.slice/%s/%s",
             user_id, user_id, container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // Try cgroups v2 with full cgroup name (typically used for debug purposes)
    snprintf(path, PATH_MAX,
             "/sys/fs/cgroup/%s/%s",
             container.id, controller);
    fd = fopen(path, "r");
    if (fd != NULL) {
        fclose(fd);
        return path;
    }

    // If no valid path is found, free the allocated memory and error
    free(path);
    fprintf(stderr, "Error - Could not open container '%s' (%s) for reading. Maybe the container is not running anymore? Errno: %d\n", container.name, container.id, errno);
    exit(1);

}
