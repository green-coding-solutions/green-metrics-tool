#!/usr/bin/env bash
set -euo pipefail

GREEN='\033[0;32m'
NC='\033[0m' # No Color

db_pw=''
api_url=''
metrics_url=''
elephant_url=''
tz=''
ask_scenario_runner=true
activate_scenario_runner=true
ask_eco_ci=true
activate_eco_ci=false
ask_power_hog=true
activate_power_hog=false
ask_software_view=true
activate_software_view=false
ask_carbon_db=true
activate_carbon_db=false
ask_ai_optimisations=true
activate_ai_optimisations=false
build_docker_containers=true
install_python_packages=true
install_tinyproxy=true
modify_hosts=true
ask_tmpfs=true
install_ipmi=true
install_sensors=true
build_sgx=true
install_msr_tools=true
# The system site packages are only an option to choose if you are in temporary VMs anyway
# Not recommended for classical developer system
use_system_site_packages=false
reboot_echo_flag=false
enable_ssl=true
ask_ssl=true
cert_key=''
cert_file=''
enterprise=false
ask_ping=true
force_send_ping=false
install_nvidia_toolkit_headers=false
disable_path_security_checks=false
ee_branch=''
ask_elephant=true
skip_submodules=false
add_ssh_login_banner=false
kernel_fixed_frequency=false
kernel_int_pln_enable=false
kernel_no_smt=false
kernel_cmdline_changed=false
ask_cgroup_delegation=true
setup_cgroup_delegation=false
cgroup_delegation_reboot_echo_flag=false
install_cluster_client_service=false
# The host pip install fills this cache and the gunicorn docker build reads from it (see docker/Dockerfile-gunicorn).
# This is the default pip cache location on Linux. On macOS pip defaults to ~/Library/Caches/pip, so we pass it
# explicitly to the pip calls below to use the same location on all platforms.
gmt_pip_cache_dir="${PIP_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/pip}"
# Must be absolute: compose resolves a relative additional_contexts path against docker/, while mkdir and pip resolve it
# against the current directory (the repo root, as the install scripts are run from there)
if [[ $gmt_pip_cache_dir != /* ]]; then
    gmt_pip_cache_dir="${PWD}/${gmt_pip_cache_dir}"
fi

function print_message {
    echo ""
    echo "$1"
}

function generate_random_password() {
    local length=$1
    LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c "$length"
    echo
}

function check_python_version() {
    if ! python3 -c "import sys; exit(1) if (sys.version_info.major, sys.version_info.minor) < (3, 12) else exit(0)"; then
        echo 'Python version is NOT greater than or equal to 3.12. GMT requires Python 3.12 at least. Please upgrade your Python version.'
        exit 1
    fi
}

# The gunicorn docker build reads the host pip cache. Compiled wheels are specific to the python version (e.g. cp315),
# so the docker build can only reuse them if the host python has the same major.minor version as the docker image.
# A mismatch is not an error: the docker build then just downloads the missing wheels itself and is slower.
# Only checked when the containers are built (no -B)
function check_python_version_matches_docker() {
    if [[ $build_docker_containers != true ]]; then
        return
    fi

    local docker_python_version
    docker_python_version=$(sed -n 's/^FROM python:\([0-9]*\.[0-9]*\).*/\1/p' docker/Dockerfile-gunicorn | head -n 1)
    if [[ -z $docker_python_version ]]; then
        echo 'Error: Could not determine the python version from the FROM line in docker/Dockerfile-gunicorn' >&2
        exit 1
    fi

    local host_python_version
    host_python_version=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
    if [[ $host_python_version != "$docker_python_version" ]]; then
        echo "Warning: Your python3 is version ${host_python_version}, but the GMT docker containers use python ${docker_python_version}." >&2
        echo "The docker build reuses the pip cache of the host, which only fully works if both versions match." >&2
        echo "The install will continue, but the docker build will be slower. Install python ${docker_python_version} to speed it up." >&2
        echo "Continuing in 5 seconds ..." >&2
        sleep 5
    fi
}

# This function:
# - Checks wether a file is owned root:root (0:0)
# - Wheter a file or any part of the path is a symlink
# - Wether the file is public writeable
# - If any ACLs are set which might change writeablity
# This is done in order to make sure that the sudoers entry we create and the root executable files
# are in safe locations that cannot be tempered with
# Typically everything in /usr /bin /sbin etc. should be safe anyway, but we double check
function check_file_permissions() {
    local path="$1"

    if [[ $disable_path_security_checks == true ]]; then
        echo "Skipping security check of path $path"
        return 0
    fi

    echo "Checking security of $path"

    if [ ! -e "$path" ]; then
        echo "Path '$path' does not exist."
        return 1
    fi

    if [ -L "$path" ]; then
        echo "Path '$path' is a symbolic link. This is not allowed."
        return 1
    fi

    # Determine stat commands based on OS
    local path_owner path_mode

    if [[ $(uname) == "Darwin" ]]; then
        if ls -lde "$path" | grep -q '^.\{10\}\+ '; then
            echo "Path '$path' has an ACL. Unsafe!"
            return 1
        fi

        # Numeric mode
        path_owner=$(stat -f %u "$path")
        path_group=$(stat -f %g "$path")
        path_mode=$(stat -f %Lp "$path")
    else
        path_owner=$(stat -c %u "$path")
        path_group=$(stat -c %g "$path")
        path_mode=$(stat -c %a "$path")
        # Check ACLs
        if getfacl -c "$path" 2>/dev/null | awk '!/^#|^user::|^group::|^other::/' | grep -q .; then
            echo "Path '$path' has an ACL. Unsafe!"
            return 1
        fi
    fi

    # Check ownership
    if [[ "$path_owner" != "0" ]]; then
        echo "Path '$path' is not owned by UID 0."
        return 1
    fi

    if [[ "$path_group" != "0" ]]; then
        echo "Path '$path' group not GID 0"
        return 1
    fi

     # first converts possible octal number to decimal, than takes last 3 digits in case number is longer
     # apparently some older versions of macOs can return a path_mode that is longer
     # But even on linux for instance /tmp will return 1777 .. so in any case we must only take the last 3
    local path_perm_numeric=$((10#${path_mode: -3}))
    local path_other=$(( path_perm_numeric % 10 ))

    if (( path_other & 2 )); then
        echo "Path '$path' is writable by others. Unsafe!"
        return 1
    fi

    if [[ "$path" != "/" ]]; then
        local path_parent="$(dirname "$path")" # we do not resolve as we want to check every step for a symlink
        check_file_permissions "$path_parent" || return 1
    fi

    return 0
}

BACKUP_DIR=".config_backups"

function rotate_backup() {
    local file="$1"
    local max_backups=10
    local backup_file="${BACKUP_DIR}/${file}.backup"

    print_message "Rotating backups for ${file}"

    mkdir -p "$(dirname "$backup_file")"

    # Delete oldest
    if [ -f "${backup_file}.${max_backups}" ]; then
        echo "Removing file that exceeds max_backup of ${max_backups} ..."
        rm -f "${backup_file}.${max_backups}"
    fi

    # Shift existing backups (9 -> 10, 8 -> 9, ..., 1 -> 2)
    for ((i=max_backups-1; i>=1; i--)); do
        if [ -f "${backup_file}.${i}" ]; then
            mv "${backup_file}.${i}" "${backup_file}.$((i+1))"
        fi
    done

    # Move current backup (if exists) to .1
    if [ -f "${backup_file}" ]; then
        mv "${backup_file}" "${backup_file}.1"
    fi
}


function copy_backup() {
    local file="$1"
    rotate_backup "$file"
    local example_file="${file}.example"
    local backup_file="${BACKUP_DIR}/${file}.backup"

    if [[ ! -f "$example_file" ]]; then
        echo "Error: Example file ${example_file} does not exist"
        return 1
    fi

    if [[ -f "$file" ]]; then
        print_message "Backing up existing ${file} to ${backup_file}"
        mkdir -p "$(dirname "$backup_file")"
        cp "$file" "$backup_file"
    fi

    cp "$example_file" "$file"
}

# Edits a file "in place" without sed -i. sed -i writes a temp file next to the target and
# renames it over the target, which fails with "Device or resource busy" when the target is a
# bind-mounted file (e.g. in VMs / containers). Here the output is written back into the existing
# file instead, so no rename happens. Also avoids the GNU vs. BSD (macOS) sed -i syntax difference.
# Usage: sed_inplace [sed args ...] FILE
function sed_inplace() {
    local file="${@: -1}"
    local tmp_file
    tmp_file="$(mktemp)"
    sed "${@:1:$#-1}" "$file" > "$tmp_file" || { rm -f "$tmp_file"; return 1; }
    cat "$tmp_file" > "$file"
    rm -f "$tmp_file"
}

# Escapes a string for use as the replacement of a sed s|...|...| command: \, & and the | delimiter are special there.
# Without this e.g. a password or path containing & would be replaced by the matched placeholder.
# Usage: sed_inplace -e "s|PLACEHOLDER|$(sed_escape_replacement "$value")|" FILE
function sed_escape_replacement() {
    printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

function prepare_config() {

    print_message "Updating compose.yml with current path ..."
    copy_backup docker/compose.yml
    sed_inplace -e "s|PATH_TO_GREEN_METRICS_TOOL_REPO|$(sed_escape_replacement "$PWD")|" docker/compose.yml
    sed_inplace -e "s|PLEASE_CHANGE_THIS|$(sed_escape_replacement "$db_pw")|" docker/compose.yml
    sed_inplace -e "s|__TZ__|$(sed_escape_replacement "$tz")|g" docker/compose.yml
    # Must exist, otherwise docker compose build fails on the missing additional_contexts directory
    mkdir -p "$gmt_pip_cache_dir"
    # The placeholder is single quoted in compose.yml.example. Inside a single quoted YAML string only ' needs escaping (as '')
    sed_inplace -e "s|__GMT_PIP_CACHE_DIR__|$(sed_escape_replacement "${gmt_pip_cache_dir//\'/\'\'}")|" docker/compose.yml

    print_message "Updating config.yml with new password ..."
    copy_backup config.yml
    sed_inplace -e "s|PLEASE_CHANGE_THIS|$(sed_escape_replacement "$db_pw")|" config.yml

    print_message "Updating project with provided URLs ..."

    sed_inplace -e "s|__API_URL__|$(sed_escape_replacement "$api_url")|" config.yml
    sed_inplace -e "s|__METRICS_URL__|$(sed_escape_replacement "$metrics_url")|" config.yml

    local host_metrics_url=`echo $metrics_url | sed -E 's/^\s*.*:\/\///g'`
    local host_metrics_url=${host_metrics_url%:*}
    local host_api_url=`echo $api_url | sed -E 's/^\s*.*:\/\///g'`
    local host_api_url=${host_api_url%:*}

    copy_backup docker/nginx/api.conf
    sed_inplace -e "s|__API_URL__|$(sed_escape_replacement "$host_api_url")|" docker/nginx/api.conf

    copy_backup docker/nginx/block-and-redirect.conf
    sed_inplace -e "s|__API_URL__|$(sed_escape_replacement "$host_api_url")|" docker/nginx/block-and-redirect.conf
    sed_inplace -e "s|__METRICS_URL__|$(sed_escape_replacement "$host_metrics_url")|" docker/nginx/block-and-redirect.conf

    copy_backup docker/nginx/frontend.conf
    sed_inplace -e "s|__METRICS_URL__|$(sed_escape_replacement "$host_metrics_url")|" docker/nginx/frontend.conf

    copy_backup frontend/js/helpers/config.js
    sed_inplace -e "s|__API_URL__|$(sed_escape_replacement "$api_url")|" frontend/js/helpers/config.js
    sed_inplace -e "s|__METRICS_URL__|$(sed_escape_replacement "$metrics_url")|" frontend/js/helpers/config.js
    sed_inplace -e "s|__ELEPHANT_URL__|$(sed_escape_replacement "$elephant_url")|" frontend/js/helpers/config.js

    if [[ $activate_scenario_runner == true ]]; then
        sed_inplace -e "s|__ACTIVATE_SCENARIO_RUNNER__|true|" frontend/js/helpers/config.js
        sed_inplace -e "s|activate_scenario_runner:.*$|activate_scenario_runner: True|" config.yml
    else
        sed_inplace -e "s|__ACTIVATE_SCENARIO_RUNNER__|false|" frontend/js/helpers/config.js
    fi

    if [[ $activate_eco_ci == true ]]; then
        sed_inplace -e "s|__ACTIVATE_ECO_CI__|true|" frontend/js/helpers/config.js
        sed_inplace -e "s|activate_eco_ci:.*$|activate_eco_ci: True|" config.yml
    else
        sed_inplace -e "s|__ACTIVATE_ECO_CI__|false|" frontend/js/helpers/config.js
    fi


    if [[ $enterprise == true ]]; then
        sed_inplace -e "s|#EE-ONLY#||" docker/compose.yml
        sed_inplace -e "s|ee_token:.*$|ee_token: $(sed_escape_replacement "$ee_token")|" config.yml
    fi

    if [[ $activate_power_hog == true ]]; then
        sed_inplace -e "s|__ACTIVATE_POWER_HOG__|true|" frontend/js/helpers/config.js
        sed_inplace -e "s|activate_power_hog:.*$|activate_power_hog: True|" config.yml
    else
        sed_inplace -e "s|__ACTIVATE_POWER_HOG__|false|" frontend/js/helpers/config.js
    fi
    if [[ $activate_carbon_db == true ]]; then
        sed_inplace -e "s|__ACTIVATE_CARBON_DB__|true|" frontend/js/helpers/config.js
        sed_inplace -e "s|activate_carbon_db:.*$|activate_carbon_db: True|" config.yml
    else
        sed_inplace -e "s|__ACTIVATE_CARBON_DB__|false|" frontend/js/helpers/config.js
    fi

    if [[ $activate_software_view == true ]]; then
        sed_inplace -e "s|__ACTIVATE_SOFTWARE_VIEW__|true|" frontend/js/helpers/config.js
        sed_inplace -e "s|activate_software_view:.*$|activate_software_view: True|" config.yml
    else
        sed_inplace -e "s|__ACTIVATE_SOFTWARE_VIEW__|false|" frontend/js/helpers/config.js
    fi


    # Activating AI Optimisations makes actually only sense in enterprise mode
    # but must run still, as we need to set the variables and replacements
    if [[ $activate_ai_optimisations == true ]]; then
        sed_inplace -e "s|__ACTIVATE_AI_OPTIMISATIONS__|true|" frontend/js/helpers/config.js
        sed_inplace -e "s|activate_ai_optimisations:.*$|activate_ai_optimisations: True|" config.yml
    else
        sed_inplace -e "s|__ACTIVATE_AI_OPTIMISATIONS__|false|" frontend/js/helpers/config.js
    fi


    if [[ $enable_ssl == true ]] ; then
        sed_inplace -e "s|9142:9142|443:443|" docker/compose.yml
        sed_inplace -e "s|9142:9142|443:443|" docker/compose.yml

        sed_inplace -e "s|#__SSL__||g" docker/nginx/frontend.conf
        sed_inplace -e "s|#__SSL__||g" docker/nginx/api.conf
        sed_inplace -e "s|#__SSL__||g" docker/nginx/block-and-redirect.conf

    else
        sed_inplace -e "s|#__DEFAULT__||g" docker/nginx/frontend.conf
        sed_inplace -e "s|#__DEFAULT__||g" docker/nginx/api.conf
        sed_inplace -e "s|#__DEFAULT__||g" docker/nginx/block-and-redirect.conf
    fi

    if [[ $modify_hosts == true ]] ; then

        local etc_hosts_line_1="127.0.0.1 green-coding-postgres-container green-coding-redis-container"
        local etc_hosts_line_2="127.0.0.1 ${host_api_url} ${host_metrics_url}"

        print_message "Writing to /etc/hosts file..."

        # Entry 1 is needed for the local resolution of the containers through the jobs.py and runner.py
        if ! sudo grep -Fxq "$etc_hosts_line_1" /etc/hosts; then
            echo -e "\n$etc_hosts_line_1" | sudo tee -a /etc/hosts
        else
            echo "Entry was already present..."
        fi

        # Entry 2 can be external URLs. These should not resolve to localhost if not explcitely wanted
        if [[ ${host_metrics_url} == *".green-coding.internal"* ]];then
            if ! sudo grep -Fxq "$etc_hosts_line_2" /etc/hosts; then
                echo "$etc_hosts_line_2" | sudo tee -a /etc/hosts
            else
                echo "Entry was already present..."
            fi
        fi
    fi

}

function setup_python() {
    print_message "Setting up python venv"
    if [[ $use_system_site_packages == true ]] ; then
        python3 -m venv .venv --system-site-packages
    else
        python3 -m venv .venv
    fi
    source .venv/bin/activate

    print_message "Setting GMT in include path for python via .pth file"
    find .venv -type d -name "site-packages" -exec sh -c 'echo $PWD > "$0/gmt-lib.pth"' {} \;

    print_message "Adding python3 hardware_info_root.py to sudoers file"
    local python_path=$(realpath "/usr/bin/python3")
    check_file_permissions "$python_path"

    print_message "Making hardware_info_root.py to be owned by root"
    sudo cp -f "${PWD}/lib/hardware_info_root_original.py" "${gmt_root_bin_dir}/hardware_info_root.py"
    # using chown with UID:GID as names could be remapped and 0 is safe and also cross-platform (wheel in macos)
    sudo chown 0:0 "${gmt_root_bin_dir}/hardware_info_root.py"
    sudo chmod 755 "${gmt_root_bin_dir}/hardware_info_root.py"

    # It must only use python root installed packages and no venv packages
    # furthermore it may only use an absolute path
    print_message "Setting hardware_info_root.py sudoers entry"
    echo "${USER} ALL=(ALL) NOPASSWD:${python_path} -I -B -S ${gmt_root_bin_dir}/hardware_info_root.py" | sudo tee /etc/sudoers.d/green-coding-hardware-info
    # RAPL energy filtering check (IA32_MISC_PACKAGE_CTLS) for the RAPL MSR providers. Fixed arguments only
    echo "${USER} ALL=(ALL) NOPASSWD:/usr/sbin/rdmsr -a -d 0xbc" | sudo tee -a /etc/sudoers.d/green-coding-hardware-info
    sudo chmod 400 /etc/sudoers.d/green-coding-hardware-info

    print_message "Making system_checks_root.py to be owned by root"
    sudo cp -f "${PWD}/lib/system_checks_root.py" "${gmt_root_bin_dir}/system_checks_root.py"
    sudo chown 0:0 "${gmt_root_bin_dir}/system_checks_root.py"
    sudo chmod 755 "${gmt_root_bin_dir}/system_checks_root.py"

    print_message "Setting system_checks_root.py sudoers entry"
    echo "${USER} ALL=(ALL) NOPASSWD:${python_path} -I -B -S ${gmt_root_bin_dir}/system_checks_root.py" | sudo tee /etc/sudoers.d/green-coding-system-checks
    sudo chmod 400 /etc/sudoers.d/green-coding-system-checks

    if [[ $install_python_packages == true ]] ; then
        print_message "Updating python requirements"
        python3 -m pip install --cache-dir "$gmt_pip_cache_dir" --timeout 100 --retries 10 --upgrade pip
        # A single call resolves and fetches everything at once instead of three times, and pip
        # also detects conflicting pins between the files instead of silently overwriting packages
        local requirement_files=(-r requirements.txt -r docker/requirements.txt)
        # Lives in a git submodule, which is not checked out with --skip-submodules or without the ScenarioRunner
        local xgboost_requirements='metric_providers/psu/energy/ac/xgboost/machine/model/requirements.txt'
        if [[ -f "$xgboost_requirements" ]]; then
            requirement_files+=(-r "$xgboost_requirements")
        else
            print_message "Skipping ${xgboost_requirements} as the submodule is not checked out. The XGBoost metric provider will not work."
        fi
        python3 -m pip install --cache-dir "$gmt_pip_cache_dir" --timeout 100 --retries 10 "${requirement_files[@]}"
    fi

}

function checkout_submodules() {
    if [[ $activate_scenario_runner == false || $skip_submodules == true ]]; then
        print_message 'Skipping checkout submodules ...'
        return
    fi

    print_message "Checking out further git submodules ..."

    # these are small repos, so an overall timeout (rather than just a connect timeout) is fine here
    if [[ $(uname) != "Darwin" ]]; then
        timeout 120 git submodule update --init --depth 1 lib/sgx-software-enable
    fi

    timeout 120 git submodule update --init --recursive --depth 1 metric_providers/psu/energy/ac/xgboost/machine/model

    if [[ $enterprise == true ]] ; then
        if [[ ! -d "ee" ]]; then
            timeout 120 git clone git@github.com:green-coding-solutions/gmt-enterprise.git ee
        fi

        if [[ ! -z $ee_branch ]]; then
            echo "Checking out ee branch $ee_branch"
            git -C ee fetch origin
            git -C ee checkout $ee_branch
        fi

        # Link enterprise only files to running instance. Requires the ../ee repo is present. Will be silently ingored if not
        arr=('cron/delete_expired_data.py')
        for item in "${arr[@]}"; do
            [ -e "ee/${item}" ] && ln -sf "../ee/${item}" "${item}" || { echo "Could not find enterprise source file: ee/${item}" >&2; }
        done

    fi
}

function build_binaries() {
    if [[ $activate_scenario_runner == false ]]; then
        print_message 'Skipping build binaries ...'
        return
    fi

    print_message "Building binaries ..."
    local metrics_subdir="metric_providers"
    local parent_dir="./$metrics_subdir"
    local make_file="Makefile"
    local subdirs=()
    local subdir make_path
    while IFS= read -r subdir; do
        make_path="$subdir/$make_file"
        if [[ -f "$make_path" ]]; then
            if [[ $(uname) == "Darwin" ]] && [[ ! "$make_path" == *"/mach/"* ]]; then
                continue
            fi
            if [[ $(uname) == "Linux" ]] && [[ "$make_path" == *"/mach/"* ]]; then
                continue
            fi
            if [[ "$make_path" == *"/lmsensors/"* ]] && [[ "${install_sensors}" == false ]]; then
                continue
            fi
            if [[ "$make_path" == *"/nvidia/"* ]] && [[ "${install_nvidia_toolkit_headers}" == false ]]; then
                continue
            fi
            echo "Installing $subdir/metric-provider-binary ..."
            rm -f "$subdir/metric-provider-binary" 2> /dev/null
            subdirs+=("$subdir")
        fi
    done < <(find "$parent_dir" -type d)

    # Every provider is a single independent gcc call that only reads the prebuilt lib/c objects,
    # so we build them in parallel. xargs exits non-zero if any make fails, which aborts the install via set -e.
    # The "Entering directory" lines of make -C tell which provider an error belongs to.
    # No -B here: the binary was deleted above, so it is always rebuilt anyway, and lib/c was just force rebuilt.
    # -B would make every provider recompile the shared lib/c objects, and in parallel they would overwrite each other.
    if [[ ${#subdirs[@]} -gt 0 ]]; then
        printf '%s\0' "${subdirs[@]}" | xargs -0 -n 1 -P "$(cpu_count)" make -C
    fi
}

# Number of online CPUs. Works on Linux and macOS
function cpu_count() {
    getconf _NPROCESSORS_ONLN 2> /dev/null || echo 2
}

build_containers_pid=''
build_containers_log=''

function build_containers() {
    docker compose -f docker/compose.yml build
    docker compose -f docker/compose.yml pull
    # Stopping only after build and pull keeps the downtime of an already running stack minimal
    docker compose -f docker/compose.yml down
}

# Building the containers is the slowest part of the install, but nothing else depends on it.
# So we run it in the background while python packages, OS packages and binaries are installed.
# The output goes to a log file, so it neither clutters the console nor buries sudo password prompts.
# Must be called after prepare_config, as that writes docker/compose.yml and the nginx configs.
function start_build_containers() {
    if [[ $build_docker_containers != true ]] ; then
        return
    fi
    build_containers_log=$(mktemp "${TMPDIR:-/tmp}/gmt-docker-build.XXXXXX")
    print_message "Building / Updating docker containers in the background. Log: ${build_containers_log}"
    # set -m starts the job in its own process group (PGID = PID). So Ctrl+C in the terminal does not hit the docker CLI
    # directly, and stop_build_containers can terminate the whole tree (docker CLI and compose plugin) at once.
    # stdin from /dev/null, as a process outside of the terminal's foreground group would be stopped when reading from it
    set -m
    build_containers < /dev/null > "$build_containers_log" 2>&1 &
    build_containers_pid=$!
    set +m
    trap stop_build_containers EXIT
    trap 'stop_build_containers; exit 129' HUP
    trap 'stop_build_containers; exit 130' INT
    trap 'stop_build_containers; exit 143' TERM
}

# Must be called before finalize. Exits the install if the build failed
function wait_for_build_containers() {
    if [[ -z $build_containers_pid ]] ; then
        return
    fi
    print_message "Waiting for docker containers build to finish ..."
    # build_containers_pid stays set during the wait, so an INT / TERM / HUP trap can still stop the build.
    # It is cleared right after, before any exit: the process is reaped then and its PID could be reused,
    # so the EXIT trap must not signal it anymore.
    local build_status=0
    wait "$build_containers_pid" || build_status=$?
    build_containers_pid=''
    if [[ $build_status -ne 0 ]]; then
        cat "$build_containers_log" >&2
        print_message "Building / Updating docker containers failed. See output above or ${build_containers_log}" >&2
        exit 1
    fi
    rm -f "$build_containers_log"
    print_message "Docker containers built"
}

# EXIT / HUP / INT / TERM trap: if the install aborts while the build still runs, do not leave an orphaned docker build
# behind. Otherwise it would continue with pull and down and stop an already running GMT stack after the install was aborted.
# SIGTERM to the docker CLI also makes the docker daemon cancel the build.
function stop_build_containers() {
    if [[ -n $build_containers_pid ]] && kill -0 "$build_containers_pid" 2> /dev/null; then
        kill -TERM -- "-${build_containers_pid}" 2> /dev/null || true # negative PID: the whole process group
        wait "$build_containers_pid" 2> /dev/null || true
        echo "Install aborted: stopped background docker build. Log: ${build_containers_log}" >&2
    fi
    build_containers_pid=''
}

function finalize() {
    # kill the sudo timestamp
    sudo -k

    echo ""
    echo -e "${GREEN}Successfully installed Green Metrics Tool!${NC}"
    echo -e "Please remember to always activate your venv when using the GMT with 'source .venv/bin/activate'"

    if $reboot_echo_flag; then
        echo -e "${GREEN}If you have newly requested to mount /tmp as tmpfs please reboot your system now.${NC}"
    fi

    if $kernel_cmdline_changed; then
        echo -e "${GREEN}The kernel command line was changed. Please reboot your system now to apply it. Afterwards you can verify it with 'cat /proc/cmdline'.${NC}"
    fi

    if $cgroup_delegation_reboot_echo_flag; then
        echo -e "${GREEN}cgroup controller delegation was newly set up. Please log out and back in (or better reboot) for it to take effect.${NC}"
    fi

    if $install_cluster_client_service; then
        echo -e "${GREEN}The green-coding-client systemd user service was installed and enabled, but not started. Please configure the cluster settings in config.yml and then run 'systemctl --user start green-coding-client'${NC}"
    fi
}

function generate_unique_hash() {
    if [[ $(uname) == "Darwin" ]]; then
        system_profiler SPHardwareDataType | awk '/Serial Number/ {print $4}'
    else
        cat /etc/machine-id
    fi
}

function send_ping() {
    local unique_hash=$(generate_unique_hash)
    local random_hash=$(openssl rand -hex 8)
    local arch=$(uname -m)
    local os=$(uname -s)
    local os_version=$(uname -r)

    curl -i -X POST https://plausible.io/api/event \
        --connect-timeout 5 --max-time 10 \
        -H "User-Agent: ${random_hash}" \
        -H 'Content-Type: application/json' \
        --data "{\"name\":\"install\",\"url\":\"http://hello.green-coding.io/install\",\"domain\":\"hello.green-coding.io\",\"props\":{\"unique_hash\":\"${unique_hash}\",\"arch\":\"${arch}\",\"os\":\"${os}\",\"os_version\":\"${os_version}\"}}" > /dev/null
}

function check_optarg() {
    local option=$1
    local optarg=$2

    if [[ -z "$optarg" ]]; then
        echo "Error: Option -$option requires an argument, but none was provided." >&2
        exit 1
    fi

    if [[ "$optarg" == -* ]]; then
        echo "Error: Option -$option received broken argument: $optarg" >&2; exit 1;
        exit 1
    fi
}

check_python_version

while [[ $# -gt 0 ]]; do
    case "$1" in
        --tz)
            check_optarg 'tz' "${2:-}"
            tz="$2"
            shift 2
            ;;
        --nvidia-gpu)
            install_nvidia_toolkit_headers=true
            shift
            ;;
        --disable-tinyproxy)
            install_tinyproxy=false
            shift
            ;;
        --add-ssh-login-banner)
            add_ssh_login_banner=true
            shift
            ;;
        --cgroup-delegation)
            setup_cgroup_delegation=true
            ask_cgroup_delegation=false
            shift
            ;;
        --no-cgroup-delegation)
            setup_cgroup_delegation=false
            ask_cgroup_delegation=false
            shift
            ;;
        --cluster-client-service)
            install_cluster_client_service=true
            shift
            ;;
        --disable-path-security)
            disable_path_security_checks=true
            shift
            ;;
        --kernel-fixed-frequency)
            kernel_fixed_frequency=true
            shift
            ;;
        --kernel-int-pln-enable)
            kernel_int_pln_enable=true
            shift
            ;;
        --kernel-no-smt)
            kernel_no_smt=true
            shift
            ;;
        --ai) # This is not documented in the help, as it is only for GCS internal use
            ask_ai_optimisations=false
            activate_ai_optimisations=true
            shift
            ;;
        --no-ai) # This is not documented in the help, as it is only for GCS internal use
            ask_ai_optimisations=false
            activate_ai_optimisations=false
            shift
            ;;
        --ee-branch) # This is not documented in the help, as it is only for GCS internal use
            check_optarg 'ee-branch' "${2:-}"
            ee_branch="$2"
            shift 2
            ;;
        --elephant-url)
            check_optarg 'elephant-url' "${2:-}"
            elephant_url="$2"
            shift 2
            ;;
        --no-elephant)
            ask_elephant=false
            shift
            ;;
        --skip-submodules)
            skip_submodules=true
            shift
            ;;

        -p)
            check_optarg 'p' "${2:-}"
            db_pw="$2"
            shift 2
            ;;
        -a)
            check_optarg 'a' "${2:-}"
            api_url="$2"
            shift 2
            ;;
        -m)
            check_optarg 'm' "${2:-}"
            metrics_url="$2"
            shift 2
            ;;
        -B)
            build_docker_containers=false
            shift
            ;;
        -W)
            modify_hosts=false
            shift
            ;;
        -N)
            install_python_packages=false
            shift
            ;;
        -T)
            ask_tmpfs=false
            shift
            ;;
        -I)
            install_ipmi=false
            shift
            ;;
        -S)
            install_sensors=false
            shift
            ;;
        -R)
            install_msr_tools=false
            shift
            ;;
        -u)
            use_system_site_packages=true
            shift
            ;;
        -L)
            enable_ssl=false
            ask_ssl=false
            shift
            ;;
        -X)
            build_sgx=false
            shift
            ;;
        -c)
            check_optarg 'c' "${2:-}"
            cert_file="$2"
            shift 2
            ;;
        -k)
            check_optarg 'k' "${2:-}"
            cert_key="$2"
            shift 2
            ;;
        -e)
            check_optarg 'e' "${2:-}"
            ee_token="$2"
            enterprise=true
            shift 2
            ;;
        -z)
            ask_ping=false
            shift
            ;;
        -Z)
            force_send_ping=true
            shift
            ;;
        -d)
            activate_carbon_db=true
            ask_carbon_db=false
            shift
            ;;
        -D)
            activate_carbon_db=false
            ask_carbon_db=false
            shift
            ;;
        -g)
            activate_power_hog=true
            ask_power_hog=false
            shift
            ;;
        -G)
            activate_power_hog=false
            ask_power_hog=false
            shift
            ;;
        --no-software-view)
            activate_software_view=false
            ask_software_view=false
            shift
            ;;
        --software-view)
            activate_software_view=true
            ask_software_view=false
            shift
            ;;
        -f)
            activate_scenario_runner=true
            ask_scenario_runner=false
            shift
            ;;
        -F)
            activate_scenario_runner=false
            ask_scenario_runner=false
            shift
            ;;
        -j)
            activate_eco_ci=true
            ask_eco_ci=false
            shift
            ;;
        -J)
            activate_eco_ci=false
            ask_eco_ci=false
            shift
            ;;
        -h)
            echo 'usage: ./install_XXX [options]'
            echo ''
            echo 'options:'
            echo -e '  --tz TZ:\t\t\tSet timezone'
            echo -e '  --nvidia-gpu:\t\tInstall NVIDIA container toolkit headers'
            echo -e '  --disable-tinyproxy:\tDo not install tinyproxy'
            echo -e '  --add-ssh-login-banner:\tWarn on login shells when a measurement is running (Linux only)'
            echo -e '  --cgroup-delegation:\t\tDelegate cpu, cpuset and io cgroup controllers to user sessions without asking (Linux only)'
            echo -e '  --no-cgroup-delegation:\tDo not ask for and do not set up cgroup controller delegation (Linux only)'
            echo -e '  --cluster-client-service:\tInstall and enable the green-coding-client systemd user service for cluster mode (Linux only)'
            echo -e '  --disable-path-security:\tDisable path security checks'
            echo -e '  --kernel-fixed-frequency:\tAdd intel_pstate=disable acpi=force to kernel command line to allow fixing CPU frequency (Linux only, reboot needed)'
            echo -e '  --kernel-int-pln-enable:\tAdd int_pln_enable to kernel command line for power limit notifications (Linux only, reboot needed)'
            echo -e '  --kernel-no-smt:\t\tAdd nosmt to kernel command line to disable SMT / Hyper Threading (Linux only, reboot needed)'
            echo -e '  --elephant-url URL:\tSupply Elephant URL'
            echo -e '  --no-elephant:\t\tDo not configure Elephant'
            echo -e '  --skip-submodules:\tDo not check out git submodules'

            echo -e '  -p DB_PW:\t\t\tSupply DB password'
            echo -e '  -a API_URL:\t\tSupply API URL'
            echo -e '  -m METRICS_URL:\tSupply Dashboard URL'

            echo -e '  -B:\t\t\tDo not build docker containers'
            echo -e '  -W:\t\t\tDo not modify hosts file'
            echo -e '  -N:\t\t\tDo not install Python packages'
            echo -e '  -T:\t\t\tDo not ask for tmpfs remounting'
            echo -e '  -I:\t\t\tDo not install IPMI drivers'
            echo -e '  -S:\t\t\tDo not install lm-sensors package'
            echo -e '  -R:\t\t\tDo not install MSR tools'

            echo -e '  -u:\t\t\tUse Python system site packages'
            echo -e '  -L:\t\t\tDisable SSL'
            echo -e '  -X:\t\t\tDo not build SGX checking binaries'

            echo -e '  -c FILE:\t\tSupply SSL .crt file'
            echo -e '  -k FILE:\t\tSupply SSL .key file'
            echo -e '  -e TOKEN:\t\tActivate enterprise features and store token'

            echo -e '  -z:\t\t\tDo not ask to send install telemetry ping'
            echo -e '  -Z:\t\t\tForce sending install telemetry ping'

            echo -e '  -d:\t\t\tActivate CarbonDB'
            echo -e '  -D:\t\t\tDeactivate CarbonDB'
            echo -e '  -g:\t\t\tActivate PowerHOG'
            echo -e '  -G:\t\t\tDeactivate PowerHOG'
            echo -e '  -f:\t\t\tActivate ScenarioRunner'
            echo -e '  -F:\t\t\tDeactivate ScenarioRunner'
            echo -e '  -j:\t\t\tActivate Eco CI'
            echo -e '  -J:\t\t\tDeactivate Eco CI'
            echo -e '  --software-view:\t\t\tActivate Software Category and Task View'
            echo -e '  --no-software-view:\t\t\tDeactivate Software Category and Task View'

            exit 0
            ;;
        ## v) y) q) # reserved, as they typically have other meaning!
        --)  # End of all options
        shift
        break
        ;;
        *)
        # Unrecognized option or no more options
        # Typically you either want to break or report an error here:
        echo "Invalid option: $1" >&2
        exit 1
        ;;
    esac
done

check_python_version_matches_docker


if [[ $enterprise == true ]] ; then
    echo "Validating enterprise token"
    curl --silent -X POST https://plausible.io/api/event \
         --connect-timeout 5 --max-time 10 \
         -H 'Content-Type: application/json' \
         --data "{\"name\":\"api_test\",\"url\":\"https://www.green-coding.io/?utm_source=${ee_token}\",\"domain\":\"proxy.green-coding.io\"}" > /dev/null
fi


if [[ $ask_ssl == true ]] ; then
    echo ""
    read -p "Do you want to enable SSL for the API and frontend? (y/N) : " enable_ssl_input
    if [[  "$enable_ssl_input" == "Y" || "$enable_ssl_input" == "y" ]] ; then
        enable_ssl=true
        if [[ -z $cert_key ]]; then
            echo ""
            read -p "Please type your file where your key is located. For instance /home/me/key.pem : " cert_key
        fi
        cp $cert_key docker/nginx/ssl/production.key
        if [[ -z $cert_file ]]; then
            echo ""
            read -p "Please type your file where your certificate is located. For instance /home/me/cert.crt : " cert_file
        fi
        cp $cert_file docker/nginx/ssl/production.crt
    else
        enable_ssl=false
    fi
fi


if [[ -z $api_url ]] ; then
    echo ""
    echo "Please enter the desired API endpoint URL"
    read -p "Use port 9142 for local installs and no port for production to auto-use 80/443: (default: http://api.green-coding.internal:9142): " api_url
    api_url=${api_url:-"http://api.green-coding.internal:9142"}
fi

if [[ -z $metrics_url ]] ; then
    echo ""
    echo "Please enter the desired metrics dashboard URL"
    read -p "Use port 9142 for local installs and no port for production to auto-use 80/443: (default: http://metrics.green-coding.internal:9142): " metrics_url
    metrics_url=${metrics_url:-"http://metrics.green-coding.internal:9142"}
fi

if [[ $ask_elephant == true ]]; then
    if [[ -z $elephant_url ]] ; then
        echo ""
        read -p "Use the Elephant Carbon Service? (y/N) : " use_elephant_service
        if [[  "$use_elephant_service" == "Y" || "$use_elephant_service" == "y" ]] ; then
            read -p "Please enter the Elephant Carbon Service URL (default: http://elephant.green-coding.internal:8085): " elephant_url
            elephant_url=${elephant_url:-"http://elephant.green-coding.internal:8085"}
        else
            elephant_url=''
        fi
    fi
fi

# ---- Ask for timezone (default from system; fallback Europe/Berlin) ----
if [[ -z $tz ]] ; then
    default_tz=''
    if [[ -f /etc/timezone ]]; then
        default_tz="$(cat /etc/timezone 2>/dev/null)"
    elif [[ -L /etc/localtime ]]; then
        default_tz="$(realpath /etc/localtime 2>/dev/null | sed -E 's#.*/zoneinfo(\.default)?/##')"
    fi
    default_tz="${default_tz:-Europe/Berlin}"
    echo ""
    read -p "Enter timezone for Postgres and containers (e.g., Europe/Berlin) (default: ${default_tz}): " tz
    tz="${tz:-$default_tz}"
fi

if [[ -f config.yml ]]; then
    password_from_file=$(awk '/postgresql:/ {flag=1; next} flag && /password:/ {print $2; exit}' config.yml)
fi

default_password=${password_from_file:-$(generate_random_password 12)}

if [[ -z "$db_pw" ]] ; then
    echo ""
    read -sp "Please enter the new password to be set for the PostgreSQL DB (default: $default_password): " db_pw
    echo "" # force a newline, because read -sp will consume it
    db_pw=${db_pw:-"$default_password"}
fi

if [[ $ask_scenario_runner == true ]]; then
    echo ""
    read -p "Do you want to activate ScenarioRunner (For benchmarking container software)? (Y/n) : " activate_scenario_runner
    if [[  "$activate_scenario_runner" == "Y" || "$activate_scenario_runner" == "y" || "$activate_scenario_runner" == "" ]] ; then
        activate_scenario_runner=true
    else
        activate_scenario_runner=false
    fi
fi


if [[ $ask_eco_ci == true ]]; then
    echo ""
    read -p "Do you want to activate Eco CI (For tracking CI/CD carbon emissions)? (y/N) : " activate_eco_ci
    if [[  "$activate_eco_ci" == "Y" || "$activate_eco_ci" == "y" ]] ; then
        activate_eco_ci=true
    else
        activate_eco_ci=false
    fi
fi

if [[ $ask_carbon_db == true ]]; then
    echo ""
    read -p "Do you want to activate CarbonDB? (y/N) : " activate_carbon_db
    if [[  "$activate_carbon_db" == "Y" || "$activate_carbon_db" == "y" ]] ; then
        activate_carbon_db=true
    else
        activate_carbon_db=false
    fi
fi

if [[ $ask_power_hog == true ]]; then
    echo ""
    read -p "Do you want to activate PowerHOG? (y/N) : " activate_power_hog
    if [[  "$activate_power_hog" == "Y" || "$activate_power_hog" == "y" ]] ; then
        activate_power_hog=true
    else
        activate_power_hog=false
    fi
fi

if [[ $ask_software_view == true ]]; then
    echo ""
    read -p "Do you want to activate the software category and tasks view? (y/N) : " activate_software_view
    if [[  "$activate_software_view" == "Y" || "$activate_software_view" == "y" ]] ; then
        activate_software_view=true
    else
        activate_software_view=false
    fi
fi


if [[ $enterprise == true && $ask_ai_optimisations == true ]]; then
    echo ""
    read -p "Do you want to activate AI Optimizations? (y/N) : " activate_ai_optimisations
    if [[  "$activate_ai_optimisations" == "Y" || "$activate_ai_optimisations" == "y" ]] ; then
        activate_ai_optimisations=true
    else
        activate_ai_optimisations=false
    fi
fi


send_ping_input=false
if [[ $ask_ping == true ]]; then
    echo ""
    read -p "Developing software can be a lonely business. Want to let us know you are installing the GMT? No personal data will be shared! (y/N) : " send_ping_input
    force_send_ping=false # if by a misconfiguration or future change the user will ever be asked and says no, we never want to force send a ping - this is just an extra guard clause
fi

if [[ $force_send_ping == true || "$send_ping_input" == "Y" || "$send_ping_input" == "y" ]] ; then
    send_ping
fi

print_message 'Requesting sudo access to generate root only executable files'
gmt_root_bin_dir='/usr/local/bin/green-metrics-tool'
[ -d "$gmt_root_bin_dir" ] || sudo mkdir "$gmt_root_bin_dir"
# using chown with UID:GID as names could be remapped and 0 is safe and also cross-platform (wheel in macos)
sudo chown 0:0 "$gmt_root_bin_dir"
# check as path can still contain symlinks
check_file_permissions "$gmt_root_bin_dir"
