#include "gmt-container-lib.h"
#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <string.h>
#include <limits.h>
#include <unistd.h>
#include <curl/curl.h>

/*
 * get_container_name() for the cgroup/container providers: resolves the container ID to its name via the Docker API.
 * This is the only part of the container lib that needs libcurl. The cgroup/system providers link
 * gmt-cgroup-system-lib.o instead.
 */

// response string for curl
struct string {
    char *ptr;
    size_t len;
};

/*
    Stuff for curl requests to the Docker API
*/

static void init_string(struct string *s) {
    s->len = 0;
    s->ptr = malloc(1);
    s->ptr[0] = '\0';
}

static size_t writefunc(void *ptr, size_t size, size_t nmemb, struct string *s) {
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