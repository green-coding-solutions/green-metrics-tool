import os
import pytest

from lib.global_config import GlobalConfig
from lib.db import DB

from tests import test_functions as Tests
from playwright.sync_api import sync_playwright

page = None
context = None
playwright = None
browser = None

API_URL = GlobalConfig().config['cluster']['api_url'] # will be pre-loaded with test-config.yml due to conftest.py

pytestmark = pytest.mark.xdist_group(name=Tests.GUNICORN_SEQUENTIAL_GROUP)

## Reset DB only once after module
#pylint: disable=unused-argument
@pytest.fixture(autouse=True, scope='module')
def setup_and_cleanup_module():
    # before

    # This file drives the one shared gunicorn container over HTTP, which always reads/writes the
    # unsuffixed 'gmt_test' schema. This fixture defines its own module-scoped
    # setup_and_cleanup_module though, so it must force the schema itself for the whole module's
    # duration rather than relying on tests/conftest.py's setup_and_cleanup_test (which this
    # module's own function-scoped setup_and_cleanup_test below overrides).
    old_worker_id = os.environ.pop('PYTEST_XDIST_WORKER', None)

    # Restoring PYTEST_XDIST_WORKER is wrapped in its own innermost finally: if it's skipped
    # (setup raises before yield, a test in the module fails, or playwright.stop()/reset_db()
    # themselves raise during teardown), every later test in this worker process silently falls
    # back to the shared 'gmt_test' schema instead of its own gmt_test_gw*, and starts colliding
    # with whatever tests/frontend and tests/api are doing there.
    try:
        global playwright #pylint: disable=global-statement
        # start only one browser for whole file
        playwright = sync_playwright().start()

        Tests.import_demo_data()
        yield
    finally:
        try:
            # after
            if playwright is not None:
                playwright.stop()
            Tests.reset_db()
        finally:
            if old_worker_id is not None:
                os.environ['PYTEST_XDIST_WORKER'] = old_worker_id

# will run after every test.
# We must close the browser to clear localStorage
@pytest.fixture(autouse=True)
def setup_and_cleanup_test():
    global page #pylint: disable=global-statement
    global context #pylint: disable=global-statement
    global browser #pylint: disable=global-statement

    browser = playwright.firefox.launch()
    context = browser.new_context(viewport={"width": 1920, "height": 5600})
    page = context.new_page()
    page.set_default_timeout(10_000)
    yield
    page.close()
    context.close()
    browser.close()

def test_carbondb_display():


    page.goto(GlobalConfig().config['cluster']['metrics_url'] + '/index.html')
    page.locator("#menu").get_by_role("link", name="CarbonDB", exact=True).click()

    carbondb_set_date_to_test_data_date(page)

    page.locator('#carbondb-barchart-carbon-chart canvas').wait_for(timeout=3_000) # will wait for

    total_carbon = page.locator('#total-carbon').text_content()
    assert total_carbon.strip() == '1477.00'

def test_carbondb_manual_add():

    try:
        DB().query('''
            INSERT INTO carbondb_data(id, type,project,machine,source,tags,date,energy_kwh_sum,operational_carbon_kg_sum,embodied_carbon_kg_sum,carbon_intensity_g_avg,record_count,user_id)
            VALUES
            (3000, 1,1,1,1,ARRAY[]::int[],E'2024-10-10',1.25e3,200,100,283,7,1);
        ''')


        page.goto(GlobalConfig().config['cluster']['metrics_url'] + '/index.html')
        page.locator("#menu").get_by_role("link", name="CarbonDB", exact=True).click()

#        page.screenshot(path="problem.png")

        carbondb_set_date_to_test_data_date(page)

        page.get_by_role("button", name="Refresh").click()

        page.locator('#carbondb-barchart-carbon-chart canvas').wait_for(timeout=3_000) # will wait for

        total_carbon = page.locator('#total-carbon').text_content()
        assert total_carbon.strip() == '1777.00'

        # demo data has only operational carbon (1477). The manual row adds 200 operational and 100 embodied
        total_operational_carbon = page.locator('#total-operational-carbon').text_content()
        assert total_operational_carbon.strip() == '1677.00'

        total_embodied_carbon = page.locator('#total-embodied-carbon').text_content()
        assert total_embodied_carbon.strip() == '100.00'

    finally:
        DB().query('DELETE FROM carbondb_data WHERE id = 3000;')


def test_carbondb_display_xss_tags():

    try:
        DB().query('''
            INSERT INTO carbondb_tags(id,tag,user_ids)
            VALUES (999,'<script>alert(XSS);</script>','{1}');
            INSERT INTO carbondb_data(id,type,project,machine,source,tags,date,energy_kwh_sum,operational_carbon_kg_sum,embodied_carbon_kg_sum,carbon_intensity_g_avg,record_count,user_id)
            VALUES
            (3000,1,1,1,1,ARRAY[999],E'2024-10-10',1.25e3,200,100,283,7,1);
        ''')


        page.goto(GlobalConfig().config['cluster']['metrics_url'] + '/index.html')
        page.locator("#menu").get_by_role("link", name="CarbonDB", exact=True).click()

        page.locator('#show-filters').click()

        # the filter options are filled asynchronously
        page.locator('#tags-include').locator('option[value="999"]').wait_for(state='attached')

        # new Option() sets the tag as text. So the text is the raw tag and must not be escaped a second time
        all_tags = page.locator('#tags-include').locator("option").evaluate_all("options => options.map(option => option.textContent)")
        assert '<script>alert(XSS);</script>' in all_tags
        assert '&lt;script&gt;alert(XSS);&lt;/script&gt;' not in all_tags

        # the tag must never end up as a script element. Playwright text selectors ignore script content, thus evaluate
        assert page.evaluate("() => [...document.querySelectorAll('script')].some(script => script.textContent.includes('alert(XSS)'))") is False


    finally:
        DB().query('DELETE FROM carbondb_data WHERE id = 3000;')
        DB().query('DELETE FROM carbondb_tags WHERE id = 999;') # otherwise a pytest rerun fails on duplicate key

def test_carbondb_no_display_different_user():
    try:
        Tests.insert_user(234, 'NO-CARBONDB')

        page.goto(GlobalConfig().config['cluster']['metrics_url'] + '/index.html')
        page.locator("#menu").get_by_role("link", name="Authentication", exact=True).click()

        page.locator('#authentication-token').fill('NO-CARBONDB')
        page.locator('#save-authentication-token').click()
        page.locator('#token-details-message').wait_for(state='visible')

        page.locator("#menu").get_by_role("link", name="CarbonDB", exact=True).click()

        carbondb_set_date_to_test_data_date(page)

        page.locator('#total-carbon').wait_for(state='hidden')
        assert page.locator('#total-carbon').text_content().strip() == '--' # nothing to show

        page.locator('#no-data-message').wait_for(state='visible')
    finally:
        DB().query('DELETE FROM users WHERE id = 234') # otherwise a pytest rerun fails on duplicate key


def carbondb_set_date_to_test_data_date(custom_page):
    custom_page.wait_for_load_state("load") # ALL JS should be done
    custom_page.locator("#show-filters").click()
    custom_page.locator("input[name=range_start]").fill('01.01.2024')
    custom_page.locator("input[name=range_end]").fill('2024-10-31')
    custom_page.get_by_role("button", name="Refresh").click()
    custom_page.wait_for_load_state("load") # ALL JS should be done
