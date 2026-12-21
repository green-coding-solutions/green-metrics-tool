from unittest.mock import patch, call

from cron import backfill_geo

def test_ip_of_row_with_own_coordinates_is_looked_up_without_changing_the_row():
    with patch.object(backfill_geo, 'DB') as db_mock, patch.object(backfill_geo, 'get_geo') as get_geo_mock:
        db_mock.return_value.fetch_all.return_value = [('8.8.8.8',), ('1.1.1.1',)]
        backfill_geo.process_missing_country()

    assert get_geo_mock.call_args_list == [call('8.8.8.8'), call('1.1.1.1')]
    db_mock.return_value.query.assert_not_called() # the coordinates of the client must stay

def test_private_ip_is_skipped():
    with patch.object(backfill_geo, 'DB') as db_mock, patch.object(backfill_geo, 'get_geo') as get_geo_mock:
        db_mock.return_value.fetch_all.return_value = [('192.168.0.1',), ('8.8.8.8',)]
        backfill_geo.process_missing_country()

    assert get_geo_mock.call_args_list == [call('8.8.8.8')]

def test_no_rows_do_no_lookup():
    with patch.object(backfill_geo, 'DB') as db_mock, patch.object(backfill_geo, 'get_geo') as get_geo_mock:
        db_mock.return_value.fetch_all.return_value = None
        backfill_geo.process_missing_country()

    get_geo_mock.assert_not_called()

def test_only_rows_with_own_coordinates_and_no_intensity_or_ip_data_are_selected():
    with patch.object(backfill_geo, 'DB') as db_mock:
        db_mock.return_value.fetch_all.return_value = []
        backfill_geo.fetch_ips_missing_country()

    query = db_mock.return_value.fetch_all.call_args.args[0]
    assert 'from_table.latitude IS NOT NULL' in query
    assert 'from_table.longitude IS NOT NULL' in query
    assert 'from_table.carbon_intensity_g IS NULL' in query
    assert 'NOT EXISTS (SELECT 1 FROM ip_data' in query

def test_ip_data_older_than_30_days_counts_as_missing():
    with patch.object(backfill_geo, 'DB') as db_mock:
        db_mock.return_value.fetch_all.return_value = []
        backfill_geo.fetch_ips_missing_country()

    query = db_mock.return_value.fetch_all.call_args.args[0]
    assert "ip_data.ip_address = from_table.ip_address AND ABS(EXTRACT(EPOCH FROM (from_table.created_at - ip_data.created_at))) < EXTRACT(EPOCH FROM INTERVAL '30 DAYS')" in query


def test_get_geo_ip2location_maps_response_and_inserts_ip_data(monkeypatch):
    monkeypatch.delenv('IP2LOCATION_API_KEY', raising=False)
    sample = {
        'ip': '8.8.8.8',
        'country_code': 'US',
        'city_name': 'Mountain View',
        'latitude': 37.38605,
        'longitude': -122.08385,
        'zip_code': '94043',
        'as': 'Google LLC',
    }
    with patch.object(backfill_geo.requests, 'get') as get_mock, patch.object(backfill_geo, 'DB') as db_mock:
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = sample

        lat, lon = backfill_geo.get_geo_ip2location('8.8.8.8')

    assert (lat, lon) == (37.38605, -122.08385)
    get_mock.assert_called_once_with('https://api.ip2location.io/', params={'ip': '8.8.8.8'}, timeout=10)
    db_mock.return_value.query.assert_called_once_with(
        query="INSERT INTO ip_data (ip_address, latitude, longitude, city, zip, org, country_code) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        params=('8.8.8.8', 37.38605, -122.08385, 'Mountain View', '94043', 'Google LLC', 'US'),
    )


def test_get_geo_ip2location_passes_optional_api_key(monkeypatch):
    monkeypatch.setenv('IP2LOCATION_API_KEY', 'test-key-123')
    with patch.object(backfill_geo.requests, 'get') as get_mock, patch.object(backfill_geo, 'DB'):
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {'latitude': 1.0, 'longitude': 2.0}

        lat, lon = backfill_geo.get_geo_ip2location('8.8.8.8')

    assert (lat, lon) == (1.0, 2.0)
    get_mock.assert_called_once_with(
        'https://api.ip2location.io/',
        params={'ip': '8.8.8.8', 'key': 'test-key-123'},
        timeout=10,
    )


def test_get_geo_falls_back_to_ip2location():
    backfill_geo.get_geo.cache.clear()
    with (
        patch.object(backfill_geo, 'get_geo_ip_api_com', return_value=(None, None)),
        patch.object(backfill_geo, 'get_geo_ipapi_co', return_value=(None, None)),
        patch.object(backfill_geo, 'get_geo_ip_ipinfo', return_value=(None, None)),
        patch.object(backfill_geo, 'get_geo_ip2location', return_value=(37.38605, -122.08385)) as ip2l_mock,
    ):
        assert backfill_geo.get_geo('8.8.8.8') == (37.38605, -122.08385)
    ip2l_mock.assert_called_once_with('8.8.8.8')
