import random
import re
import string
import subprocess
import os
import requests
from urllib.parse import urlparse, urlunparse, quote
from functools import cache

from lib.global_config import GlobalConfig
from lib.configuration_check_error import ConfigurationCheckError
from lib.encryption import encrypt_data, decrypt_data, is_encrypted_value, EncryptionConfigurationError

# Matches the userinfo part of a URI that uses HTTP-AUTH, e.g. https://user:pass@host/path
# Username is optional to also catch forms like https://:token@host/path
URI_CREDENTIALS_RE = re.compile(r'([a-zA-Z][a-zA-Z0-9+.\-]*://)[^\s/@:]*(?::[^\s/@]*)?@')

# Matches PEM encoded private key blocks (RSA, EC, OPENSSH, DSA, generic, encrypted, ...)
PRIVATE_KEY_RE = re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----', re.DOTALL)

REDACTED = '*****GMT-REDACTED*****'

# Usage scenario variables whose name matches this pattern carry secrets (passwords, tokens, ...).
# They are stored and displayed in their encrypted form only and are decrypted just-in-time by the
# ScenarioRunner when it replaces them into the usage_scenario. See encrypt_secret_usage_scenario_variables().
SECRET_USAGE_SCENARIO_VARIABLE_RE = re.compile(r'__GMT_VAR_SECRET_[\w]+__')

# Plaintext values registered at runtime (currently the decrypted secret usage scenario variables)
# that filter_sensitive_data() must scrub out of everything we print or persist.
_SENSITIVE_VALUES = set()

def register_sensitive_values(values):
    """
    Register plaintext values that filter_sensitive_data() will redact from now on. See
    ScenarioRunner.__init__, the only production caller: it clears any values left behind by a
    previous run before registering its own (see clear_sensitive_values()), so plaintext secrets
    never accumulate across runs of a long-lived worker process.
    """
    for value in values:
        if isinstance(value, str) and value:
            _SENSITIVE_VALUES.add(value)

def clear_sensitive_values():
    """Scrub registered plaintext secrets from process memory."""
    _SENSITIVE_VALUES.clear()

def filter_sensitive_data(text):
    if not text:
        return text
    text = URI_CREDENTIALS_RE.sub(rf'\1{REDACTED}@', text)
    text = PRIVATE_KEY_RE.sub(REDACTED, text)
    # Longest first: if a shorter registered secret is a substring of a longer one (e.g. "token" vs
    # "token123"), redacting the shorter one first would leave the longer secret's remainder exposed.
    for sensitive_value in sorted(_SENSITIVE_VALUES, key=len, reverse=True):
        text = text.replace(sensitive_value, REDACTED)
    return text

def filter_sensitive_data_structure(data):
    """
    Recursively apply filter_sensitive_data() to every string in a nested structure. Used for data
    that is serialized to JSON before being stored, where filtering the serialized string would miss
    values that JSON escaping has altered. Returns plain dicts/lists, so frozen structures like
    FrozenDict can be passed in.
    """
    if isinstance(data, str):
        return filter_sensitive_data(data)
    if isinstance(data, dict):
        return {key: filter_sensitive_data_structure(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [filter_sensitive_data_structure(value) for value in data]
    return data

# The above are defined before this import as lib.error_helpers imports them back from here (circular import)
from lib import error_helpers
from lib import host_platform
from lib.db import DB

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

# The two tag namespaces gmt_tmp_image_name() builds '<image>_<suffix>[_<worker>]' tags from, and
# host_platform.remove_gmt_tmp_images() matches its cleanup sweep against - kept as the single
# source of truth for both spellings so neither side can drift out of sync with the other.
GMT_TMP_IMAGE_SUFFIX_RUN = 'gmt_run_tmp'
GMT_TMP_IMAGE_SUFFIX_TEST = 'gmt_test_tmp'
GMT_KANIKO_BUILD_CACHE_VOLUME = 'green-metrics-tool_kaniko-build-cache'

# Marker container_name() below mixes into every test container/network name, together with the
# pytest-xdist worker id when there is one. A plain worker-id suffix ('-gw0') is not distinctive
# enough on its own - tests/conftest.py::_initial_container_cleanup() force-removes anything on the
# host ending in the current worker's suffix, and without this marker that match isn't scoped to
# this project at all, so on a shared dev machine or CI host it could catch an unrelated
# container that merely happens to end in the same worker-id-shaped string. Single source of truth
# shared by container_name() and that cleanup fixture, so both sides always agree.
GMT_TEST_CONTAINER_MARKER = 'gmt-test'

# Labels attached to every container GMT starts. They are attached on creation, so also a container
# that failed to start is labeled. ScenarioRunner.cleanup() reaps containers by these labels.
# The run marker is only set under pytest-xdist, so that parallel workers only reap their own containers.
GMT_CONTAINER_LABEL = 'green-metrics-tool.container'
GMT_RUN_MARKER_LABEL = 'green-metrics-tool.run-marker'

def container_labels():
    labels = ['--label', f"{GMT_CONTAINER_LABEL}=true"]
    if worker_id := get_test_worker_id():
        labels += ['--label', f"{GMT_RUN_MARKER_LABEL}={worker_id}"]
    return labels

def get_test_worker_id():
    # pytest-xdist sets this to 'gw0', 'gw1', ... in each worker process, and leaves it
    # unset when pytest is run without -n (or when not running under pytest at all).
    worker = os.environ.get('PYTEST_XDIST_WORKER')
    if not worker:
        return None
    # Zero-pad the numeric part ('gw1' -> 'gw001') so every worker id this session hands out is
    # the same fixed width. This is the single source of truth every worker-suffixed name
    # (containers, networks, schemas, docker image tags, ...) is built from, so padding it here -
    # once - means none of those downstream consumers can suffer a numeric-prefix collision
    # (e.g. plain substring/prefix matching 'gw1' against 'gw10'..'gw19') without each of them
    # needing their own anchoring logic. 3 digits comfortably covers any realistic worker count.
    match = re.fullmatch(r'gw(\d+)', worker)
    if not match:
        return worker
    return f'gw{int(match.group(1)):03d}'

def get_test_worker_count():
    # pytest-xdist sets this alongside PYTEST_XDIST_WORKER (see get_test_worker_id() above) in every
    # worker process, to the total number of workers in the session. Unset when pytest runs without
    # -n, or when not running under pytest at all - in which case there is exactly one process
    # competing for the host, so returning 1 lets callers divide by this unconditionally.
    count = os.environ.get('PYTEST_XDIST_WORKER_COUNT')
    if not count or not count.isdigit() or int(count) < 1:
        return 1
    return int(count)

def is_test_run():
    # pytest sets this for the duration of every test (setup/call/teardown, inherited by any
    # subprocess spawned meanwhile), regardless of whether -n/xdist is in use - unlike
    # get_test_worker_id() above, which is only non-None under -n. Used by container_name() and
    # gmt_tmp_image_name() below (and host_platform.remove_gmt_tmp_images()) to keep test-built
    # names/tags in a namespace entirely separate from production ones, so cleanup sweeps can
    # never cross-match between the two - which they previously could whenever a test ran without
    # -n, since both then produced the exact same unsuffixed production name/tag.
    # We need to also check the GlobalConfig as tests can also make a subprocess call and clear the env()
    return bool(os.environ.get('PYTEST_CURRENT_TEST')) or GlobalConfig().config['postgresql']['host'] == 'test-green-coding-postgres-container'

def container_name(base_name):
    # Suffixed with GMT_TEST_CONTAINER_MARKER (plus the pytest-xdist worker id, when running under
    # -n, so that parallel test workers never fight over the same container/network name) whenever
    # this is a test run; unsuffixed in production. Single source of truth shared by ScenarioRunner
    # (production naming, lib/scenario_runner.py), the test suite's own assertions
    # (tests/test_functions.py), and tests/conftest.py::_initial_container_cleanup(), so all three
    # always agree.
    if not is_test_run():
        return base_name
    worker_id = get_test_worker_id()
    suffix = f'{GMT_TEST_CONTAINER_MARKER}-{worker_id}' if worker_id else GMT_TEST_CONTAINER_MARKER
    return f"{base_name}-{suffix}"

def gmt_tmp_image_name(cleaned_base_name):
    # Same worker-id suffixing as container_name(), but for the '<image>_<suffix>' docker image
    # tags ScenarioRunner._clean_image_name() builds - a machine-wide, cross-run cache/build-cache
    # resource (unlike containers/networks, it's deliberately reused between separate runs), so
    # without a worker suffix, concurrent workers building the same base image would race on the
    # exact same tag, and host_platform.remove_gmt_tmp_images()'s cache-clearing sweep could rm -f
    # an image another worker is still mid-build/mid-use on. cleaned_base_name must already be
    # through _clean_image_name()'s own charset/lowercase cleanup (or, for test assertions, be a
    # literal that's already known to be clean, e.g. 'alpine'). Single source of truth shared by
    # ScenarioRunner and the test suite's own assertions, so both sides always agree.
    worker_id = get_test_worker_id()
    suffix = GMT_TMP_IMAGE_SUFFIX_TEST if is_test_run() else GMT_TMP_IMAGE_SUFFIX_RUN
    name = f"{cleaned_base_name}_{suffix}"
    return f"{name}_{worker_id}" if worker_id else name

def kaniko_build_cache_volume_name():
    # Docker volume mounted into the kaniko builder to cache layers / stages across all builds of one run.
    # Suffixed with the pytest-xdist worker id so parallel test workers never share or delete each other's cache.
    worker_id = get_test_worker_id()
    return f"{GMT_KANIKO_BUILD_CACHE_VOLUME}_{worker_id}" if worker_id else GMT_KANIKO_BUILD_CACHE_VOLUME

def remove_git_suffix(url):
    if url.endswith('.git'):
        return url[:-4]
    return url

# Forges where 'owner/repo' and 'owner/repo.git' are guaranteed to be the same repository.
# Only for these the .git suffix is stripped, as plain git servers (cgit, dumb HTTP, gitweb)
# may serve a literal 'repo.git' directory where stripping the suffix would break the clone.
KNOWN_GIT_FORGE_HOSTS = frozenset(['github.com', 'gitlab.com', 'bitbucket.org', 'codeberg.org'])
_DEFAULT_PORTS = {'http': 80, 'https': 443, 'ssh': 22, 'git': 9418}
_SSH_SHORTHAND_REGEX = re.compile(r'^(?P<user>[^@/:]+@)(?P<host>[^/:]+):(?P<path>.+)$')

def _is_known_git_forge(hostname):
    return hostname.removeprefix('www.') in KNOWN_GIT_FORGE_HOSTS

def _normalize_repo_path(path, hostname):
    path = path.rstrip('/')
    if _is_known_git_forge(hostname):
        path = remove_git_suffix(path).rstrip('/')
    return path

def normalize_repo_url(url):
    """
    Bring a git repository URL into a canonical form so that the same repository always ends up
    with the same string in the DB (runs.uri, jobs.url, watchlist.repo_url).

    - trims whitespace and trailing slashes
    - lowercases scheme and host and drops default ports
    - strips a trailing '.git', but only for KNOWN_GIT_FORGE_HOSTS
    - SSH shorthand (git@host:owner/repo.git) stays SSH shorthand: SSH <-> HTTPS conversion
      would change the authentication semantics
    - path case and userinfo (credentials) are left untouched

    Anything that is not a http(s)/ssh/git URL or SSH shorthand is returned unchanged (only trimmed).
    The migrations/2026_12_01_normalize_repo_urls.sql migration mirrors this logic for existing rows.
    """
    if url is None:
        return None

    url = url.strip()

    if '://' not in url:
        match = _SSH_SHORTHAND_REGEX.match(url)
        if not match:
            return url
        host = match.group('host').lower()
        return f"{match.group('user')}{host}:{_normalize_repo_path(match.group('path'), host)}"

    parsed_url = urlparse(url)
    scheme = parsed_url.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return url

    # Do not rebuild the netloc from parsed_url.hostname / .username as this would mangle
    # credentials containing special characters. Only touch the host[:port] part.
    userinfo, at_sign, hostport = parsed_url.netloc.rpartition('@')
    hostport = hostport.lower()
    default_port_suffix = f":{_DEFAULT_PORTS[scheme]}"
    if hostport.endswith(default_port_suffix):
        hostport = hostport.removesuffix(default_port_suffix)

    hostname = parsed_url.hostname or ''
    path = _normalize_repo_path(parsed_url.path, hostname)

    return urlunparse((scheme, f"{userinfo}{at_sign}{hostport}", path, parsed_url.params, parsed_url.query, parsed_url.fragment))

def _get_uri_userinfo(parsed_uri):
    """
    Rebuild the raw 'user:pass' (or 'user') userinfo string of an already-parsed URI.
    Returns None if the URI carried no credentials.
    """
    if not (parsed_uri.username or parsed_uri.password):
        return None
    return f"{parsed_uri.username or ''}:{parsed_uri.password}" if parsed_uri.password else (parsed_uri.username or '')

def _set_uri_userinfo(parsed_uri, userinfo):
    host = parsed_uri.hostname or ''
    if parsed_uri.port:
        host += f":{parsed_uri.port}"
    netloc = f"{userinfo}@{host}" if userinfo else host
    return urlunparse((parsed_uri.scheme, netloc, parsed_uri.path, parsed_uri.params, parsed_uri.query, parsed_uri.fragment))

def strip_uri_userinfo(uri):
    """
    Split a URI into a credential-free URI and its raw userinfo ('user:pass' or 'user').
    Returns (clean_uri, userinfo), where userinfo is None if the URI carried no credentials.
    """
    parsed_uri = urlparse(uri)
    userinfo = _get_uri_userinfo(parsed_uri)
    if userinfo is None:
        return uri, None

    return _set_uri_userinfo(parsed_uri, None), userinfo

def inject_uri_userinfo(uri, userinfo):
    """
    Embed a raw 'user:pass' (or 'user') userinfo string into a URI, replacing any userinfo already present.
    Returns the URI unchanged if userinfo is falsy.
    """
    if not userinfo:
        return uri
    return _set_uri_userinfo(urlparse(uri), userinfo)

def encrypt_uri_credentials(uri):
    """
    Strip credentials off a URI and re-embed them encrypted, for safe storage in the DB.
    Returns the URI unchanged if it carries no credentials.
    Raises EncryptionConfigurationError (from lib.encryption) if credentials are present but no
    encryption key is configured.
    """
    clean_uri, userinfo = strip_uri_userinfo(uri)
    if userinfo is None:
        return uri
    return inject_uri_userinfo(clean_uri, encrypt_data(userinfo))

def decrypt_userinfo(userinfo):
    """
    Decrypt a userinfo string (as previously returned by strip_uri_userinfo, possibly encrypted
    via encrypt_uri_credentials) if it carries the encrypted-value prefix; otherwise return it
    unchanged. Returns None if userinfo is falsy.

    Deliberately does NOT re-embed the result into a URI: putting credentials back into a URI
    that is then passed as a subprocess argument (e.g. to git) leaks them to any local user via
    `ps` or `/proc/<pid>/cmdline`. Callers needing to authenticate a subprocess should instead
    split the result with split_userinfo() and pass the parts via environment variables or a
    credential helper (see ScenarioRunner._get_git_environment).
    """
    if not userinfo:
        return None
    if is_encrypted_value(userinfo):
        return decrypt_data(userinfo)
    return userinfo

def split_userinfo(userinfo):
    """
    Split a raw 'user:pass' or 'user' userinfo string (as returned by strip_uri_userinfo or
    decrypt_userinfo) into (username, password). Both are '' if userinfo is falsy; password is
    '' if userinfo has no ':'.
    """
    if not userinfo:
        return '', ''
    username, _, password = userinfo.partition(':')
    return username, password

def is_secret_usage_scenario_variable(key):
    """
    True if a usage scenario variable name marks the variable as holding a secret, i.e. it follows
    the __GMT_VAR_SECRET_*__ convention.
    """
    return SECRET_USAGE_SCENARIO_VARIABLE_RE.fullmatch(key) is not None

def quote_for_single_quotes(value):
    """
    Escape a value so it can be placed inside a single-quoted POSIX shell string, as done by the
    __GMT_VAR_*__|quote modifier in a usage_scenario: '__GMT_VAR_PROMPT__|quote'.
    Each ' closes the quoted string, adds a double-quoted ' and reopens it, like shlex.quote() does.
    The surrounding single quotes must be put in the usage_scenario itself.
    """
    return value.replace("'", "'\"'\"'")

def encrypt_secret_usage_scenario_variables(usage_scenario_variables):
    """
    Return a copy of the usage scenario variables where every secret variable carries its encrypted
    value, which is what gets stored in the DB and displayed in the frontend. Values that are already
    encrypted are passed through unchanged, so a dict can be round-tripped (submit -> display ->
    re-submit) without ever needing the plaintext again.
    Raises EncryptionConfigurationError if a plaintext secret is present but no encryption key is
    configured.
    """
    if not usage_scenario_variables:
        return usage_scenario_variables

    encrypted_variables = {}
    for key, value in usage_scenario_variables.items():
        if is_secret_usage_scenario_variable(key) and isinstance(value, str) and not is_encrypted_value(value):
            value = encrypt_data(value)
        encrypted_variables[key] = value

    return encrypted_variables

def redact_secret_usage_scenario_variables(usage_scenario_variables):
    """
    Return a copy of the usage scenario variables where every secret variable value is replaced by
    the redaction marker. Fallback for storing variables on machines that have no encryption key
    configured, where the encrypted form is not available but the plaintext must never be persisted.
    """
    if not usage_scenario_variables:
        return usage_scenario_variables

    return {
        key: REDACTED if is_secret_usage_scenario_variable(key) else value
        for key, value in usage_scenario_variables.items()
    }

def decrypt_secret_usage_scenario_variables(usage_scenario_variables):
    """
    Return a copy of the usage scenario variables with the plaintext of every encrypted secret
    variable. Secrets that are not encrypted (e.g. supplied directly on the CLI) are passed through
    unchanged. The result must never be stored or printed - see register_sensitive_values().
    Raises EncryptionConfigurationError if a secret is encrypted but cannot be decrypted here.
    """
    if not usage_scenario_variables:
        return usage_scenario_variables

    decrypted_variables = {}
    for key, value in usage_scenario_variables.items():
        if is_secret_usage_scenario_variable(key) and isinstance(value, str) and is_encrypted_value(value):
            value = decrypt_data(value)
        decrypted_variables[key] = value

    return decrypted_variables

def get_git_api(parsed_url):

    if parsed_url.netloc == '' and '@' in parsed_url.path: # this could be an SSH git shorthand, we allow this but cannot determine API
        return [None, None]

    hostname = parsed_url.hostname or ''

    if hostname in ['github.com', 'www.github.com']:
        return [f"https://api.github.com/repos/{remove_git_suffix(parsed_url.path.strip(' /'))}", 'github']

    if hostname in ['gitlab.com', 'www.gitlab.com']:
        return [f"https://gitlab.com/api/v4/projects/{remove_git_suffix(parsed_url.path.strip(' /')).replace('/', '%2F')}/repository", 'gitlab']

    # Alternative:

    # assume gitlab private hosted
    api_host = hostname
    if parsed_url.port:
        api_host += f":{parsed_url.port}"

    # repo_url can come from watchlist rows, where it is stored with its userinfo encrypted
    # (see encrypt_uri_credentials) - decrypt it back to real credentials before using it as
    # Basic auth, otherwise the ciphertext itself would be sent to the git host and rejected.
    try:
        userinfo = decrypt_userinfo(_get_uri_userinfo(parsed_url))
    except EncryptionConfigurationError as exc:
        raise RuntimeError(f"Cannot authenticate against {hostname}: stored credentials are encrypted but no decryption key is configured on this server") from exc

    if userinfo is not None:
        api_host = f"{userinfo}@{api_host}"
    return [f"https://{api_host}/api/v4/projects/{remove_git_suffix(parsed_url.path.strip(' /')).replace('/', '%2F')}/repository", 'custom']

def get_git_api_headers(git_api):
    # The token is only ever sent to api.github.com. GitLab and custom hosts must never receive it.
    if git_api != 'github':
        return {}

    token = GlobalConfig().config.get('cluster', {}).get('github_api_token')
    if not token:
        return {}

    return {'Authorization': f"Bearer {token}"}


def check_repo(repo_url, branch='main'):
    parsed_url = urlparse(repo_url)
    [url, git_api] = get_git_api(parsed_url)
    if git_api == 'github':
        url = f"{url}/commits?per_page=1&sha={quote(branch, safe='')}"
    elif git_api in ('gitlab', 'custom'):
        url = f"{url}/commits?per_page=1"
    else:
        error_helpers.log_error('Unknown git repo type detected. Skipping further validation for now.',repo_url=repo_url)
        return

    try:
        response = requests.get(url, headers=get_git_api_headers(git_api), timeout=10)
    except Exception as exc:
        error_helpers.log_error(f"Request to {git_api} API failed",url=url,exception=str(exc))
        raise RuntimeError(f"Could not find repository {repo_url} and branch {branch}. Is the repo publicly accessible, not empty and does the branch {branch} exist?") from exc

    if response.status_code == 200:
        return

    message = _extract_api_message(response)

    # ---- Rate limit detection (works even on 403) ----
    if response.status_code == 403 and isinstance(message, str) and message.startswith("API rate limit exceeded"):
        error_helpers.log_error(f"{git_api} rate limit exceeded while accessing {repo_url}. Skipping repo validation - Consider setting cluster.github_api_token in config.yml.")
        return

    # We early return here in case of custom API and only do a warning,
    # bc often times the SSH or token which might be supplied in the URL is too restrictive then and cannot be used to query the commits also
    # However we must check the commits endpoint bc this tells us if the repo is non empty or not
    if git_api == 'custom':
        error_helpers.log_error(f"Connect to {git_api} API was possible, but return code was not 200",url=url,status_code=response.status_code,status_text=response.text)
        return

    if response.status_code == 403:
        raise PermissionError(
            f"Access denied (403) for repository {repo_url}. "
            f"Repo may be private or credentials are insufficient."
        )

    if response.status_code == 404:
        ssh_hint = ''
        if parsed_url.scheme in ('http', 'https'):
            ssh_hint = ' If this is a private repository, use the SSH URL (e.g. git@github.com:owner/repo.git) instead of the HTTPS URL, and configure an SSH key in your account settings.'
        raise RuntimeError(f"Could not find repository {repo_url} and branch {branch}. Is the repo publicly accessible, not empty and does the branch {branch} exist?{ssh_hint}")

    raise RuntimeError(f"Repository returned bad status code ({response.status_code}). Is the repo ({repo_url}) publicly accessible, not empty and does the branch {branch} exist?")

def _extract_api_message(response):
    try:
        data = response.json()
        return data.get("message", "") if isinstance(data, dict) else ""
    except Exception: # pylint: disable=broad-exception-caught
        return response.text or ""

def get_repo_last_marker(repo_url, marker, branch=None):

    parsed_url = urlparse(repo_url)
    [url, git_api] = get_git_api(parsed_url)

    if marker == 'tags':
        access_key = 'name' if git_api == 'github' else 'name'
    elif marker == 'commits':
        access_key = 'sha' if git_api == 'github' else 'id'
    else:
        raise ValueError(f"Calling get_repo_last_marker with unknown marker: {marker}")

    url = f"{url}/{marker}?per_page=1"
    if branch:
        if git_api == 'github':
            url += f"&sha={quote(branch, safe='')}"
        elif git_api in ('gitlab', 'custom'):
            url += f"&ref_name={quote(branch, safe='')}"

    try:
        response = requests.get(url, headers=get_git_api_headers(git_api), timeout=10)
    except Exception as exc:
        error_helpers.log_error('Request to GitHub API failed',url=url,exception=str(exc))
        raise RuntimeError(f"Could not find repository {repo_url}. Is the repository publicly accessible and not empty?") from exc

    if response.status_code != 200:
        error_helpers.log_error('Request to GitHub API failed',url=url,status_code=response.status_code,status_text=response.text)
        raise RuntimeError(f"Could not find repository {repo_url} - Is the repository public and a GitHub or GitLab repository?")
    data = response.json()
    if not data:
        return None
    return data[0][access_key] # We assume it is sorted DESC

def get_watchlist_item(repo_url):
    query = """
            SELECT
                *
            FROM
                watchlist
            WHERE repo_url = %s
            """
    data = DB().fetch_one(query, (repo_url, ), fetch_mode='dict')
    if data is None or data == []:
        return None
    return data


# for pandas dataframes that are grouped and diffed
def df_fill_mean(group):
    group.iloc[0] = group.mean(skipna=True)
    return group


def get_network_interfaces(mode='all'):
    if host_platform.is_windows():
        raise RuntimeError('get_network_interfaces is not supported on Windows hosts')

    # Path to network interfaces in sysfs
    sysfs_net_path = '/sys/class/net'

    if mode not in ['all', 'virtual', 'physical']:
        raise RuntimeError('get_network_interfaces supports only all, virtual and physical')

    # List all interfaces in /sys/class/net
    interfaces = os.listdir(sysfs_net_path)
    selected_interfaces = []

    for interface in interfaces:
        # Check if the interface is not a virtual one
        # Virtual interfaces typically don't have a device directory or are loopback
        if mode == 'all':
            selected_interfaces.append(interface)
        else:
            device_path = os.path.join(sysfs_net_path, interface, 'device')
            if mode == 'physical' and os.path.exists(device_path):  # If the 'device' directory exists, it's a physical device
                selected_interfaces.append(interface)
            elif mode == 'virtual' and not os.path.exists(device_path):  # If the 'device' directory exists, it's a physical device
                selected_interfaces.append(interface)

    return selected_interfaces

def randomword(length):
    letters = string.ascii_lowercase
    return ''.join(random.choice(letters) for i in range(length))

def get_run_data(run_name):
    query = """
            SELECT
                *
            FROM
                runs
            WHERE name = %s
            """
    data = DB().fetch_one(query, (run_name, ), fetch_mode='dict')
    if data is None or data == []:
        return None
    return data

## Parse a string so that the first letter, and any letter after a _, is capitalized
## E.g. 'foo_bar' -> 'FooBar'
def get_pascal_case(in_string):
    return ''.join([s.capitalize() for s in in_string.split('_')])

SENSITIVE_CONFIG_KEYS = frozenset({
    'token',
    'electricity_maps_token',
    'password',
    'secret',
    'api_key',
    'auth_token',
    'github_api_token',
})

def sanitize_config(value, _redacted='__REDACTED__'):
    if isinstance(value, dict):
        return {
            k: _redacted if isinstance(k, str) and k.lower() in SENSITIVE_CONFIG_KEYS else sanitize_config(v, _redacted)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_config(item, _redacted) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_config(item, _redacted) for item in value)
    return value

def get_metric_providers(config, disabled_metric_providers=None):
    architecture = get_architecture()

    if 'metric_providers' not in config['measurement'] or config['measurement']['metric_providers'] is None:
        raise RuntimeError('You must set the "metric_providers" key under \
            "measurement" and set at least one provider.')

    # we are checking for none, since we believe that YAML parsing can never return an empty list
    # which should also be checked for then
    if architecture not in config['measurement']['metric_providers'] or \
            config['measurement']['metric_providers'][architecture] is None:
        metric_providers = {}
    else:
        metric_providers = config['measurement']['metric_providers'][architecture]

    if 'common' in config['measurement']['metric_providers']:
        if config['measurement']['metric_providers']['common'] is not None:
            metric_providers = {**metric_providers, **config['measurement']['metric_providers']['common']}

    if disabled_metric_providers:
        metric_providers = {key: value for key, value in metric_providers.items() if key.rsplit('.', maxsplit=1)[-1] not in disabled_metric_providers}

    return metric_providers

def get_metric_providers_names(config):
    metric_providers = get_metric_providers(config)
    metric_providers_keys = metric_providers.keys()
    return [(m.split('.')[-1]) for m in metric_providers_keys]

def get_architecture():
    return host_platform.get_architecture_name()


# IA32_MISC_PACKAGE_CTLS (MSR 0xBC): bit 0 is ENERGY_FILTERING_ENABLE, bits 63:1 are reserved.
# The whole register must read 0 on every CPU (thus all packages) so that also future additions are caught.
# AMD does not implement this MSR.
def check_rapl_energy_filtering_deactivated():
    if host_platform.is_amd_cpu():
        return

    result = subprocess.run(['sudo', '/usr/sbin/rdmsr', '-a', '-d', '0xbc'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=False, encoding='UTF-8', errors='replace')
    values = result.stdout.split()
    if result.returncode != 0 or not values or not all(v.isdigit() for v in values):
        raise ConfigurationCheckError(f"Could not read IA32_MISC_PACKAGE_CTLS (MSR 0xBC) to check for RAPL energy filtering. msr-tools and the msr kernel module are required for RAPL MSR providers. Output: {result.stdout.strip()} {result.stderr.strip()}")

    values = [int(v) for v in values]
    read = ', '.join(f"{v} on {values.count(v)}/{len(values)} CPUs" for v in sorted(set(values)))

    if set(values) == {0}:
        return
    if set(values) <= {0, 1}:
        raise ConfigurationCheckError(f"RAPL energy filtering is active (MSR 0xBC bit 0) and will skew results! Read: {read}")
    raise ConfigurationCheckError(f"IA32_MISC_PACKAGE_CTLS (MSR 0xBC) must read 0 but has reserved / unknown bits set, which might alter RAPL readings. Read: {read}")

def normalize_timestamp(time_str):
    # we use microsecond timestamps internally
    # some outputs give us second, millisecond or nanosecond ... so we normalize those
    length = len(time_str)

    # Important: Before we had here a 10,19 timestamp and where upgrading it from second to
    # microsecond precision. This lead to errors in correct phase attribution by ghosting into previous phases
    # Timing must be at least microsecond precision
    if length < 16 or length > 19:
        raise ValueError(f"Invalid time string length: {length} for time string: {time_str}. Must be between 16 and 19 characters.")

    return time_str.ljust(16,'0')[:16] # Pad with spaces on the right and Truncate to 16 characters. no ifs and counting ... just do.

@cache
def find_own_cgroup_name():
    if host_platform.is_windows():
        raise RuntimeError('Cgroup detection is not supported on Windows hosts')

    current_pid = os.getpid()
    with open(f"/proc/{current_pid}/cgroup", 'r', encoding='utf-8', errors='replace') as file:
        lines = file.readlines()
        found_cgroups = len(lines)
        if found_cgroups != 1:
            raise RuntimeError(f"Could not find GMT\'s own cgroup or found too many. Amount: {found_cgroups}")
        return lines[0].split('/')[-1].strip()


def runtime_dir():
    if host_platform.is_windows():
        return os.environ.get("TEMP") or os.environ.get("TMP") or str(host_platform.get_tmp_root())

    uid = os.getuid()

    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and os.access(xdg, os.W_OK):
        return xdg

    run_user = f"/run/user/{uid}"
    if os.path.isdir(run_user) and os.access(run_user, os.W_OK):
        return run_user

    return "/tmp"


def _trim_cell(value, width):
    text = '' if value is None else str(value)
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[:width - 3] + '...'


def print_simple_table(headers, rows, max_column_width=60):
    if not rows:
        print('No rows to display')
        return

    widths = [len(header) for header in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = min(max(widths[idx], len('' if cell is None else str(cell))), max_column_width)

    def fmt(row):
        return ' | '.join(_trim_cell(cell, widths[idx]).ljust(widths[idx]) for idx, cell in enumerate(row))

    print(fmt(headers))
    print('-+-'.join('-' * width for width in widths))
    for row in rows:
        print(fmt(row))
