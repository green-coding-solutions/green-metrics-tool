from collections import namedtuple
from pathlib import Path

from lib import system_checks

Partition = namedtuple('Partition', ['device', 'mountpoint', 'fstype', 'opts'])

def _patch(monkeypatch, tmp_root, partitions):
    # get_filesystem_type() resolves the path. On macOS /var and /tmp are symlinks to /private/..., so the mountpoints must be resolved too
    partitions = [partition._replace(mountpoint=str(Path(partition.mountpoint).resolve())) for partition in partitions]
    monkeypatch.setattr(system_checks.host_platform, 'is_windows', lambda: False)
    monkeypatch.setattr(system_checks.host_platform, 'get_repo_tmp_root', lambda: Path(tmp_root))
    monkeypatch.setattr(system_checks.psutil, 'disk_partitions', lambda all=False: partitions) # pylint: disable=redefined-builtin

def test_repo_tmp_folder_on_tmpfs_fails(monkeypatch):
    _patch(monkeypatch, '/var/tmp', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/var/tmp', 'tmpfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() == '/var/tmp is on tmpfs'

def test_repo_tmp_folder_on_disk_passes(monkeypatch):
    # /tmp is a tmpfs, which is fine. Only /var/tmp matters
    _patch(monkeypatch, '/var/tmp', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/tmp', 'tmpfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() is True

def test_repo_tmp_folder_uses_most_specific_mount(monkeypatch):
    # A disk mounted inside a tmpfs must win over the tmpfs it is mounted in
    _patch(monkeypatch, '/tmp/disk/gmt', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/tmp', 'tmpfs', 'rw'),
        Partition('/dev/sdb1', '/tmp/disk', 'xfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() is True

def test_repo_tmp_folder_prefix_is_not_a_mount_match(monkeypatch):
    # /tmpfoo is not inside /tmp although the string starts with it
    _patch(monkeypatch, '/tmpfoo', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/tmp', 'tmpfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() is True

def _patch_taint(monkeypatch, taint):
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(system_checks, '_read_kernel_taint', lambda: taint)

def test_kernel_tainted_ignores_module_flags(monkeypatch):
    # P + O + E (e.g. NVIDIA driver) = 1 + 4096 + 8192
    _patch_taint(monkeypatch, 12289)
    assert system_checks.check_kernel_tainted() is True

def test_kernel_tainted_reports_msr_write(monkeypatch):
    # S (bit 2) on top of the module flags
    _patch_taint(monkeypatch, 12289 + 4)
    assert system_checks.check_kernel_tainted() == 'tainted=4, flags=S'

def test_kernel_tainted_unreadable_is_skipped(monkeypatch):
    _patch_taint(monkeypatch, None)
    assert system_checks.check_kernel_tainted() is None

def test_kernel_taint_unknown_bit_is_formatted():
    assert system_checks._format_kernel_taint((1 << 25) | 4) == 'tainted=33554436, flags=S[bit 25]' # pylint: disable=protected-access

def test_system_check_end_reports_kernel_taint(monkeypatch):
    _patch_taint(monkeypatch, 4)
    monkeypatch.setattr(system_checks, 'end_checks', tuple(c for c in system_checks.end_checks if c[0] is system_checks.check_kernel_tainted))

    warnings = system_checks.system_check(mode='end')
    assert len(warnings) == 1
    assert warnings[0].endswith('(Value: tainted=4, flags=S)')
