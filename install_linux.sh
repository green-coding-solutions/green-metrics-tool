#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname) != "Linux" ]]; then
  echo "Error: This script can only be run on Linux."
  exit 1
fi

# Refreshing repo metadata (apt/dnf update) must never hang indefinitely, so we cap it hard at 3 minutes.
# Installs are not capped overall, as they can legitimately take a while,
# but we still bound how long connecting to the repo may take.
repo_metadata_refresh_timeout_s=180
apt_connect_timeout_opts=(-o Acquire::http::ConnectTimeout=10 -o Acquire::https::ConnectTimeout=10)

# dnf's 'timeout' setting is applied per mirror connection attempt (like apt's ConnectTimeout),
# not to the overall download/install, so this is safe to use unconditionally.
dnf_connect_timeout_opts=(--setopt=timeout=10)

# zypper has no CLI flag for a connection-only timeout, so as a fallback we cap the whole
# invocation. Kept generous since it also covers the actual package install.
zypper_timeout_s=300

source lib/install_shared.sh # will parse opts immediately

if grep -q "Fedora" /etc/os-release; then
    distro=fedora
elif grep -q "openSUSE" /etc/os-release; then
    distro=opensuse
else
    distro=debian
fi

# Installs the given OS packages with the distro's package manager
# apt: --no-install-recommends keeps the install lean and fast. We only install what we explicitly need.
function install_os_packages() {
    case "$distro" in
        fedora) sudo dnf "${dnf_connect_timeout_opts[@]}" -y install "$@" ;;
        opensuse) sudo timeout "$zypper_timeout_s" zypper -n in "$@" ;;
        *) sudo apt-get "${apt_connect_timeout_opts[@]}" install -y --no-install-recommends "$@" ;;
    esac
}

# Adds parameters to the kernel command line. They only become active after a reboot.
# - Fedora / RHEL: via grubby
# - Debian / Ubuntu: via a drop-in file in /etc/default/grub.d/ per switch. /etc/default/grub itself
#   is never touched and uninstall.sh can revert the change by deleting the file
# Usage: add_kernel_cmdline_params NAME SWITCH "PARAM1 PARAM2 ..."
function add_kernel_cmdline_params() {
    local name="$1"
    local switch="$2"
    local params="$3"
    local sbin_path="${PATH}:/usr/local/sbin:/usr/sbin:/sbin" # Debian does not have sbin in the PATH of non-root users
    local grub_mkconfig_path=''

    print_message "Adding '${params}' to the kernel command line ..."

    if PATH="$sbin_path" command -v grubby &> /dev/null; then
        sudo grubby --update-kernel=ALL --args="${params}"
    elif PATH="$sbin_path" command -v update-grub &> /dev/null \
        && grub_mkconfig_path=$(PATH="$sbin_path" command -v grub-mkconfig) \
        && grep -qs 'default/grub.d' "$grub_mkconfig_path"; then
        sudo mkdir -p /etc/default/grub.d
        printf '# Added by the Green Metrics Tool install script (%s)\n# To revert delete this file and run: sudo update-grub\nGRUB_CMDLINE_LINUX_DEFAULT="${GRUB_CMDLINE_LINUX_DEFAULT} %s"\n' "$switch" "$params" | sudo tee "/etc/default/grub.d/99-green-metrics-tool-${name}.cfg"
        sudo update-grub
    else
        print_message "Could not find a supported tool to change the kernel command line (grubby or update-grub with /etc/default/grub.d support)." >&2
        print_message "Please add '${params}' to your kernel command line manually and re-run the install without ${switch}. See https://docs.green-coding.io/docs/cluster/installation/" >&2
        exit 1
    fi

    kernel_cmdline_changed=true
}

prepare_config

start_build_containers # runs in the background, see wait_for_build_containers

checkout_submodules

setup_python

if [[ $activate_scenario_runner == true ]] ; then
    # All OS packages are collected first and then installed in a single package manager call, as every call
    # has a fixed overhead (reading the package database, resolving, starting dpkg/rpm, possibly refreshing metadata).
    # Only if that combined install fails, we fall back to installing every optional group on its own,
    # so that we can still tell the user which feature failed and which switch skips it.
    print_message "Installing needed binaries for building ..."

    sensors_skip_hint='You can add -S to the install script to skip installing lm_sensors. However cluster mode and temperature reporters will not work then.'
    nvidia_skip_hint='Please remove --nvidia-gpu flag and install manually'
    msr_skip_hint="If you do not plan to use RAPL you can skip the installation by appending '-R'"
    ipmi_skip_hint="If you do not plan to use IPMI you can skip the installation by appending '-i'"

    # Optional package groups. Package lists are space separated (package names never contain spaces).
    # Fatal groups abort the install if they cannot be installed, non fatal ones only print a message.
    optional_package_groups=()
    declare -A group_packages=()
    declare -A group_fatal=()
    declare -A group_fail_message=()

    # Usage: add_package_group SWITCH NAME "PACKAGES" FATAL "FAIL MESSAGE"
    # The group is only added if SWITCH is true. Returns 0 in any case, so it is safe under set -e
    function add_package_group() {
        [[ $1 == true ]] || return 0
        local name="$2"
        optional_package_groups+=("$name")
        group_packages["$name"]="$3"
        group_fatal["$name"]="$4"
        group_fail_message["$name"]="$5"
    }

    case "$distro" in
        fedora)
            base_packages=(stress-ng lshw libcurl-devel)
            add_package_group "$install_tinyproxy" tinyproxy 'tinyproxy' true 'Failed to install tinyproxy'
            add_package_group "$install_sensors" sensors 'glib2 glib2-devel lm_sensors lm_sensors-devel' true "Failed to install lm_sensors lm_sensors-devel; ${sensors_skip_hint}"
            add_package_group "$install_nvidia_toolkit_headers" nvidia 'libnvidia-ml cuda-nvml-devel-12-9' true "Failed to install nvidia toolkit headers; ${nvidia_skip_hint}"
            add_package_group "$install_msr_tools" msr 'msr-tools' true "Failed to install msr-tools; ${msr_skip_hint}"
            add_package_group "$install_ipmi" ipmi 'freeipmi ipmitool' true "Failed to install IPMI tools. Please try to install manually ... ${ipmi_skip_hint}"
            ;;
        opensuse)
            if [[ $install_nvidia_toolkit_headers == true ]]; then
                print_message "Installing the nvidia toolkit headers is not supported on openSUSE by the install script; ${nvidia_skip_hint}" >&2
                exit 1
            fi
            base_packages=(stress-ng lshw libcurl-devel)
            add_package_group "$install_tinyproxy" tinyproxy 'tinyproxy' true 'Failed to install tinyproxy'
            add_package_group "$install_sensors" sensors 'glib2-tools glib2-devel sensors libsensors4-devel' false 'Failed to install sensors libsensors4-devel; continuing without Sensors.'
            add_package_group "$install_msr_tools" msr 'msr-tools' false 'Failed to install msr-tools; continuing without RAPL.'
            add_package_group "$install_ipmi" ipmi 'freeipmi ipmitool' true "Failed to install IPMI tools. Please try to install manually ... ${ipmi_skip_hint}"
            ;;
        *)
            base_packages=(libglib2.0-0 libglib2.0-dev pkg-config stress-ng lshw libcurl4-openssl-dev)
            add_package_group "$install_tinyproxy" tinyproxy 'tinyproxy' true 'Failed to install tinyproxy'
            add_package_group "$install_sensors" sensors 'lm-sensors libsensors-dev' true "Failed to install lm-sensors libsensors-dev; ${sensors_skip_hint}"
            add_package_group "$install_nvidia_toolkit_headers" nvidia 'libnvidia-ml-dev' true "Failed to install nvidia toolkit headers; ${nvidia_skip_hint}"
            add_package_group "$install_msr_tools" msr 'msr-tools' true "Failed to install msr-tools; ${msr_skip_hint}"
            add_package_group "$install_ipmi" ipmi 'freeipmi-tools ipmitool' true "Failed to install IPMI tools. Please try to install manually ... ${ipmi_skip_hint}"
            ;;
    esac

    # Refresh repo metadata exactly once
    if [[ $distro == fedora ]]; then
        if [[ $install_nvidia_toolkit_headers == true ]]; then
            print_message "Adding nvidia cuda repository"
            curl --connect-timeout 10 -O https://developer.download.nvidia.com/compute/cuda/repos/fedora$(rpm -E %fedora)/x86_64/cuda-fedora$(rpm -E %fedora).repo
            sudo mv cuda-fedora$(rpm -E %fedora).repo /etc/yum.repos.d/
            sudo timeout "$repo_metadata_refresh_timeout_s" dnf "${dnf_connect_timeout_opts[@]}" makecache
        fi
    elif [[ $distro == debian ]]; then
        sudo timeout "$repo_metadata_refresh_timeout_s" apt-get update
    fi

    all_packages=("${base_packages[@]}")
    for group in "${optional_package_groups[@]}"; do
        read -ra group_package_list <<< "${group_packages[$group]}"
        all_packages+=("${group_package_list[@]}")
    done

    if ! install_os_packages "${all_packages[@]}"; then
        print_message "Installing all packages at once failed. Retrying package groups one by one to find the culprit ..."
        install_os_packages "${base_packages[@]}" # fails the install via set -e
        for group in "${optional_package_groups[@]}"; do
            read -ra group_package_list <<< "${group_packages[$group]}"
            if ! install_os_packages "${group_package_list[@]}"; then
                print_message "${group_fail_message[$group]}" >&2
                if [[ ${group_fatal[$group]} == true ]]; then
                    exit 1
                fi
            fi
        done
    fi

    if [[ $install_tinyproxy == true ]] ; then
        sudo systemctl stop tinyproxy
        sudo systemctl disable tinyproxy
    fi

    if [[ $install_nvidia_toolkit_headers == true && $distro == fedora ]]; then
        sudo ln -s /usr/lib64/libnvidia-ml.so.1 /usr/lib64/libnvidia-ml.so
    fi

    print_message "Building C libs"
    make -B -j "$(cpu_count)" -C "lib/c" # -B: always rebuild, stale or empty .o files would otherwise be considered up to date

    build_binaries


    if [[ $build_sgx == true ]] ; then
        print_message "Building sgx binaries"
        make -C lib/sgx-software-enable
        mv lib/sgx-software-enable/sgx_enable tools/
        rm lib/sgx-software-enable/sgx_enable.o
    fi

    print_message "Enabling cache cleanup without sudo via sudoers entry"
    sysctl_path=$(realpath "/usr/sbin/sysctl")
    check_file_permissions "$sysctl_path"
    echo "${USER} ALL=(ALL) NOPASSWD:${sysctl_path} -w vm.drop_caches=3" | sudo tee /etc/sudoers.d/green-coding-drop-caches
    sudo chmod 400 /etc/sudoers.d/green-coding-drop-caches

    if [[ $add_ssh_login_banner == true ]] ; then
        print_message "Installing login warning that shows when a measurement is running"
        sudo cp -f "${PWD}/tools/gmt-measurement-running-warning.sh" /etc/profile.d/gmt-measurement-running-warning.sh
        sudo chown 0:0 /etc/profile.d/gmt-measurement-running-warning.sh
        sudo chmod 644 /etc/profile.d/gmt-measurement-running-warning.sh
    fi

    print_message "Setting the cluster maintenance.py file to be owned by root"
    check_file_permissions $(realpath "/usr/bin/python3") # since it will be called later with this interpreter, we need to check if that is ok
    # we do not expose this sudoers entry here as it is only for cluster mode. Thus we want to reduce possible attack surface in case of bugs
    sudo cp -f "${PWD}/tools/cluster/maintenance_original.py" "${gmt_root_bin_dir}/maintenance.py"

    # using chown with UID:GID as names could be remapped and 0 is safe and also cross-platform (wheel in macos)
    sudo chown 0:0 "${gmt_root_bin_dir}/maintenance.py"
    sudo chmod 755 "${gmt_root_bin_dir}/maintenance.py"
    # delete old unsafe file from GMT v2.5
    sudo rm -f "${PWD}/tools/cluster/maintenance.py"

    # msr-tools and the IPMI packages are installed together with all other OS packages above
    if [[ $install_ipmi == true ]] ; then
        {
            print_message "Adding IPMI to sudoers file"
            ipmi_dcmi_path=$(realpath "/usr/sbin/ipmi-dcmi")
            check_file_permissions "$ipmi_dcmi_path"
            echo "${USER} ALL=(ALL) NOPASSWD:${ipmi_dcmi_path} --get-system-power-statistics" | sudo tee /etc/sudoers.d/green-coding-ipmi-get-machine-energy-stat
            sudo chmod 400 /etc/sudoers.d/green-coding-ipmi-get-machine-energy-stat
            # remove old file name
            sudo rm -f /etc/sudoers.d/ipmi_get_machine_energy_stat
        } || {
            print_message "Failed to configure IPMI tools. Please try to configure manually ..." >&2
            print_message "If you do not plan to use IPMI you can skip the installation by appending '-i'" >&2
            exit 1
        }

    fi
fi

if ! findmnt -n -o FSTYPE /tmp | grep tmpfs && [[ $ask_tmpfs == true ]]; then
    read -p "We strongly recommend mounting /tmp on a tmpfs. Do you want to do that? (y/N)" tmpfs
    if [[ "$tmpfs" == "Y" || "$tmpfs" == "y" ]] ; then
        if [[ $distro == fedora ]]; then
            sudo systemctl unmask --now tmp.mount
        elif [[ $distro == opensuse ]]; then
            print_message "Please mount /tmp manually as tmpfs. GMT cannot handle this in the install script" >&2
            exit 1
        else
            sudo systemctl enable /usr/share/systemd/tmp.mount
        fi
        reboot_echo_flag=true
    fi
fi

if [[ $kernel_fixed_frequency == true ]]; then
    add_kernel_cmdline_params 'fixed-frequency' '--kernel-fixed-frequency' 'intel_pstate=disable acpi=force'
    print_message "Note: This only disables intel_pstate so that the acpi-cpufreq driver with the userspace governor can be used. To actually fix the frequency set the governor and frequency after boot, e.g. via a systemd service. See https://docs.green-coding.io/docs/cluster/installation/#benchmarking-machines"
fi

if [[ $kernel_int_pln_enable == true ]]; then
    if ! grep -qw pln /proc/cpuinfo || ! grep -qw pts /proc/cpuinfo; then
        print_message "Warning: Your CPU does not report both the 'pln' and 'pts' flags in /proc/cpuinfo. int_pln_enable will have no effect on this machine."
    fi
    add_kernel_cmdline_params 'int-pln-enable' '--kernel-int-pln-enable' 'int_pln_enable'
fi

if [[ $kernel_no_smt == true ]]; then
    add_kernel_cmdline_params 'no-smt' '--kernel-no-smt' 'nosmt'
fi

# Creates or updates the GMT cgroup delegation drop-in from the template.
# The file name is GMT specific, so we fully own it and overwrite any existing (e.g. outdated) version
function write_cgroup_delegation_file() {
    sudo mkdir -p "$(dirname "$cgroup_delegation_file")"
    sudo cp -f "$cgroup_delegation_template" "$cgroup_delegation_file"
    sudo chown 0:0 "$cgroup_delegation_file"
    sudo chmod 644 "$cgroup_delegation_file"
    sudo systemctl daemon-reload
    cgroup_delegation_reboot_echo_flag=true
}

# By default systemd only delegates the memory and pids cgroup controllers to user sessions.
# GMT needs cpu (and io) also when running with root docker, as it captures its own overhead via cpu_utilization_cgroup_system etc.
# See https://rootlesscontaine.rs/getting-started/common/cgroup2/#enabling-cpu-cpuset-and-io-delegation
if [[ $activate_scenario_runner == true ]] && { [[ $ask_cgroup_delegation == true ]] || [[ $setup_cgroup_delegation == true ]]; }; then
    cgroup_delegation_template="${PWD}/tools/systemd/green-coding-cgroup-delegation.conf"
    cgroup_delegation_file='/etc/systemd/system/user@.service.d/green-coding-cgroup-delegation.conf'
    user_service_controllers_file="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers"

    if [[ ! -f /sys/fs/cgroup/cgroup.controllers ]] || ! command -v systemctl > /dev/null 2>&1; then
        print_message "System is not running systemd with cgroup v2. Skipping cgroup controller delegation."
    elif sudo cmp -s "$cgroup_delegation_template" "$cgroup_delegation_file"; then
        print_message "cgroup controller delegation is already set up via ${cgroup_delegation_file}"
    elif sudo test -e "$cgroup_delegation_file"; then
        # A differing GMT managed file exists (e.g. outdated or locally changed). It was set up by GMT before, so refresh it
        # without asking. This must come before the controllers check, as the current session still reflects the old file.
        print_message "Updating cgroup controller delegation in ${cgroup_delegation_file}"
        write_cgroup_delegation_file
    elif [[ -f "$user_service_controllers_file" ]] \
        && grep -qw cpu "$user_service_controllers_file" \
        && grep -qw cpuset "$user_service_controllers_file" \
        && grep -qw io "$user_service_controllers_file"; then
        print_message "cpu, cpuset and io cgroup controllers are already delegated to user sessions. Skipping cgroup controller delegation."
    else
        if [[ $ask_cgroup_delegation == true ]]; then
            read -p "GMT needs the cpu, cpuset and io cgroup controllers delegated to user sessions to capture its own overhead. Do you want to set this up via ${cgroup_delegation_file}? (y/N) : " cgroup_delegation_input
            if [[ "$cgroup_delegation_input" == "Y" || "$cgroup_delegation_input" == "y" ]] ; then
                setup_cgroup_delegation=true
            fi
        fi

        if [[ $setup_cgroup_delegation == true ]]; then
            print_message "Setting up cgroup controller delegation via ${cgroup_delegation_file}"
            write_cgroup_delegation_file
        fi
    fi
fi

if [[ $install_cluster_client_service == true ]]; then
    if [[ $activate_scenario_runner != true ]]; then
        print_message "--cluster-client-service requires the ScenarioRunner to be activated" >&2
        exit 1
    fi
    if ! command -v systemctl > /dev/null 2>&1; then
        print_message "--cluster-client-service requires systemd" >&2
        exit 1
    fi

    print_message "Installing green-coding-client systemd user service for cluster mode"
    cluster_client_service_file="${HOME}/.config/systemd/user/green-coding-client.service"
    mkdir -p "$(dirname "$cluster_client_service_file")"

    # Only needed for the python docker package to find the socket when docker runs in non standard locations like rootless mode.
    # In root mode this socket does not exist and setting DOCKER_HOST would break the client.
    docker_host_env=''
    if [[ -S "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/docker.sock" ]]; then
        docker_host_env='Environment="DOCKER_HOST=unix://%t/docker.sock"'
    fi

    # The file name is GMT specific, so we fully own it and overwrite any existing (e.g. outdated) version
    cat > "$cluster_client_service_file" <<EOF
# Installed by the Green Metrics Tool install script (install_linux.sh --cluster-client-service)
# This file is fully managed by GMT: install_linux.sh overwrites it and uninstall.sh removes it, regardless of local changes.
[Unit]
Description=The Green Metrics Client Service
After=docker.target

[Service]
Type=simple
WorkingDirectory=${PWD}/
ExecStart="${PWD}/.venv/bin/python3" "${PWD}/cron/client.py"
# Stdout not logged by default as it can create noise
# Stderr is already line bufferd in python anyway
# If you experience errors you can switch for debugging to python3 -u for no block buffering and log stdout
StandardOutput=null
StandardError=journal
Restart=always
RestartSec=30s
TimeoutStopSec=600
KillSignal=SIGINT
RestartKillSignal=SIGINT
FinalKillSignal=SIGKILL
# systemd only enables the io cgroup controller when a unit requests it (DefaultIOAccounting=no).
# GMT needs io.stat of its own cgroup to capture its overhead via disk_io_cgroup_system.
# Only effective if io is delegated to user@.service (see /etc/systemd/system/user@.service.d/green-coding-cgroup-delegation.conf)
IOAccounting=yes
${docker_host_env}

[Install]
WantedBy=default.target
EOF

    # The client must run even if the user is not logged in
    sudo loginctl enable-linger "$USER"
    systemctl --user daemon-reload
    systemctl --user enable green-coding-client
fi

wait_for_build_containers

finalize
