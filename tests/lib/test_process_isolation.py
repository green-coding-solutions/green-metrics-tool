import copy
import os
import pickle
import signal
from concurrent.futures.process import BrokenProcessPool

import pytest

from lib.global_config import GlobalConfig, FrozenDict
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

def _describe_config(config_part):
    return type(config_part).__name__, config_part['comparison_window']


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

def test_config_parts_can_be_passed_to_child():
    # GlobalConfig hands out FrozenDicts. Unpickling them in the child called __setitem__, which raises,
    # so the child died with exit code 1 before running the function (BrokenProcessPool in cron/client.py)
    cwl = GlobalConfig().config['cluster']['client']['control_workload']

    assert run_isolated(_describe_config, cwl) == ('FrozenDict', cwl['comparison_window'])

def test_frozen_dict_pickle_and_deepcopy_stay_frozen():
    config = GlobalConfig().config

    for clone in (pickle.loads(pickle.dumps(config)), copy.deepcopy(config)):
        assert clone == config
        assert isinstance(clone, FrozenDict)
        assert isinstance(clone['cluster'], FrozenDict) # nested dicts stay frozen as well
        with pytest.raises(TypeError, match='immutable'):
            clone['cluster'] = 'changed'
