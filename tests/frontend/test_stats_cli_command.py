import ast
import re
from pathlib import Path

GMT_DIR = Path(__file__).resolve().parent.parent.parent

# The "Run in CLI" button on the stats page (frontend/js/stats.js::buildCliCommand) only emits
# runner.py switches whose value differs from the runner.py default. These tests make sure the
# defaults copied into the frontend never drift away from runner.py.

# runner.py switches that the frontend is expected to transport when they deviate from the default
TRANSPORTED_PREFIXES = ('dev_', 'measurement_')
TRANSPORTED_EXTRA = {'skip_unsafe', 'allow_unsafe', 'docker_prune', 'full_docker_prune'}


def _get_runner_defaults():
    """Return {dest: default} for every switch defined in runner.py, as argparse would resolve it."""
    tree = ast.parse((GMT_DIR / 'runner.py').read_text(encoding='utf-8'))
    defaults = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument'):
            continue
        switch = node.args[0].value
        if not switch.startswith('--'):
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords}
        if 'default' in keywords:
            default = ast.literal_eval(keywords['default'])
        elif 'action' in keywords and ast.literal_eval(keywords['action']) == 'store_true':
            default = False
        else:
            default = None
        defaults[switch[2:].replace('-', '_')] = default
    return defaults


def _get_frontend_defaults():
    """Return the CLI_ARGUMENT_DEFAULTS object literal from frontend/js/stats.js as a dict."""
    source = (GMT_DIR / 'frontend' / 'js' / 'stats.js').read_text(encoding='utf-8')
    match = re.search(r'const CLI_ARGUMENT_DEFAULTS = \{(.*?)\};', source, re.DOTALL)
    assert match, 'CLI_ARGUMENT_DEFAULTS not found in frontend/js/stats.js'

    defaults = {}
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith('//'):
            continue
        key, value = re.fullmatch(r'(\w+):\s*(.+?),?', line).groups()
        js_literals = {'true': True, 'false': False, 'null': None}
        defaults[key] = js_literals[value] if value in js_literals else ast.literal_eval(value)
    return defaults


def test_frontend_cli_defaults_match_runner():
    runner_defaults = _get_runner_defaults()
    frontend_defaults = _get_frontend_defaults()

    assert frontend_defaults, 'CLI_ARGUMENT_DEFAULTS in frontend/js/stats.js is empty'

    for key, frontend_default in frontend_defaults.items():
        assert key in runner_defaults, f"frontend/js/stats.js knows switch '{key}' which does not exist in runner.py"
        assert frontend_default == runner_defaults[key], \
            f"Default for '{key}' differs: frontend/js/stats.js has {frontend_default!r}, runner.py has {runner_defaults[key]!r}"
        assert type(frontend_default) is type(runner_defaults[key]), \
            f"Default type for '{key}' differs: frontend/js/stats.js has {type(frontend_default).__name__}, runner.py has {type(runner_defaults[key]).__name__}"


def test_frontend_cli_transports_all_relevant_runner_switches():
    runner_switches = _get_runner_defaults().keys()
    frontend_switches = _get_frontend_defaults().keys()

    expected = {s for s in runner_switches if s.startswith(TRANSPORTED_PREFIXES) or s in TRANSPORTED_EXTRA}
    missing = expected - frontend_switches
    assert not missing, f"runner.py switches missing in CLI_ARGUMENT_DEFAULTS of frontend/js/stats.js: {sorted(missing)}"
