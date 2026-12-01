import os
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from lib import utils
from lib.global_config import GlobalConfig

BASE_CONFIG_PATH = f"{os.path.dirname(os.path.realpath(__file__))}/../test-config.yml"

class FakeResponse:
    status_code = 200

    def json(self):
        return [{'sha': 'abc123', 'id': 'abc123'}]

@pytest.fixture(name='captured_requests')
def fixture_captured_requests(monkeypatch):
    captured = []

    def fake_get(url, **kwargs):
        captured.append({'url': url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(utils.requests, 'get', fake_get)
    return captured

# GlobalConfig is immutable, so write a modified copy of the test config and load that.
# conftest.py reloads the regular test config before every test.
def set_github_api_token(tmp_path, token):
    with open(BASE_CONFIG_PATH, encoding='utf-8') as file:
        config = yaml.safe_load(file)

    config['cluster']['github_api_token'] = token

    tmp_config = tmp_path / 'test-config-github-api-token.yml'
    tmp_config.write_text(yaml.safe_dump(config), encoding='utf-8')
    GlobalConfig().override_config(config_location=tmp_config.as_posix())

def test_get_git_api_headers_without_token(tmp_path):
    set_github_api_token(tmp_path, None)

    assert not utils.get_git_api_headers('github')

def test_get_git_api_headers_with_token(tmp_path):
    set_github_api_token(tmp_path, 'ghp_test')

    assert utils.get_git_api_headers('github') == {'Authorization': 'Bearer ghp_test'}

@pytest.mark.parametrize('git_api', ['gitlab', 'custom', None])
def test_get_git_api_headers_never_sends_token_to_other_hosts(tmp_path, git_api):
    set_github_api_token(tmp_path, 'ghp_test')

    assert not utils.get_git_api_headers(git_api)

def test_check_repo_sends_token_to_github(tmp_path, captured_requests):
    set_github_api_token(tmp_path, 'ghp_test')

    utils.check_repo('https://github.com/green-coding-solutions/green-metrics-tool', 'main')

    assert captured_requests[0]['headers'] == {'Authorization': 'Bearer ghp_test'}

def test_get_repo_last_marker_sends_token_to_github(tmp_path, captured_requests):
    set_github_api_token(tmp_path, 'ghp_test')

    assert utils.get_repo_last_marker('https://github.com/green-coding-solutions/green-metrics-tool', 'commits') == 'abc123'
    assert captured_requests[0]['headers'] == {'Authorization': 'Bearer ghp_test'}

def test_check_repo_does_not_send_token_to_gitlab(tmp_path, captured_requests):
    set_github_api_token(tmp_path, 'ghp_test')

    utils.check_repo('https://gitlab.com/green-coding-solutions/green-metrics-tool', 'main')

    assert captured_requests[0]['headers'] == {}

@pytest.mark.parametrize('branch', ['feature/#123-add-feature', 'feature/foo bar', 'release/1.0?x=1', 'a&b'])
def test_check_repo_url_encodes_branch(captured_requests, branch):
    utils.check_repo('https://github.com/example-org/example-repo', branch)

    parsed = urlparse(captured_requests[0]['url'])
    assert parsed.fragment == ''
    assert parse_qs(parsed.query)['sha'] == [branch]

@pytest.mark.parametrize('branch', ['feature/#123-add-feature', 'feature/foo bar', 'release/1.0?x=1', 'a&b'])
def test_get_repo_last_marker_url_encodes_github_branch(captured_requests, branch):
    utils.get_repo_last_marker('https://github.com/example-org/example-repo', 'commits', branch)

    parsed = urlparse(captured_requests[0]['url'])
    assert parsed.fragment == ''
    assert parse_qs(parsed.query)['sha'] == [branch]

@pytest.mark.parametrize('branch', ['feature/#123-add-feature', 'feature/foo bar', 'release/1.0?x=1', 'a&b'])
def test_get_repo_last_marker_url_encodes_gitlab_branch(captured_requests, branch):
    utils.get_repo_last_marker('https://gitlab.com/green-coding-solutions/green-metrics-tool', 'commits', branch)

    parsed = urlparse(captured_requests[0]['url'])
    assert parsed.fragment == ''
    assert parse_qs(parsed.query)['ref_name'] == [branch]

@pytest.mark.parametrize('url, expected', [
    # GitHub: .git suffix, trailing slashes, whitespace, case of scheme/host and default port
    ('https://github.com/green-coding-solutions/green-metrics-tool', 'https://github.com/green-coding-solutions/green-metrics-tool'),
    ('https://github.com/green-coding-solutions/green-metrics-tool.git', 'https://github.com/green-coding-solutions/green-metrics-tool'),
    ('https://github.com/green-coding-solutions/green-metrics-tool/', 'https://github.com/green-coding-solutions/green-metrics-tool'),
    ('https://github.com/green-coding-solutions/green-metrics-tool.git/', 'https://github.com/green-coding-solutions/green-metrics-tool'),
    ('  https://github.com/green-coding-solutions/green-metrics-tool.git  ', 'https://github.com/green-coding-solutions/green-metrics-tool'),
    ('HTTPS://GitHub.com:443/green-coding-solutions/Green-Metrics-Tool.git', 'https://github.com/green-coding-solutions/Green-Metrics-Tool'),
    ('https://www.github.com/o/r.git', 'https://www.github.com/o/r'),
    # other known forges, incl. GitLab nested groups
    ('https://gitlab.com/group/sub/project.git', 'https://gitlab.com/group/sub/project'),
    ('https://bitbucket.org/workspace/repo.git', 'https://bitbucket.org/workspace/repo'),
    ('https://codeberg.org/owner/repo.git', 'https://codeberg.org/owner/repo'),
    # credentials are kept untouched
    ('https://user:p%40ss@github.com/o/r.git', 'https://user:p%40ss@github.com/o/r'),
    ('https://oauth2:token@GitLab.com/o/r.git/', 'https://oauth2:token@gitlab.com/o/r'),
    # SSH stays SSH
    ('git@github.com:o/r.git', 'git@github.com:o/r'),
    ('git@GitHub.com:o/r.git/', 'git@github.com:o/r'),
    ('ssh://git@github.com:22/o/r.git', 'ssh://git@github.com/o/r'),
    ('ssh://git@github.com:2222/o/r.git', 'ssh://git@github.com:2222/o/r'),
    # unknown hosts keep .git (could be a literal directory on a plain git server) but are otherwise normalized
    ('https://git.example.com/repos/project.git', 'https://git.example.com/repos/project.git'),
    ('https://Git.Example.com:443/repos/project.git/', 'https://git.example.com/repos/project.git'),
    ('https://git.example.com:8443/repos/project', 'https://git.example.com:8443/repos/project'),
    ('http://git.example.com:80/project/', 'http://git.example.com/project'),
    ('git@git.example.com:project.git', 'git@git.example.com:project.git'),
    ('https://dev.azure.com/org/proj/_git/repo', 'https://dev.azure.com/org/proj/_git/repo'),
    # non-URLs are returned unchanged
    ('/home/node/green-metrics-tool', '/home/node/green-metrics-tool'),
    ('file:///home/node/repo.git', 'file:///home/node/repo.git'),
    (None, None),
])
def test_normalize_repo_url(url, expected):
    assert utils.normalize_repo_url(url) == expected

def test_normalize_repo_url_is_idempotent():
    url = 'HTTPS://GitHub.com:443/o/r.git/'
    assert utils.normalize_repo_url(utils.normalize_repo_url(url)) == utils.normalize_repo_url(url)

@pytest.mark.parametrize('url', [
    'https://gitlab.com/green-coding-solutions/green-metrics-tool.git',
    'https://gitlab.com/green-coding-solutions/green-metrics-tool.git/',
])
def test_get_git_api_strips_git_suffix_for_gitlab(url):
    assert utils.get_git_api(urlparse(url)) == ['https://gitlab.com/api/v4/projects/green-coding-solutions%2Fgreen-metrics-tool/repository', 'gitlab']

def test_get_git_api_strips_git_suffix_for_custom_gitlab():
    assert utils.get_git_api(urlparse('https://gitlab.example.com/group/project.git')) == ['https://gitlab.example.com/api/v4/projects/group%2Fproject/repository', 'custom']
