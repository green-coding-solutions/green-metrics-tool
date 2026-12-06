#!/usr/bin/env bash
set -euo pipefail

# The install scripts used to clean up files from older GMT versions on every install. This cleanup now lives here.
# Run this once on every machine where GMT was installed before. Works on Linux and macOS.
#
# - lib/hardware_info_root.py and tools/cluster/maintenance.py: old unsafe copies from GMT v2.5.
#   The root owned versions now live in the GMT root bin dir
# - /etc/sudoers.d/green_coding_hardware_info and /etc/sudoers.d/ipmi_get_machine_energy_stat: old sudoers file names.
#   They are now named green-coding-hardware-info and green-coding-ipmi-get-machine-energy-stat

gmt_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

for file in \
    "${gmt_root}/lib/hardware_info_root.py" \
    "${gmt_root}/tools/cluster/maintenance.py" \
    /etc/sudoers.d/green_coding_hardware_info \
    /etc/sudoers.d/ipmi_get_machine_energy_stat; do
    # sudo test, as /etc/sudoers.d is typically not readable for normal users
    if sudo test -e "$file" || sudo test -L "$file"; then
        echo "Removing $file"
        sudo rm -f -- "$file"
    else
        echo "$file not present. Nothing to do."
    fi
done
