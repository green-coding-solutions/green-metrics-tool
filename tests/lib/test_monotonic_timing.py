import unittest
from unittest.mock import Mock, patch

from lib.scenario_runner import ScenarioRunner


class TestScenarioRunnerMonotonicTimeout(unittest.TestCase):
    """Verify measurement total-duration checks use time.monotonic(), not wall-clock time."""

    def _make_runner(self, total_duration: float) -> ScenarioRunner:
        runner = object.__new__(ScenarioRunner)
        runner._measurement_total_duration = total_duration  # pylint: disable=protected-access
        runner._ScenarioRunner__notes_helper = Mock()  # pylint: disable=protected-access
        runner._ScenarioRunner__start_measurement = None  # pylint: disable=protected-access
        runner._ScenarioRunner__start_measurement_seconds = None  # pylint: disable=protected-access
        return runner

    @patch('lib.scenario_runner.time.time', side_effect=[1_000.0, 9_999.0])
    @patch('lib.scenario_runner.time.time_ns', return_value=1_000_000_000_000)
    @patch('lib.scenario_runner.time.monotonic', side_effect=[100.0, 105.0])
    def test_wall_clock_jump_forward_does_not_trigger_timeout(
        self, _mock_monotonic, _mock_time_ns, mock_time
    ):
        runner = self._make_runner(total_duration=60)
        runner._start_measurement()  # pylint: disable=protected-access
        runner._check_total_runtime_exceeded()  # pylint: disable=protected-access
        self.assertEqual(mock_time.call_count, 0)

    @patch('lib.scenario_runner.time.time_ns', return_value=1_000_000_000_000)
    @patch('lib.scenario_runner.time.monotonic', side_effect=[100.0, 161.0])
    def test_monotonic_elapsed_exceeding_limit_raises_timeout(
        self, _mock_monotonic, _mock_time_ns
    ):
        runner = self._make_runner(total_duration=60)
        runner._start_measurement()  # pylint: disable=protected-access
        with self.assertRaises(TimeoutError):
            runner._check_total_runtime_exceeded()  # pylint: disable=protected-access


if __name__ == '__main__':
    unittest.main()
