import os
import signal
from concurrent.futures.process import BrokenProcessPool

import pytest

from lib.process_isolation import run_isolated

# Functions must be on module level, as the spawned child imports them by name

def _return_value(value):
    return value * 2

def _raise_error(message):
    raise ValueError(message)

def _kill_self(signum):
    os.kill(os.getpid(), signum)

def _exit_hard(code):
    os._exit(code) # pylint: disable=protected-access


def test_returns_result():
    assert run_isolated(_return_value, 21) == 42

def test_reraises_exception():
    with pytest.raises(ValueError, match='Something broke'):
        run_isolated(_raise_error, 'Something broke')

def test_killed_by_sigkill_reports_signal():
    with pytest.raises(BrokenProcessPool) as e:
        run_isolated(_kill_self, signal.SIGKILL)

    assert 'terminated abruptly' in str(e.value) # original message is kept
    assert 'was killed by signal 9 (SIGKILL)' in str(e.value)
    assert 'OOM killer' in str(e.value)

def test_native_crash_reports_signal():
    with pytest.raises(BrokenProcessPool) as e:
        run_isolated(_kill_self, signal.SIGSEGV)

    assert f"was killed by signal {signal.SIGSEGV.value} (SIGSEGV)" in str(e.value)
    assert 'crash in native code' in str(e.value)

def test_hard_exit_reports_exit_code():
    with pytest.raises(BrokenProcessPool) as e:
        run_isolated(_exit_hard, 3)

    assert 'exited with code 3' in str(e.value)
