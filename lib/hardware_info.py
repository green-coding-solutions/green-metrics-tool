'''This module takes a list of system configurations to read and puts them in an dict. This file only gets the
things we don't need to be root to get. Please look into the hardware_info_root.py for everything that needs
root.
'''
import re
import os
import platform
import pprint
import psutil
import sys
from lib.hardware_info_root_original import rdr, rpwr, rfwr, cf, get_values

REGEX_PARAMS = re.MULTILINE | re.IGNORECASE

CURRENT_PATH = os.path.dirname(__file__)

# pylint: disable=unnecessary-lambda-assignment
# read_process_with_regex with duplicate and empty lines removed (single)
# this can also be used to remove a \n at the end of single line
# dict.fromkeys keeps the first-seen line order, so the output is deterministic across runs (set() is not)
rpwrs = lambda *x: '\n'.join(filter(None, dict.fromkeys(rpwr(*x).split('\n'))))

def get_display_resolutions():

    x11_dir = "/tmp/.X11-unix/"
    output = []

    if not os.path.isdir(x11_dir):
        return 'No Display'

    sockets = [f for f in os.listdir(x11_dir) if f.startswith("X")]
    sockets.sort()

    for sock in sockets:
        display_num = sock[1:]  # strip 'X'
        display = f":{display_num}"
        result = rpwr(f"DISPLAY={display} xdpyinfo", r'(?P<o>.*)', re.DOTALL)
        for line in result.splitlines():
            if "dimensions" in line:
                output.append(f"Display {display_num}: {line.replace('dimensions:', '').replace('dimension:', '').strip()}")
    return "\n".join(output) if output else 'No Display'

# For the matching the match group needs to be called 'o'
linux_info_list = [
    [platform.system, 'Platform'],
    [rfwr, 'Cpu Info', '/proc/cpuinfo', r'model name.*:\s(?P<o>.*)'],
    [rfwr, 'Memory Total', '/proc/meminfo', r'MemTotal:\s*(?P<o>.*)'],
    [rpwr, 'Kernel Version', 'uname -srv', r'(?P<o>.*)'],
    [rfwr, 'Operating System', '/etc/os-release', r'^(?:NAME|VERSION_ID)=(["\'])(?P<o>.+)\1$[\n.]*^(?:NAME|VERSION_ID)=(["\'])(?P<o2>.*)\3$', re.MULTILINE, ('o', 'o2')],
    [rpwr, 'Hostname', 'uname -n', r'(?P<o>.*)'],
    [rpwr, 'Architecture', 'uname -m', r'(?P<o>.*)'],
    [rpwr, 'Kernel Modules', 'lsmod | sort', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Environment Variables', 'printenv | sort', r'(?P<o>.*)', re.DOTALL],
    [rfwr, 'Kernel Boot Parameters', '/proc/cmdline', r'(?P<o>.*)'],
    [rpwr, 'Sysctl', 'sysctl -a', r'(?P<o>.*)', re.IGNORECASE | re.DOTALL], # Only use non sudo call to not expose for instance net.ipv4.tcp_fastopen_key
    [rpwr, 'Systemd Tmpfiles Rules', 'awk \'FNR==1 {print "== " FILENAME " =="} {print}\' /etc/tmpfiles.d/*', r'(?P<o>.*)', re.DOTALL],
    [cf, 'CPU Utilization', psutil.cpu_percent, [0.1]],
    [cf, 'Available Memory', psutil.virtual_memory, [], 'available'],
    [cf, 'Disk Usage', psutil.disk_usage, ['/'], 'used'],
    [cf, 'Disk Free', psutil.disk_usage, ['/'], 'free'],
    [rpwr, 'Uptime', '/usr/bin/uptime', r'(?P<o>.*)'],
    [rfwr, 'Hardware Vendor', '/sys/class/dmi/id/sys_vendor', r'(?P<o>.*)'],
    [rfwr, 'Hardware Model', '/sys/class/dmi/id/product_name', r'(?P<o>.*)'],
    [rpwr, 'PCI Devices', 'lspci', r'(?P<o>.*)'], # partially duplicate to lshw, but gives more readable output
    [rpwr, 'Block Devices', 'lsblk', r'(?P<o>.*)'], # partially duplicate to lshw but outputs major and minor number
    [rpwr, 'Docker Info', 'docker info', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Version', 'docker version', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Images', 'docker images', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Volumes', "docker system df -v --format '{{json .}}' | jq -r '.Volumes[] | \"\\(.Name)\t\\(.Size)\"'", r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Containers', 'docker ps -a', r'(?P<o>.*)'],
    [rpwr, 'Docker Virtual Machine', 'kata-runtime env', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Installed System Packages', 'if [ -f /etc/lsb-release ]; then dpkg -l ; elif [ -f /etc/redhat-release ]; then dnf list --installed --assumeno; fi', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Installed Python Packages', f"{sys.executable} -m pip freeze", r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Processes', 'ps -ww -eo user,comm,%cpu,%mem,args | sort', r'(?P<o>.*)', re.DOTALL],
    [rpwrs, 'Scaling Governor', '/usr/bin/cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor', r'(?P<o>.*)', re.DOTALL],
    [rfwr, 'Hyper Threading', '/sys/devices/system/cpu/smt/active', r'(?P<o>.*)'],
    [rdr, 'CPU Complete Dump', '/sys/devices/system/cpu/'],
    # This is also listed in the complete dump but we include it here again so it is more visible in the listing

    # Note that this information is only accurate if intel_pstate is in active mode
    # /sys/devices/system/cpu/intel_pstate/status -> active
    # If another scaling driver is used the info will be in /sys/devices/system/cpu/cpufreq/boost
    # See https://wiki.archlinux.org/title/CPU_frequency_scaling
    # See further: https://www.kernel.org/doc/html/v5.17/admin-guide/pm/intel_pstate.html#user-space-interface-in-sysfs
    [rfwr, 'Turbo Boost (1=off)', '/sys/devices/system/cpu/intel_pstate/no_turbo', r'(?P<o>.*)'],
    [rfwr, 'Turbo Boost (Legacy non intel_pstate)', '/sys/devices/system/cpu/cpufreq/boost', r'(?P<o>.*)'],
    [rfwr, 'Virtualization', '/proc/cpuinfo', r'(?P<o>hypervisor)'],
    [rpwrs, 'SGX', f"{os.path.join(CURRENT_PATH, '../tools/sgx_enable')} -s", r'(?P<o>.*)', re.DOTALL],
    [rfwr, 'IO Scheduling', '/sys/block/sda/queue/scheduler', r'(?P<o>.*)'],
    [rpwr, 'Network Interfaces', 'ip addr', r'(?P<o>.*)', re.DOTALL],
    [rfwr, 'Current Clocksource', '/sys/devices/system/clocksource/clocksource0/current_clocksource', r'(?P<o>.*)'],
    [cf, 'Display Resolutions', get_display_resolutions],
]

# This is a very slimmed down version in comparison to the linux list. This is because we will not be using this
# for debugging or benchmarks runs. So it is just a nice to have and not really critical
mac_info_list = [
    [platform.system, 'Platform'],
    [rpwr, 'Cpu Info', 'sysctl -n machdep.cpu.brand_string', r'(?P<o>.*)'],
    [rpwr, 'Memory Total', 'sysctl -n hw.memsize', r'(?P<o>.*)'],
    [rpwr, 'Mac Version', 'sw_vers -productVersion', r'(?P<o>.*)'],
    [rpwr, 'Hostname', 'uname -n', r'(?P<o>.*)'],
    [rpwr, 'Build Version', 'sw_vers -buildVersion', r'(?P<o>.*)'],
    [rpwr, 'Kernel Version', 'uname -srv', r'(?P<o>.*)'],
    [rpwr, 'Kernel Modules', 'kextstat', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Sysctl', 'sysctl -a', r'(?P<o>.*)', re.IGNORECASE | re.DOTALL], # Only use non sudo call to not expose senstive information
    [rpwr, 'Environment Variables', 'printenv | sort', r'(?P<o>.*)', re.DOTALL],
    [cf, 'CPU Utilization', psutil.cpu_percent, [0.1]],
    [cf, 'Available Memory', psutil.virtual_memory, [], 'available'],
    [cf, 'Disk Usage', psutil.disk_usage, ['/'], 'used'],
    [cf, 'Disk Free', psutil.disk_usage, ['/'], 'free'],
    [rpwr, 'Uptime', '/usr/bin/uptime', r'(?P<o>.*)'],
    [rpwr, 'Docker Info', 'docker info', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Version', 'docker version', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Images', 'docker images', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Volumes', "docker system df -v --format '{{json .}}' | jq -r '.Volumes[] | \"\\(.Name)\t\\(.Size)\"'", r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Containers', 'docker ps -a', r'(?P<o>.*)'],
    [rpwr, 'Processes', 'ps -ww -eo user,comm,%cpu,%mem,args | sort', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Network Interfaces', 'ifconfig', r'(?P<o>.*)', re.DOTALL],

]

windows_info_list = [
    [platform.system, 'Platform'],
    [platform.version, 'Windows Version'],
    [platform.node, 'Hostname'],
    [platform.machine, 'Architecture'],
    [platform.processor, 'Cpu Info'],
    [cf, 'CPU Utilization', psutil.cpu_percent, [0.1]],
    [cf, 'Memory Total', psutil.virtual_memory, [], 'total'],
    [cf, 'Available Memory', psutil.virtual_memory, [], 'available'],
    [cf, 'Disk Usage', psutil.disk_usage, [os.path.abspath(os.sep)], 'used'],
    [cf, 'Disk Free', psutil.disk_usage, [os.path.abspath(os.sep)], 'free'],
    [rpwr, 'Docker Info', 'docker info', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Version', 'docker version', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Images', 'docker images', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Volumes', 'docker system df -v', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Docker Containers', 'docker ps -a', r'(?P<o>.*)'],
    [rpwr, 'Installed Python Packages', f"{sys.executable} -m pip freeze", r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Processes', 'tasklist', r'(?P<o>.*)', re.DOTALL],
    [rpwr, 'Network Interfaces', 'ipconfig /all', r'(?P<o>.*)', re.DOTALL],
]

def get_list():
    if platform.system() == 'Windows':
        return windows_info_list

    if platform.system() == 'Darwin':
        return mac_info_list

    return linux_info_list

def get_default_values():
    return get_values(get_list())

if __name__ == '__main__':
    pp = pprint.PrettyPrinter(indent=4)
    pp.pprint(get_default_values())
