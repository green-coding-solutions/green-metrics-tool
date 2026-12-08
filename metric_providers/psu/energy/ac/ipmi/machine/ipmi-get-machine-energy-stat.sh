#! /bin/bash
set -euo pipefail

i='100'
check_system=false
while getopts "i:c" o; do
    case "$o" in
        i)
            i=${OPTARG}
            ;;
        c)
            check_system=true
            ;;
    esac
done

if ! [[ "$i" =~ ^[0-9]+$ ]] || [[ "$i" -eq 0 ]]; then
    echo "Interval -i must be a positive integer in milliseconds. Got '$i'">&2
    exit 1
fi
interval_s="$((i / 1000)).$(printf '%03d' $((i % 1000)))"

if $check_system; then
    first_line=$(sudo /usr/sbin/ipmi-dcmi --get-system-power-statistics | sed -n 1p)
    if ! [[ "$first_line" =~ ^"Current Power" ]]; then
        echo "Unable to find 'Current Power' in the output of 'sudo /usr/sbin/ipmi-dcmi --get-system-power-statistics' command. Found $first_line instead">&2
        exit 1
    fi

    current_power_watts=$(echo $first_line |  awk '{print $4}')
    if [[ $current_power_watts -le 0 ]]; then
        echo "Current Power Watts is $current_power_watts, which is unexpected">&2
        exit 1
    fi
    
    exit 0
fi


# We deliberately sleep the full interval after the query: providers must be quick enough that their own runtime is
# negligible compared to the interval. If ipmi-dcmi is slow on a machine the effective interval grows and the
# sampling rate check of the base provider fails, which is wanted, as it surfaces a general problem with the setup.
# Should a deadline based schedule ever be needed, this compensates the query time:
#
#   next_ns=$(date +%s%N)
#   while true; do
#       ... query and echo ...
#       next_ns=$((next_ns + interval_ns))
#       remaining_ns=$((next_ns - $(date +%s%N)))
#       if [[ $remaining_ns -gt 0 ]]; then
#           sleep "$((remaining_ns / 1000000000)).$(printf '%09d' $((remaining_ns % 1000000000)))"
#       else
#           next_ns=$(date +%s%N) # query took longer than the interval. Restart instead of catching up with bursts
#       fi
#   done
while true; do
    current_power_watts=$(sudo /usr/sbin/ipmi-dcmi --get-system-power-statistics | head -1 | awk '{print $4}')
    echo "$(date +%s%6N) ${current_power_watts}" # timestamp after the query, when the value was received
    sleep "${interval_s}"
done
