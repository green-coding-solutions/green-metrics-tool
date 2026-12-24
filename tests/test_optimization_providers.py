import pytest
from fastapi import Response

from optimization_providers import base
from optimization_providers.base import RunData, Reporter, Criticality

RUN_ID = '00000000-0000-0000-0000-000000000000'

def _counting_route(calls, name, result):
    async def route(run_id, user, **kwargs): # pylint: disable=unused-argument
        calls.append((name, kwargs.get('metric')))
        if isinstance(result, Exception):
            raise result
        return result
    return route

@pytest.fixture(name='calls')
def calls_fixture(monkeypatch):
    calls = []
    monkeypatch.setattr(base, 'get_run', _counting_route(calls, 'run', {'success': True, 'data': {'id': RUN_ID}}))
    monkeypatch.setattr(base, 'get_phase_stats_single', _counting_route(calls, 'phase_stats', RuntimeError('DB broken')))
    monkeypatch.setattr(base, 'get_notes', _counting_route(calls, 'notes', Response(status_code=204)))
    monkeypatch.setattr(base, 'get_network', _counting_route(calls, 'network', Response(status_code=204)))
    monkeypatch.setattr(base, 'get_measurements_single', _counting_route(calls, 'measurements', {'success': True, 'data': [[1]]}))
    return calls

def test_run_data_is_lazy_and_cached(calls):
    data = RunData(1, RUN_ID)
    assert calls == []

    assert data.run == {'id': RUN_ID}
    assert data.run == {'id': RUN_ID}
    assert calls == [('run', None)]

def test_run_data_measurements_cached_per_metric(calls):
    data = RunData(1, RUN_ID)
    data.measurements('cpu_energy_rapl_msr_component')
    data.measurements('cpu_energy_rapl_msr_component')
    data.measurements('psu_energy_ac_mcp_machine')
    assert calls == [('measurements', 'cpu_energy_rapl_msr_component'), ('measurements', 'psu_energy_ac_mcp_machine')]

def test_run_data_measurements_requires_metric(calls):
    data = RunData(1, RUN_ID)
    with pytest.raises(TypeError):
        data.measurements() # pylint: disable=no-value-for-parameter
    with pytest.raises(ValueError):
        data.measurements(None)
    assert calls == []

def test_run_data_errors_are_cached(calls):
    data = RunData(1, RUN_ID)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='Fetching phase_stats data for optimizations failed') as e:
            _ = data.phase_stats
        assert str(e.value.__cause__) == 'DB broken'
    assert calls == [('phase_stats', None)]

def test_run_data_empty_responses(calls):
    data = RunData(1, RUN_ID)
    assert data.network is None # allowed to be empty

    with pytest.raises(RuntimeError, match='Fetching notes data for optimizations failed'):
        _ = data.notes
    assert calls == [('network', None), ('notes', None)]

def test_failing_reporter_does_not_stop_others(calls, monkeypatch):
    executed = []
    logged = []

    def failing(self, data, repo_path): # pylint: disable=unused-argument
        executed.append('failing')
        _ = data.phase_stats

    def working(self, data, repo_path): # pylint: disable=unused-argument
        executed.append(('working', data.run['id'], repo_path))

    monkeypatch.setattr(base, 'reporters', [
        Reporter(failing, 'failing', Criticality.INFO, 'test', 'icon'),
        Reporter(failing, 'failing_again', Criticality.INFO, 'test', 'icon'),
        Reporter(working, 'working', Criticality.INFO, 'test', 'icon'),
        Reporter(working, 'ignored', Criticality.INFO, 'test', 'icon'),
    ])
    monkeypatch.setattr(base.error_helpers, 'log_error', lambda *messages, **kwargs: logged.append(messages[0]))

    base.run_reporters(1, RUN_ID, '/tmp/repo', ['ignored'])

    assert executed == ['failing', 'failing', ('working', RUN_ID, '/tmp/repo')]
    assert logged == ['Optimization reporter failing failed', 'Optimization reporter failing_again failed']
    assert calls == [('phase_stats', None), ('run', None)] # broken route only hit once
