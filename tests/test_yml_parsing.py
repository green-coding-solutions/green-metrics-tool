import os
import unittest

GMT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../')

from lib import utils
from lib.scenario_runner import ScenarioRunner

class TestYML(unittest.TestCase):

    def test_includes(self):
        test_root_file = 'tests/data/usage_scenarios/import_one_root.yml'
        name = 'test_' + utils.randomword(12)

        runner = ScenarioRunner(name=name, uri=GMT_DIR, uri_type='folder', filename=test_root_file, dev_no_system_checks=['check_steal_time'])
        runner._checkout_repository() # We need to do this to setup the file paths correctly

        runner._load_yml_file()
        result_obj = {'name': 'Import Test',
                    'services': {'test-container':
                                    {'image': 'alpine'}},
                    'flow': [{'name': 'Stress', 'container': 'test-container', 'commands': [{'type': 'console', 'command': 'echo 1'}]}]}

        self.assertEqual(result_obj, runner._usage_scenario_original)

    def test_(self):
        test_root_file = 'tests/data/usage_scenarios/import_two_root.yml'
        name = 'test_' + utils.randomword(12)

        runner = ScenarioRunner(name=name, uri=GMT_DIR, uri_type='folder', filename=test_root_file, dev_no_system_checks=['check_steal_time'])
        runner._checkout_repository() # We need to do this to setup the file paths correctly

        runner._load_yml_file()
        result_obj = {'name': 'my sample flow',
                      'author': 'Arne Tarara',
                      'description': 'test',
                      'services': {'my-database':
                                    {'some-key': 'something',
                                      'setup-commands': [{'command': 'cp /tmp/repo/test_1MB.jpg /usr/local/apache2/htdocs/test_1MB.jpg'}]
                                   }
                                 }
                     }

        print(f"actual: {runner._usage_scenario_original}")
        print(f"expect: {result_obj}")
        self.assertEqual(result_obj, runner._usage_scenario_original)


    def test_invalid_path(self):
        name = 'test_' + utils.randomword(12)
        test_root_file = 'tests/data/usage_scenarios/import_error.yml'
        runner = ScenarioRunner(name=name, uri=GMT_DIR, uri_type='folder', filename=test_root_file, dev_no_system_checks=['check_steal_time'])
        runner._checkout_repository() # We need to do this to setup the file paths correctly
        self.assertRaises(ValueError, runner._load_yml_file)

    def test_include_gmt_helper_literal_enables_playwright_ipc(self):
        runner = ScenarioRunner(name='test_' + utils.randomword(12), uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/include_gmt_helper_literal.yml', dev_no_system_checks=['check_steal_time'])
        runner._checkout_repository() # We need to do this to setup the file paths correctly

        runner._load_yml_file()

        self.assertIn('gmt-playwright-nodejs', runner._usage_scenario_original['services'])
        self.assertTrue(runner._ScenarioRunner__include_playwright_ipc)

    def test_include_gmt_helper_from_variable_enables_playwright_ipc(self):
        # The filename is only known after the variable is replaced, so the file text does not contain it
        runner = ScenarioRunner(name='test_' + utils.randomword(12), uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/include_gmt_helper_variable.yml', dev_no_system_checks=['check_steal_time'], usage_scenario_variables={'__GMT_VAR_HELPER__': 'gmt-playwright.yml'})
        runner._checkout_repository() # We need to do this to setup the file paths correctly

        runner._load_yml_file()

        self.assertIn('gmt-playwright-nodejs', runner._usage_scenario_original['services'])
        self.assertTrue(runner._ScenarioRunner__include_playwright_ipc)

    def test_plain_include_does_not_enable_playwright_ipc(self):
        runner = ScenarioRunner(name='test_' + utils.randomword(12), uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/import_one_root.yml', dev_no_system_checks=['check_steal_time'])
        runner._checkout_repository() # We need to do this to setup the file paths correctly

        runner._load_yml_file()

        self.assertFalse(runner._ScenarioRunner__include_playwright_ipc)
