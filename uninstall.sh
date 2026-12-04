#!/usr/bin/env bash
set -euo pipefail

echo "Please note that this script does not remove pre-requisites like gcc, docker, curl etc. as it does not want to alter the system state"

function uninstall_python() {
    python3 -m pip uninstall -y -r requirements.txt
    python3 -m pip uninstall -y -r requirements-dev.txt
    python3 -m pip uninstall -y -r docker/requirements.txt
    python3 -m pip uninstall -y -r metric_providers/psu/energy/ac/xgboost/machine/model/requirements.txt
}

# The install switches --kernel-fixed-frequency, --kernel-int-pln-enable and --kernel-no-smt add parameters to the kernel
# command line. These might be wanted independently of GMT, so we never revert them without confirmation.
# Usage: revert_kernel_cmdline_params NAME SWITCH "PARAM1 PARAM2 ..."
function revert_kernel_cmdline_params() {
    local name="$1"
    local switch="$2"
    local params="$3"
    local sbin_path="${PATH}:/usr/local/sbin:/usr/sbin:/sbin" # Debian does not have sbin in the PATH of non-root users
    local dropin_file="/etc/default/grub.d/99-green-metrics-tool-${name}.cfg"
    local found=false
    local grubby_args=''
    local remove_params=''

    if [[ -f "$dropin_file" ]]; then
        found=true
    elif PATH="$sbin_path" command -v grubby &> /dev/null; then
        grubby_args=$(sudo grubby --info=DEFAULT | grep '^args=' | tr -d '"' | sed 's/^args=//' || true)
        # Only offer to remove the params that are still present, as the user might have removed some manually
        local present_params=''
        for param in $params; do
            if [[ " ${grubby_args} " == *" ${param} "* ]]; then
                present_params="${present_params:+${present_params} }${param}"
            fi
        done
        if [[ -n "$present_params" ]]; then
            found=true
            params="$present_params"
        fi
    fi

    if [[ $found == false ]]; then
        return
    fi

    echo ""
    echo "Your kernel command line contains '${params}', which the GMT install script sets with ${switch}."
    read -p "Do you want to remove it from the kernel command line? This requires a reboot. (y/N) : " remove_params
    if [[ "$remove_params" == "Y" || "$remove_params" == "y" ]] ; then
        if [[ -f "$dropin_file" ]]; then
            sudo rm -f "$dropin_file"
            sudo update-grub
        else
            sudo grubby --update-kernel=ALL --remove-args="${params}"
        fi
        echo "Removed '${params}' from the kernel command line. Please reboot your system to apply."
    elif [[ -f "$dropin_file" ]]; then
        echo "Kernel command line left unchanged. To revert it later delete ${dropin_file} and run: sudo update-grub"
    else
        echo "Kernel command line left unchanged. To revert it later run: sudo grubby --update-kernel=ALL --remove-args=\"${params}\""
    fi
}

# Resolve the physical path of this script, following symlinks.
script_path="$(realpath -- "${BASH_SOURCE[0]}")"
script_dir="$(dirname -- "$script_path")"

# Move into the GMT main directory if this script is called from somewhere else
cd "$script_dir"

# Remove the GMT managed systemd files first. The client service must be stopped while its dependencies (.venv, docker) still exist
# and this must not be skipped if a later cleanup step fails under set -e
if [[ $(uname) == "Linux" ]]; then
    # Both files have GMT specific names and are fully managed by GMT, so they are removed regardless of local changes
    cluster_client_service_file="${HOME}/.config/systemd/user/green-coding-client.service"
    if [[ -e "$cluster_client_service_file" ]]; then
        echo "Removing green-coding-client systemd user service"
        systemctl --user disable --now green-coding-client || true
        rm -f "$cluster_client_service_file"
        systemctl --user daemon-reload || true
    fi

    cgroup_delegation_file='/etc/systemd/system/user@.service.d/green-coding-cgroup-delegation.conf'
    if sudo test -e "$cgroup_delegation_file"; then
        echo "Removing cgroup controller delegation ${cgroup_delegation_file}"
        sudo rm -f "$cgroup_delegation_file"
        sudo rmdir --ignore-fail-on-non-empty "$(dirname "$cgroup_delegation_file")" || true
        sudo systemctl daemon-reload || true
        echo "Please log out and back in (or reboot) for the removed cgroup controller delegation to take effect."
    fi
fi

rm -rf venv
rm -rf .venv

docker rm -f green-coding-gunicorn-container
docker rm -f green-coding-nginx-container
docker rm -f green-coding-postgres-container
docker rm -f green-coding-redis-container
docker rmi -f nginx
docker rmi -f green-metrics-tool-test-test-green-coding-gunicorn
docker rmi -f green-metrics-tool-green-coding-gunicorn
docker rmi -f redis:alpine
docker rmi -f martizih/kaniko:slim
docker rmi -f postgres:18
docker volume rm green-metrics-tool_green-coding-redis-data
docker volume rm green-metrics-tool_green-coding-shared-sockets

read -p "Do you also want to remove the database with your data? (y/N) : " remove_db
if [[  "$remove_db" == "Y" || "$remove_db" == "y" ]] ; then
    docker volume rm green-metrics-tool_green-coding-postgres-data
fi

docker system prune --volumes

echo 'Removing sudoers.d entries'
# autocomplete might not find files and thus throw an error. We want to capture that
sudo rm -f /etc/sudoers.d/green_coding* || true # legacy / macOS
sudo rm -f /etc/sudoers.d/green-coding* || true # Linux


if [[ $(uname) == "Linux" ]]; then
    sudo rm -f /etc/profile.d/gmt-measurement-running-warning.sh || true

    revert_kernel_cmdline_params 'fixed-frequency' '--kernel-fixed-frequency' 'intel_pstate=disable acpi=force'
    revert_kernel_cmdline_params 'int-pln-enable' '--kernel-int-pln-enable' 'int_pln_enable'
    revert_kernel_cmdline_params 'no-smt' '--kernel-no-smt' 'nosmt'

    if cat /etc/os-release | grep -q "Fedora"; then
        sudo dnf -y remove msr-tools lm_sensors lm_sensors-devel glib2 glib2-devel tinyproxy stress-ng lshw ipmitool
    elif cat /etc/os-release | grep -q "openSUSE"; then
        sudo zypper rm -n msr-tools sensors libsensors4-devel glib2-tools glib2-devel tinyproxy stress-ng lshw freeipmi ipmitool
    else
        sudo apt remove -y msr-tools lm-sensors libsensors-dev libglib2.0-0 libglib2.0-dev tinyproxy stress-ng lshw freeipmi-tools ipmitool
    fi

    read -p "Do you also want to remove pre-install requirements (curl git make gcc python3 python3-devel)? (y/N) : " pre_install
    if [[  "$pre_install" == "Y" || "$pre_install" == "y" ]] ; then
        if cat /etc/os-release | grep -q "Fedora"; then
            sudo dnf remove -y git make gcc python3 python3-devel curl
        elif cat /etc/os-release | grep -q "openSUSE"; then
            sudo zypper rm -n git make gcc python313 python313-pip python313-virtualenv curl
        else
            sudo apt remove -y git make gcc python3 python3-pip python3-venv curl
        fi
    fi

    read -p "Do you also want to remove pre-install requirements (docker)? (y/N) : " pre_docker
    if [[  "$pre_docker" == "Y" || "$pre_docker" == "y" ]] ; then
        if cat /etc/os-release | grep -q "Fedora"; then
            sudo dnf remove -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
        elif cat /etc/os-release | grep -q "openSUSE"; then
            sudo zypper rm -n docker docker-compose docker-compose-switch
        else
            sudo apt remove -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
        fi
    fi
fi


# Safety checks before recursive deletion.
if [[ -z "$script_dir" || "$script_dir" == "/" || "$script_dir" == "." ]]; then
    echo "Refusing to delete unsafe directory: '$script_dir'" >&2
    exit 1
fi

echo "Removing: $script_dir"
rm -rf -- "$script_dir"
