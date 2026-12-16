import os
import subprocess
import io
import platform

GMT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../')

from contextlib import redirect_stdout, redirect_stderr
import pytest

from tests import test_functions as Tests
from lib.scenario_runner import ScenarioRunner
from lib.db import DB
from lib.utils import container_name


def test_volume_load_no_escape():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_etc_hosts.yml')

    try:
        with pytest.raises(ValueError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))

    expected_error = '/etc/hosts must not be in folder above root repo folder'
    assert str(e.value).startswith(expected_error), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')

def test_volume_load_escape_ok_with_allow_unsafe():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_etc_hosts.yml', allow_unsafe=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        # check that the volume was loaded
        ps = subprocess.run(
            ['docker', 'exec', container_name('test-container'), '/bin/sh',
            '-c', 'test -f /tmp/hosts && echo "File mounted"'],
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8',
            check=False,
        )
        out = ps.stdout
        err = ps.stderr

    assert "File mounted" in out, Tests.assertion_info('File mounted', f"out: {out} | err: {err}")

def test_load_files_from_within_gmt():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_within_proj.yml')

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        # check that the volume was loaded
        ps = subprocess.run(
            ['docker', 'exec', container_name('test-container'), '/bin/sh',
            '-c', 'test -f /tmp/test-file && echo "File mounted"'],
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8',
            check=False,
        )
        out = ps.stdout
        err = ps.stderr

    assert "File mounted" in out, Tests.assertion_info('File mounted', f"out: {out} | err: {err}")


def test_symlinks_should_fail():
    symlink_file = os.path.join(f"{GMT_DIR}/tests/data/tmp/", 'symlink')

    os.symlink('/etc/hosts', symlink_file)

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_symlinks_negative.yml')

    try:
        with pytest.raises(ValueError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))
        os.remove(symlink_file)

    expected_error = '../tmp/symlink must not be in folder above root repo folder'
    assert str(e.value).startswith(expected_error), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')

def test_volume_not_set_as_read_only_should_fail():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts.yml')

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))

    expected_error = 'We only allow readonly (ro) as parameter in volume mounts in safe mode. Volume: gmt-test-volume-delete-me:/tmp/test-volume - Try --allow-unsafe if you are running locally'
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')


def test_volume_without_allowed_mount_interpreted_as_missing_path():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts_readonly.yml')

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))

    expected_error = 'The mount path gmt-test-volume-delete-me could not be loaded or found at the specified path.'
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')

@pytest.mark.xdist_group(name="volume-loading")
def test_non_existent_but_allowed_volume_should_fail():
    # we do NOT create the volume here beforehand as we want the test to fail

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts.yml', allowed_volume_mounts=['gmt-test-volume-delete-me'])

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))

    expected_error = "Could not find volume 'gmt-test-volume-delete-me' locally from service: test-container. The volume must be created manually before it can be loaded. GMT does not create named volumes."
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')

@pytest.mark.xdist_group(name="volume-loading")
def test_non_existent_but_allowed_volume_should_fail_readonly():
    # we do NOT create the volume here beforehand as we want the test to fail

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts_readonly.yml', allowed_volume_mounts=['gmt-test-volume-delete-me,readonly'])

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))

    expected_error = "Could not find volume 'gmt-test-volume-delete-me' locally from service: test-container. The volume must be created manually before it can be loaded. GMT does not create named volumes."
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')


# The tests below all reference real, globally-named docker volumes ('gmt-test-volume-delete-me',
# '2g89huiwecjuShjg_Sdnufewiuasd') that are also hardcoded (unresolved, unsuffixed) into the
# usage_scenario YAML fixtures they load - lib/scenario_runner.py deliberately never applies
# worker-suffix resolution to named volume mounts (they may reference volumes a real user
# manages outside of GMT, so silently rewriting the name would be wrong there). That means, unlike
# containers/networks, these volumes are not made worker-unique automatically, so any two of these
# tests running concurrently on different xdist workers would race on the same volume name - even
# the two 'should_fail' tests above that only reference the name and never create it, since another
# worker creating the volume mid-test would make the volume unexpectedly exist for them too, and
# racing against their eventual `docker volume rm` in another test. Grouping them all onto a single
# worker via xdist_group serializes them relative to each other instead.
@pytest.mark.xdist_group(name="volume-loading")
def test_non_permitted_volume_should_fail():

    subprocess.check_output(['docker', 'volume', 'create', 'gmt-test-volume-delete-me'])

    try:
        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts_readonly.yml')

        try:
            with pytest.raises(RuntimeError) as e:
                with Tests.RunUntilManager(runner) as context:
                    context.run_until('setup_services')
        finally:
            container_running = Tests.check_if_container_running(container_name('test-container'))

        expected_error = 'The mount path gmt-test-volume-delete-me could not be loaded or found at the specified path.'
        assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
        assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')
    finally:
        subprocess.check_output(['docker', 'volume', 'rm', 'gmt-test-volume-delete-me'])

@pytest.mark.xdist_group(name="volume-loading")
def test_allowed_volume_rw_should_work():

    subprocess.check_output(['docker', 'volume', 'create', 'gmt-test-volume-delete-me'])

    try:
        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts.yml', allowed_volume_mounts=['gmt-test-volume-delete-me'])

        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
    finally:
        subprocess.check_output(['docker', 'volume', 'rm', 'gmt-test-volume-delete-me'])

@pytest.mark.xdist_group(name="volume-loading")
def test_allowed_volume_fails_bc_readonly():

    subprocess.check_output(['docker', 'volume', 'create', 'gmt-test-volume-delete-me'])

    try:
        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts_readonly.yml', allowed_volume_mounts=['gmt-test-volume-delete-me'])

        try:
            with pytest.raises(RuntimeError) as e:
                with Tests.RunUntilManager(runner) as context:
                    context.run_until('setup_services')
        finally:
            container_running = Tests.check_if_container_running(container_name('test-container'))

        expected_error = 'The mount path gmt-test-volume-delete-me could not be loaded or found at the specified path.'
        assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
        assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')
    finally:
        subprocess.check_output(['docker', 'volume', 'rm', 'gmt-test-volume-delete-me'])

@pytest.mark.xdist_group(name="volume-loading")
def test_allowed_volume_readonly_works():

    subprocess.check_output(['docker', 'volume', 'create', 'gmt-test-volume-delete-me'])

    try:
        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_non_bind_mounts_readonly.yml', allowed_volume_mounts=['gmt-test-volume-delete-me,readonly'])

        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
    finally:
        subprocess.check_output(['docker', 'volume', 'rm', 'gmt-test-volume-delete-me'])



def test_load_volume_references():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_load_references.yml')

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        # check that the volume was loaded
        ps = subprocess.run(
            ['docker', 'exec', container_name('test-container-2'), '/bin/sh',
            '-c', 'test -f /tmp/test-file && echo "File mounted"'],
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8',
            check=False,
        )
        out = ps.stdout
        err = ps.stderr

    assert "File mounted" in out, Tests.assertion_info('File mounted', f"out: {out} | err: {err}")

def test_volume_loading_subdirectories_root():
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/subdir_volume_loading/usage_scenario.yml', dev_cache_build=False)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run()
    run_stderr = err.getvalue()
    run_stdout = out.getvalue()
    assert run_stderr == '', Tests.assertion_info('stderr empty', f"stderr: {run_stderr}")

    expect_content_testfile_root = f"stdout from process: ['docker', 'exec', '{container_name('test-container-root')}', 'grep', 'testfile-root-content', '/tmp/testfile-root'] testfile-root-content"
    assert expect_content_testfile_root in run_stdout, Tests.assertion_info(expect_content_testfile_root, f"expected output not in {run_stdout}")

    expect_extra_testfile_root = f"stdout from process: ['docker', 'exec', '{container_name('test-container-root')}', 'grep', 'testfile-root-content', '/tmp/testfile-root-extra-copied'] testfile-root-content"
    assert expect_extra_testfile_root in run_stdout, Tests.assertion_info(expect_extra_testfile_root, f"expected output not in {run_stdout}")

    expect_mounted_testfile = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile-content', '/tmp/testfile-correctly-mounted'] testfile-content"
    assert expect_mounted_testfile in run_stdout, Tests.assertion_info(expect_mounted_testfile, f"expected output not in {run_stdout}")

    expect_mounted_testfile_2 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile2-content', '/tmp/testfile2-correctly-mounted'] testfile2-content"
    assert expect_mounted_testfile_2 in run_stdout, Tests.assertion_info(expect_mounted_testfile_2, f"expected output not in {run_stdout}")

    expect_mounted_testfile_3 = f"stdout from process: ['docker', 'exec', '{container_name('test-container-root')}', 'grep', 'testfile3-content', '/tmp/testfile3-correctly-copied'] testfile3-content"
    assert expect_mounted_testfile_3 in run_stdout, Tests.assertion_info(expect_mounted_testfile_3, f"expected output not in {run_stdout}")

def test_volume_loading_subdirectories_subdir():
    runner = _volume_dot_path_runner("tests/data/usage_scenarios/subdir_volume_loading/subdir/usage_scenario_subdir.yml")

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run()
    run_stderr = err.getvalue()
    run_stdout = out.getvalue()
    assert run_stderr == '', Tests.assertion_info('stderr empty', f"stderr: {run_stderr}")

    expect_mounted_testfile_2 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile2-content', '/tmp/testfile2-correctly-mounted'] testfile2-content"
    assert expect_mounted_testfile_2 in run_stdout, Tests.assertion_info(expect_mounted_testfile_2, f"expected output not in {run_stdout}")

    expect_mounted_testfile_3 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile3-content', '/tmp/testfile3-correctly-mounted'] testfile3-content"
    assert expect_mounted_testfile_3 in run_stdout, Tests.assertion_info(expect_mounted_testfile_3, f"expected output not in {run_stdout}")

def test_volume_loading_subdirectories_subdir2():
    runner = _volume_dot_path_runner("tests/data/usage_scenarios/subdir_volume_loading/subdir/subdir2/usage_scenario_subdir2.yml", dev_cache_build=False)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run()
    run_stderr = err.getvalue()
    run_stdout = out.getvalue()
    assert run_stderr == '', Tests.assertion_info('stderr empty', f"stderr: {run_stderr}")

    expect_mounted_testfile_2 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile2-content', '/tmp/testfile2-correctly-mounted'] testfile2-content"
    assert expect_mounted_testfile_2 in run_stdout, Tests.assertion_info(expect_mounted_testfile_2, f"expected output not in {run_stdout}")

    expect_copied_testfile_2 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile2-content', '/tmp/testfile2-correctly-copied'] testfile2-content"
    assert expect_copied_testfile_2 in run_stdout, Tests.assertion_info(expect_copied_testfile_2, f"expected output not in {run_stdout}")

    expect_copied_testfile_3 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile3-content', '/tmp/testfile3-correctly-copied'] testfile3-content"
    assert expect_copied_testfile_3 in run_stdout, Tests.assertion_info(expect_copied_testfile_3, f"expected output not in {run_stdout}")

    expect_copied_testfile_4 = f"stdout from process: ['docker', 'exec', '{container_name('test-container')}', 'grep', 'testfile4-content', '/tmp/testfile4-correctly-copied'] testfile4-content"
    assert expect_copied_testfile_4 in run_stdout, Tests.assertion_info(expect_copied_testfile_4, f"expected output not in {run_stdout}")


def _volume_dot_path_runner(filename, *_, dev_cache_build=True, allowed_volume_mounts=None, allow_unsafe=False, skip_mount_inspect=False, dev_no_save=True):
    return ScenarioRunner(
        uri=GMT_DIR,
        uri_type='folder',
        filename=filename,
        dev_no_system_checks=True,
        dev_no_metrics=True,
        dev_no_phase_stats=True,
        dev_no_sleeps=True,
        dev_no_save=dev_no_save,
        dev_cache_build=dev_cache_build,
        allow_unsafe=allow_unsafe,
        dev_no_container_dependency_collection=True,
        skip_download_dependencies=True,
        allowed_volume_mounts=allowed_volume_mounts,
        skip_mount_inspect=skip_mount_inspect,
    )


@pytest.mark.parametrize('scenario_filename', [
    'tests/data/usage_scenarios/volume_load_dot_path_ro.yml',
    'tests/data/usage_scenarios/volume_load_dot_slash_path_ro.yml',
])
def test_volume_dot_path_safe(scenario_filename):
    mounted_file = os.path.basename(scenario_filename)
    created_file = os.path.join(GMT_DIR, f'tests/data/usage_scenarios/{mounted_file}.safe-write-check')
    runner = _volume_dot_path_runner(scenario_filename)

    if os.path.exists(created_file):
        os.remove(created_file)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        ps_read = subprocess.run(
            ['docker', 'exec', container_name('test-container'), '/bin/sh',
            '-c', f'test -f /tmp/repo_dir/{mounted_file} && echo "Scenario dir mounted"'],
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8',
            check=False,
        )
        out = ps_read.stdout
        err = ps_read.stderr
        ps_write = subprocess.run(
            ['docker', 'exec', container_name('test-container'), '/bin/sh',
            '-c', f'touch /tmp/repo_dir/{os.path.basename(created_file)}'],
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8',
            check=False,
        )
        returncode = ps_write.returncode
        write_err = ps_write.stderr

    assert "Scenario dir mounted" in out, Tests.assertion_info('Scenario dir mounted', f"out: {out} | err: {err}")
    assert returncode != 0, Tests.assertion_info('readonly mount rejects writes', f"returncode: {returncode} | err: {write_err}")
    assert os.path.exists(created_file) is False, Tests.assertion_info('host file absent', f"{created_file} should not have been created")


@pytest.mark.parametrize('scenario_filename', [
    'tests/data/usage_scenarios/volume_load_dot_path.yml',
    'tests/data/usage_scenarios/volume_load_dot_slash_path.yml',
])
def test_volume_dot_path_unsafe(scenario_filename):
    mounted_file = os.path.basename(scenario_filename)
    created_file = os.path.join(GMT_DIR, f'tests/data/usage_scenarios/{mounted_file}.unsafe-write-check')
    runner = _volume_dot_path_runner(scenario_filename, allow_unsafe=True)

    try:
        if os.path.exists(created_file):
            os.remove(created_file)

        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
            ps = subprocess.run(
                ['docker', 'exec', container_name('test-container'), '/bin/sh',
                '-c', f'test -f /tmp/repo_dir/{mounted_file} && touch /tmp/repo_dir/{os.path.basename(created_file)} && echo "Repo mounted rw"'],
                stderr=subprocess.PIPE,
                stdout=subprocess.PIPE,
                encoding='UTF-8',
                check=False,
            )
            out = ps.stdout
            err = ps.stderr

        assert "Repo mounted rw" in out, Tests.assertion_info('Repo mounted rw', f"out: {out} | err: {err}")
        assert os.path.exists(created_file), Tests.assertion_info('host file created', f"{created_file} was not created")
    finally:
        if os.path.exists(created_file):
            os.remove(created_file)

def _assert_gcb_stress_image_size(image_size):
    # Fixed ranges per architecture as a guard if the size calculation of docker changes
    if platform.machine() in ('arm64', 'aarch64'):
        assert 19000000 < image_size < 20000000, image_size
    else:
        assert 9000000 < image_size < 10000000, image_size

@pytest.mark.xdist_group(name="volume-loading")
def test_volume_inspect():

    ps = subprocess.run(
        ['docker', 'volume', 'inspect', '2g89huiwecjuShjg_Sdnufewiuasd'],
        check=False,
    )
    assert ps.returncode == 1, 'docker volume of 2g89huiwecjuShjg_Sdnufewiuasd seems to be present on file system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/stress_with_named_volume.yml', allow_unsafe=True)

    try:
        subprocess.check_output(['docker', 'volume', 'create', '2g89huiwecjuShjg_Sdnufewiuasd'])

        # fill the volume with 1 MB. docker system df only reports 4 significant digits (1.049MB)
        subprocess.check_output(['docker', 'run', '--rm', '-v', '2g89huiwecjuShjg_Sdnufewiuasd:/data', 'alpine', 'dd', 'if=/dev/zero', 'of=/data/file1', 'bs=1M', 'count=1'])

        # the collected data is reset in the cleanup when leaving the context. So it is copied inside
        with Tests.RunUntilManager(runner) as context:
            context.run_until('collect_image_sizes')
            image_size = runner._ScenarioRunner__service_image_sizes['test-container']
            mounts = {mount['type']: mount for mount in runner._ScenarioRunner__service_mounts['test-container']}

        _assert_gcb_stress_image_size(image_size)

        assert set(mounts.keys()) == {'repository', 'volume', 'bind'}, mounts

        assert mounts['repository']['size'] > 0, mounts
        assert mounts['repository']['target'] == '/tmp/repo', mounts

        assert mounts['volume']['name'] == '2g89huiwecjuShjg_Sdnufewiuasd', mounts
        assert mounts['volume']['ephemeral'] is False, mounts
        assert 1000000 < mounts['volume']['size'] < 1100000, mounts

        # relative bind mounts are part of the repository and thus not inspected
        assert mounts['bind']['in_repository'] is True, mounts
        assert mounts['bind']['readonly'] is True, mounts
        assert mounts['bind']['size'] is None, mounts

    finally:
        subprocess.check_output(['docker', 'volume', 'rm', '2g89huiwecjuShjg_Sdnufewiuasd'])

@pytest.mark.xdist_group(name="volume-loading")
def test_volume_inspect_skipped():
    ps = subprocess.run(['docker', 'volume', 'inspect', '2g89huiwecjuShjg_Sdnufewiuasd'], check=False)
    assert ps.returncode == 1, 'docker volume of 2g89huiwecjuShjg_Sdnufewiuasd seems to be present on file system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/stress_with_named_volume.yml', allow_unsafe=True, skip_mount_inspect=True)

    try:
        subprocess.check_output(['docker', 'volume', 'create', '2g89huiwecjuShjg_Sdnufewiuasd'])

        with Tests.RunUntilManager(runner) as context:
            context.run_until('collect_mounts')
            mounts = runner._ScenarioRunner__service_mounts['test-container']

        # the mounts are still logged, only no size is determined. Also not for the repository
        assert {mount['type'] for mount in mounts} == {'repository', 'volume', 'bind'}, mounts
        assert all(mount['size'] is None for mount in mounts), mounts
        volumes = [mount for mount in mounts if mount['type'] == 'volume']
        assert len(volumes) == 1 and volumes[0]['name'] == '2g89huiwecjuShjg_Sdnufewiuasd', volumes

    finally:
        subprocess.check_output(['docker', 'volume', 'rm', '2g89huiwecjuShjg_Sdnufewiuasd'])


## Ephemeral volumes
# Named volumes declared in the top-level 'volumes' key are created by GMT under a unique name for the run
# and removed in cleanup(). They are grouped with the other volume tests as they share global volume names.

EPHEMERAL_VOLUME = 'gmt-test-ephemeral-volume'

def _ephemeral_volumes():
    # all GMT created volumes for the logical name, independent of the unique prefix
    return subprocess.check_output(
        ['docker', 'volume', 'ls', '-q', '--filter', 'label=gmt.ephemeral=true', '--filter', f"label=gmt.volume={EPHEMERAL_VOLUME}"],
        encoding='UTF-8'
    ).split()

def _mounted_volume_names(container):
    return subprocess.check_output(
        ['docker', 'inspect', container, '--format', '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}'],
        encoding='UTF-8'
    ).split()

@pytest.mark.xdist_group(name="volume-loading")
@pytest.mark.parametrize('allow_unsafe', [False, True])
def test_ephemeral_volume_shared_and_removed(allow_unsafe):
    assert not _ephemeral_volumes(), 'Lingering ephemeral volumes found on system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral.yml', allow_unsafe=allow_unsafe, dev_no_save=False) # the containers are read from the DB

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run() # the 'Read' flow fails if the file written by test-container is not visible in test-container-2

    assert not _ephemeral_volumes(), Tests.assertion_info('no ephemeral volumes', _ephemeral_volumes())

    # ephemeral volumes do not exist yet when sizes are saved. They are logged in the mounts of the containers without size
    containers = DB().fetch_one("SELECT containers FROM runs WHERE id = %s", (runner._run_id,))[0]
    for ctr in containers.values():
        volumes = [mount for mount in ctr['mounts'] if mount['type'] == 'volume']
        assert len(volumes) == 1 and volumes[0]['ephemeral'] is True and volumes[0]['size'] is None, ctr['mounts']
        assert volumes[0]['name'] == EPHEMERAL_VOLUME, ctr['mounts']
        assert ctr['image'] == 'gcb_stress', ctr
        _assert_gcb_stress_image_size(ctr['image_size'])

@pytest.mark.xdist_group(name="volume-loading")
def test_ephemeral_volume_unique_name_and_removed_on_failure():
    assert not _ephemeral_volumes(), 'Lingering ephemeral volumes found on system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral.yml')

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

            volumes = _ephemeral_volumes()
            assert len(volumes) == 1, volumes
            assert volumes[0] != EPHEMERAL_VOLUME, 'Ephemeral volume must not use the raw name from the usage_scenario'
            assert volumes[0].startswith('gmt_'), volumes

            # both containers must mount the very same renamed volume
            assert _mounted_volume_names(container_name('test-container')) == volumes
            assert _mounted_volume_names(container_name('test-container-2')) == volumes

            raise RuntimeError('Simulated failure during run')

    assert str(e.value) == 'Simulated failure during run'
    assert not _ephemeral_volumes(), Tests.assertion_info('no ephemeral volumes', _ephemeral_volumes())

@pytest.mark.xdist_group(name="volume-loading")
def test_ephemeral_volume_removal_failure_finishes_cleanup_and_raises():
    assert not _ephemeral_volumes(), 'Lingering ephemeral volumes found on system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral.yml')
    blocker = container_name('gmt-test-volume-blocker')

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_volumes')

                volumes = _ephemeral_volumes()
                assert len(volumes) == 1, volumes
                # a container not started by GMT holds the volume, so docker cannot remove it. Only created, never started
                subprocess.check_output(['docker', 'create', '--name', blocker, '-v', f"{volumes[0]}:/data", 'alpine'])

        assert str(e.value).startswith(f"Could not remove ephemeral volumes:\n- {volumes[0]}: "), Tests.assertion_info('volume removal error', str(e.value))
        assert 'volume is in use' in str(e.value), Tests.assertion_info('docker error in message', str(e.value))
        # the error is only raised after the remaining cleanup ran
        assert not runner._ScenarioRunner__usage_scenario, 'Cleanup did not finish before raising'
    finally:
        subprocess.run(['docker', 'rm', '-f', blocker], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for volume in _ephemeral_volumes():
            subprocess.run(['docker', 'volume', 'rm', volume], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

@pytest.mark.xdist_group(name="volume-loading")
def test_ephemeral_volume_does_not_touch_existing_volume():
    ps = subprocess.run(['docker', 'volume', 'inspect', EPHEMERAL_VOLUME], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert ps.returncode == 1, f"docker volume {EPHEMERAL_VOLUME} seems to be present on system. Cannot execute test safely"

    subprocess.check_output(['docker', 'volume', 'create', EPHEMERAL_VOLUME])
    try:
        subprocess.check_output(['docker', 'run', '--rm', '-v', f"{EPHEMERAL_VOLUME}:/data", 'alpine', 'touch', '/data/pre-existing'])

        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral.yml')
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            runner.run()

        # volume with the same name is still there, untouched and was not used by the run
        files = subprocess.check_output(['docker', 'run', '--rm', '-v', f"{EPHEMERAL_VOLUME}:/data", 'alpine', 'ls', '/data'], encoding='UTF-8').split()
        assert files == ['pre-existing'], Tests.assertion_info(['pre-existing'], files)
    finally:
        subprocess.check_output(['docker', 'volume', 'rm', EPHEMERAL_VOLUME])

@pytest.mark.xdist_group(name="volume-loading")
def test_external_volume_is_not_created():
    # we do NOT create the volume here beforehand. external volumes must never be created by GMT
    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral_external.yml')

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))

    # not ephemeral and not allow-listed, so it is treated like any other bind mount which must be readonly
    expected_error = "We only allow readonly (ro) as parameter in volume mounts in safe mode. Volume: gmt-test-volume-delete-me:/tmp/test-volume"
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')

    ps = subprocess.run(['docker', 'volume', 'inspect', 'gmt-test-volume-delete-me'], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert ps.returncode == 1, 'External volume was created by GMT'

@pytest.mark.xdist_group(name="volume-loading")
def test_external_allowed_volume_is_not_removed():
    subprocess.check_output(['docker', 'volume', 'create', 'gmt-test-volume-delete-me'])

    try:
        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral_external.yml', allowed_volume_mounts=['gmt-test-volume-delete-me'])

        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
            assert _mounted_volume_names(container_name('test-container')) == ['gmt-test-volume-delete-me']

        # still exists after cleanup
        subprocess.check_output(['docker', 'volume', 'inspect', 'gmt-test-volume-delete-me'])
    finally:
        subprocess.check_output(['docker', 'volume', 'rm', 'gmt-test-volume-delete-me'])

@pytest.mark.parametrize('allow_unsafe', [False, True])
@pytest.mark.parametrize('arg', [
    '-v gmt-test-volume-delete-me:/tmp/test',
    '-vgmt-test-volume-delete-me:/tmp/test',
    '--volume gmt-test-volume-delete-me:/tmp/test',
    '--volume=gmt-test-volume-delete-me:/tmp/test',
    '--mount type=volume,src=gmt-test-volume-delete-me,dst=/tmp/test',
    '--mount=type=volume,src=gmt-test-volume-delete-me,dst=/tmp/test',
])
def test_volume_in_docker_run_args_rejected(arg, allow_unsafe):
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_arg_volume.yml', usage_scenario_variables={'__GMT_VAR_ARG__': arg}, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_save=True, allow_unsafe=allow_unsafe, allowed_run_args=[r'.*'], dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(RuntimeError) as e:
        runner.run()

    expected_error = f"Argument '{arg}' is not allowed in the docker-run-args list. Volume mounts (-v, --volume, --mount) are never allowed here. Please use the 'volumes' key of the service instead."
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))

UNDECLARED_VOLUME = 'gmt-test-undeclared-volume'

@pytest.mark.xdist_group(name="volume-loading")
@pytest.mark.parametrize('mode', ['safe', 'skip_unsafe', 'allow_unsafe'])
@pytest.mark.parametrize('mount_option', ['', ':ro'])
def test_undeclared_named_volume_is_never_created(mode, mount_option):
    ps = subprocess.run(['docker', 'volume', 'inspect', UNDECLARED_VOLUME], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert ps.returncode == 1, f"docker volume {UNDECLARED_VOLUME} seems to be present on system. Cannot execute test safely"
    assert not _ephemeral_volumes(), 'Lingering ephemeral volumes found on system. Cannot execute test safely'

    volume_spec = f"{UNDECLARED_VOLUME}:/tmp/test-volume{mount_option}"
    runner = ScenarioRunner(
        uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/volume_undeclared.yml',
        usage_scenario_variables={'__GMT_VAR_VOLUME__': volume_spec},
        allow_unsafe=(mode == 'allow_unsafe'), skip_unsafe=(mode == 'skip_unsafe'),
        dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_no_save=True,
        dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True,
    )

    # The name is not declared, so it is never treated as a volume but as a relative bind mount path in the repo, which does not exist
    if mode == 'allow_unsafe':
        expected_error = "Service 'test-container' volume path does not exist: "
    elif mount_option == ':ro':
        expected_error = f"The mount path {UNDECLARED_VOLUME} could not be loaded or found at the specified path."
    else:
        expected_error = f"We only allow readonly (ro) as parameter in volume mounts in safe mode. Volume: {volume_spec}"

    try:
        with pytest.raises(RuntimeError) as e:
            with Tests.RunUntilManager(runner) as context:
                context.run_until('setup_services')
    finally:
        container_running = Tests.check_if_container_running(container_name('test-container'))
        ps = subprocess.run(['docker', 'volume', 'inspect', UNDECLARED_VOLUME], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if ps.returncode == 0: # do not leave it behind for other tests
            subprocess.run(['docker', 'volume', 'rm', '-f', UNDECLARED_VOLUME], check=False)

    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))
    assert container_running is False, Tests.assertion_info('test-container stopped', 'test-container was still running!')
    assert ps.returncode == 1, f"docker volume {UNDECLARED_VOLUME} was created although it is not declared in the top-level volumes key"
    assert not _ephemeral_volumes(), Tests.assertion_info('no ephemeral volumes', _ephemeral_volumes())


## Reaping of GMT containers

def _container_exists(name):
    return subprocess.run(['docker', 'container', 'inspect', name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0

@pytest.mark.xdist_group(name="volume-loading")
def test_failed_container_start_is_reaped():
    assert not _ephemeral_volumes(), 'Lingering ephemeral volumes found on system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral_failed_start.yml')

    out = io.StringIO()
    err = io.StringIO()
    # docker creates the container but cannot start it. The error must be the failed docker run
    # and not a failing cleanup because the volume is still held by the not started container
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(subprocess.CalledProcessError) as e:
        runner.run()

    assert e.value.cmd[:2] == ['docker', 'run'], Tests.assertion_info('failed docker run', e.value.cmd)
    assert not _container_exists(container_name('test-container')), 'Container that failed to start was not reaped'
    assert not _ephemeral_volumes(), Tests.assertion_info('no ephemeral volumes', _ephemeral_volumes())

def test_reap_only_gmt_containers():
    from lib import utils # pylint: disable=import-outside-toplevel
    worker_id = utils.get_test_worker_id()

    containers = {
        # name: (labels, expected to be reaped)
        container_name('reap-not-gmt'): ([], False),
        container_name('reap-foreign-marker'): ([f"{utils.GMT_CONTAINER_LABEL}=true", f"{utils.GMT_RUN_MARKER_LABEL}=gmt-test-foreign-marker"], False),
        # without a run marker: reaped in normal mode, but must be left alone by xdist workers
        container_name('reap-no-marker'): ([f"{utils.GMT_CONTAINER_LABEL}=true"], worker_id is None),
    }
    if worker_id:
        containers[container_name('reap-own-marker')] = ([f"{utils.GMT_CONTAINER_LABEL}=true", f"{utils.GMT_RUN_MARKER_LABEL}={worker_id}"], True)

    try:
        for name, (labels, _) in containers.items():
            label_args = [arg for label in labels for arg in ('--label', label)]
            subprocess.check_output(['docker', 'create', '--name', name, *label_args, 'alpine', 'true'])

        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral.yml')
        runner.cleanup()

        for name, (_, reaped) in containers.items():
            assert _container_exists(name) is not reaped, f"Container {name} should {'' if reaped else 'not '}have been reaped"
    finally:
        for name in containers:
            subprocess.run(['docker', 'rm', '-f', name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


## External volumes with --allow-unsafe
# In unsafe mode a named volume declared in the top-level volumes key is mounted as named volume and not as relative path

@pytest.mark.xdist_group(name="volume-loading")
def test_external_volume_missing_allow_unsafe():
    ps = subprocess.run(['docker', 'volume', 'inspect', 'gmt-test-volume-delete-me'], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert ps.returncode == 1, 'docker volume gmt-test-volume-delete-me seems to be present on system. Cannot execute test safely'

    runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral_external.yml', allow_unsafe=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    expected_error = "Could not find volume 'gmt-test-volume-delete-me' locally from service: test-container. The volume must be created manually before it can be loaded."
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))

    # docker -v must not have been called, as it would have created the volume
    ps = subprocess.run(['docker', 'volume', 'inspect', 'gmt-test-volume-delete-me'], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert ps.returncode == 1, 'External volume was created'

@pytest.mark.xdist_group(name="volume-loading")
def test_external_volume_allow_unsafe_works():
    subprocess.check_output(['docker', 'volume', 'create', 'gmt-test-volume-delete-me'])

    try:
        # volume size inspection is not under test here and needs access to the docker root dir
        runner = _volume_dot_path_runner('tests/data/usage_scenarios/volume_ephemeral_external.yml', allow_unsafe=True, skip_mount_inspect=True)

        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
            assert _mounted_volume_names(container_name('test-container')) == ['gmt-test-volume-delete-me']

        # still exists after cleanup
        subprocess.check_output(['docker', 'volume', 'inspect', 'gmt-test-volume-delete-me'])
    finally:
        subprocess.run(['docker', 'volume', 'rm', 'gmt-test-volume-delete-me'], check=False)


## Templates

@pytest.mark.parametrize('template, mount', [
    ('templates/ai/usage_scenario.yml', 'ollama:/root/.ollama'),
    ('templates/ai/usage_scenario_gpu.yml', 'ollama:/root/.ollama:ro'),
])
def test_ai_templates_use_external_ollama_volume(template, mount):
    runner = ScenarioRunner(
        uri=GMT_DIR, uri_type='folder', filename=template,
        usage_scenario_variables={'__GMT_VAR_MODEL__': 'gemma3:1b', '__GMT_VAR_PROMPT__': 'How cool is the GMT?'},
        dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_no_save=True,
        dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True,
    )

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

    service = runner._usage_scenario_original['services']['gcb-ai-model']
    assert list(service['volumes']) == [mount]
    # volumes may never be mounted via docker-run-args anymore
    assert not any(arg.startswith(('-v', '--volume', '--mount')) for arg in service.get('docker-run-args', []))
    # the model cache is persistent and must never be created or removed by GMT
    assert list(runner._usage_scenario_original['volumes']) == ['ollama']
    assert runner._usage_scenario_original['volumes']['ollama']['external'] is True
    assert runner._get_ephemeral_volume_names() == []
