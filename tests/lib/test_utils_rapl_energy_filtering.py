import subprocess
from types import SimpleNamespace

import pytest

from lib import utils
from lib.configuration_check_error import ConfigurationCheckError


def _mock_rdmsr(monkeypatch, stdout='', stderr='', returncode=0, amd=False):
    monkeypatch.setattr(utils.host_platform, 'is_amd_cpu', lambda: amd)
    # Replace only the subprocess reference inside lib.utils. Patching utils.subprocess.run would patch the
    # global module and also hit Tests.reset_db() in the conftest teardown, which runs before monkeypatch is undone
    monkeypatch.setattr(utils, 'subprocess', SimpleNamespace(
        PIPE=subprocess.PIPE,
        run=lambda *args, **kwargs: subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)))

def test_all_zero_passes(monkeypatch):
    _mock_rdmsr(monkeypatch, stdout='0\n0\n0\n0\n')
    utils.check_rapl_energy_filtering_deactivated()

def test_filtering_active(monkeypatch):
    _mock_rdmsr(monkeypatch, stdout='0\n0\n1\n1\n')
    with pytest.raises(ConfigurationCheckError, match='RAPL energy filtering is active.*0 on 2/4 CPUs, 1 on 2/4 CPUs'):
        utils.check_rapl_energy_filtering_deactivated()

@pytest.mark.parametrize('stdout', ['2\n2\n', '1\n3\n'])
def test_unknown_bits(monkeypatch, stdout):
    _mock_rdmsr(monkeypatch, stdout=stdout)
    with pytest.raises(ConfigurationCheckError, match='reserved / unknown bits set'):
        utils.check_rapl_energy_filtering_deactivated()

@pytest.mark.parametrize('stdout,stderr,returncode', [
    ('', 'rdmsr: open: No such file or directory', 1), # msr module not loaded
    ('', 'sudo: /usr/sbin/rdmsr: command not found', 1), # msr-tools missing
    ('', '', 0),
    ('0\nfoo\n', '', 0),
])
def test_fails_hard(monkeypatch, stdout, stderr, returncode):
    _mock_rdmsr(monkeypatch, stdout=stdout, stderr=stderr, returncode=returncode)
    with pytest.raises(ConfigurationCheckError, match='Could not read IA32_MISC_PACKAGE_CTLS'):
        utils.check_rapl_energy_filtering_deactivated()

def test_skipped_on_amd(monkeypatch):
    _mock_rdmsr(monkeypatch, stdout='1\n', amd=True)
    utils.check_rapl_energy_filtering_deactivated()
