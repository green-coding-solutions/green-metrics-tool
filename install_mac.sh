#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname) != "Darwin" ]]; then
  echo "Error: This script can only be run on macOS."
  exit 1
fi

source lib/install_shared.sh

prepare_config

# coreutils must be installed before checkout_submodules, as it provides 'timeout' (used there) and 'stdbuf' (used by the metric providers)
if [[ $activate_scenario_runner == true ]] ; then
    print_message "Installing needed binaries ..."
    if ! command -v stdbuf &> /dev/null || ! command -v timeout &> /dev/null; then
        print_message "Trying to install 'coreutils' via homebrew. If this fails (because you do not have brew or use another package manager), please install it manually ..."
        brew install coreutils
    fi
fi

checkout_submodules

setup_python

build_containers

if [[ $activate_scenario_runner == true ]] ; then

    print_message "Installing needed binaries for building ..."
    if ! command -v stdbuf &> /dev/null; then
        print_message "Trying to install 'coreutils' via homebrew. If this fails (because you do not have brew or use another package manager), please install it manually ..."
        brew install coreutils
    fi

    print_message "Building C libs"
    make -B -C "lib/c" # -B: always rebuild, stale or empty .o files would otherwise be considered up to date

    build_binaries

    print_message "Adding powermetrics and killall with path-lock to sudoers file"
    powermetrics_path=$(realpath "/usr/bin/powermetrics")
    killall_path=$(realpath "/usr/bin/killall")
    check_file_permissions "$powermetrics_path"
    check_file_permissions "$killall_path"
    echo "${USER} ALL=(ALL) NOPASSWD:${powermetrics_path}" | sudo tee /etc/sudoers.d/green_coding_powermetrics
    echo "${USER} ALL=(ALL) NOPASSWD:${killall_path} powermetrics" | sudo tee /etc/sudoers.d/green_coding_kill_powermetrics
    echo "${USER} ALL=(ALL) NOPASSWD:${killall_path} -9 powermetrics" | sudo tee /etc/sudoers.d/green_coding_kill_powermetrics_sigkill

fi

finalize
