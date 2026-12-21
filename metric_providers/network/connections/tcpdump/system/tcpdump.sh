#! /bin/bash
set -euo pipefail

check_system=false
while getopts "c" o; do
    case "$o" in
        c)
            check_system=true
            ;;
    esac
done


if $check_system; then
    # This will try to capture one packet only. However since no network traffic might be happening we also limit to 3 seconds
    # set -e must not abort here, as a timeout (exit code 124) on a quiet network is a valid outcome
    exit_code=0
    timeout 3 tcpdump -tt --micro -n -v -c 1 > /dev/null || exit_code=$?
    if [ $exit_code -ne 0 ] && [ $exit_code -ne 124 ]; then
        echo "tcpdump could not be started. Missing sudo permissions? Exit code: ${exit_code}" >&2
        exit 1
    fi
    exit 0
fi

# -l: line buffered, as stdout is a file and we get killed via SIGTERM
# exec: replaces the shell, so that GMT waits for tcpdump itself to terminate and not only for the shell
# The command must be kept in sync with parallel_provider_pattern in provider.py
exec tcpdump -l -tt --micro -n -v
