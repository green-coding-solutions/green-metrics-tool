#include "gmt-container-lib.h"
#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <string.h>
#include <limits.h>
#include <unistd.h>
#include <errno.h>
#include <curl/curl.h>

bool is_croup_system_provider(void) {
    char exe_path[PATH_MAX];
    ssize_t len = readlink("/proc/self/exe", exe_path, sizeof(exe_path) - 1);
    if (len == -1) {
        fprintf(stderr, "Could not check if provider is system provider due to fail in opening /proc/self/exe\n");
        exit(1);
    }

    exe_path[len] = '\0';

    if (strstr(exe_path, "/cgroup/system/metric-provider-binary") != NULL) {
        return true;
    }
    return false;
}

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
        strncpy((*containers)[length-1].id, id, DOCKER_CONTAINER_ID_BUFFER - 1);
        (*containers)[length-1].id[DOCKER_CONTAINER_ID_BUFFER - 1] = '\0';

        if (is_croup_system_provider()) {
            (*containers)[length-1].name = id;
        } else {
            (*containers)[length-1].name = get_container_name(id);
        }
        (*containers)[length-1].path = detect_cgroup_path(cgroup_controller, user_id, (*containers)[length-1]);
        if (get_container_pid) {
            FILE* fd = fopen((*containers)[length-1].path, "r");
            if (fd != NULL) {
                int match_result = fscanf(fd, "%u", &(*containers)[length-1].pid);
                if (match_result != 1) {
                    fprintf(stderr, "Could not match container PID\n");
                    exit(1);
                }
                fclose(fd);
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

/*
    Stuff for curl requests to the Docker API
*/

void init_string(struct string *s) {
    s->len = 0;
    s->ptr = malloc(1);
    s->ptr[0] = '\0';
}

size_t writefunc(void *ptr, size_t size, size_t nmemb, struct string *s) {
    size_t new_len = s->len + size * nmemb;
    s->ptr = realloc(s->ptr, new_len + 1);
    memcpy(s->ptr + s->len, ptr, size * nmemb);
    s->ptr[new_len] = '\0';
    s->len = new_len;
    return size * nmemb;
}

char* get_container_name(const char *container_id) {

    char *result = NULL;
    bool parsing_error = false;

    CURL *curl = curl_easy_init();
    if (!curl) {
        fprintf(stderr, "Could not instantiate curl for metric provider. Is libcurl installed?\n");
        exit(1);
    }

    struct string s;
    init_string(&s);

    char url[512];
    snprintf(url, sizeof(url), "http://localhost/containers/%s/json", container_id);

    // When running setuid root DOCKER_HOST is controlled by the unprivileged caller, so it would let them make
    // root connect to any unix socket. Then we only accept the caller's own rootless docker socket.
    const char* docker_host = getenv("DOCKER_HOST");
    const char* socket_path = "/var/run/docker.sock";
    if (docker_host && strncmp(docker_host, "unix://", 7) == 0) {
        if (getuid() == geteuid()) {
            socket_path = docker_host + 7; // skip "unix://"
        } else {
            char rootless_socket[PATH_MAX];
            snprintf(rootless_socket, sizeof(rootless_socket), "/run/user/%d/docker.sock", (int)getuid());
            if (strcmp(docker_host + 7, rootless_socket) == 0) {
                socket_path = docker_host + 7;
            } else {
                fprintf(stderr, "Ignoring DOCKER_HOST as provider runs setuid and it is not the rootless docker socket of the calling user (%s)\n", rootless_socket);
            }
        }
    }
    curl_easy_setopt(curl, CURLOPT_UNIX_SOCKET_PATH, socket_path);

    curl_easy_setopt(curl, CURLOPT_URL, url);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, writefunc);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &s);

    CURLcode res = curl_easy_perform(curl);
    if(res != CURLE_OK) {
        fprintf(stderr, "curl_easy_perform() failed: %s\nIf you are running a rootless docker maybe the DOCKER_HOST env is not correctly set?", curl_easy_strerror(res));
        exit(1);
    }

    // Simple parsing to extract the "Name" field
    char *name_pos = strstr(s.ptr, "\"Name\":\"");
    if (name_pos) {
        name_pos += strlen("\"Name\":\"");
        char *end = strchr(name_pos, '"');
        if (end) {
            *end = '\0';
            // Remove leading slash if present
            char *clean_name = (*name_pos == '/') ? name_pos + 1 : name_pos;
            result = strdup(clean_name); // caller must free
        } else {
            fprintf(stderr, "Could not parse result from Docker API for container ID: %s. Result: %s\n", container_id, s.ptr);
            parsing_error = true;
        }
    } else {
        fprintf(stderr, "Container name not found for ID: %s. Maybe the container is not running anymore? Or if you are running a rootless docker maybe the DOCKER_HOST env is not correctly set?\n", container_id);
        parsing_error = true;
    }

    free(s.ptr);
    curl_easy_cleanup(curl);

    if (parsing_error) exit(1);

    return result;
}