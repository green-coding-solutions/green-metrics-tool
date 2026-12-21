#!/usr/bin/env python3

# pylint: disable=cyclic-import
import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

import os
import fcntl

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

import ipaddress
import requests
from cachetools import cached

from lib.db import DB
from lib.global_config import GlobalConfig
from lib import error_helpers
from lib.utils import runtime_dir
from lib.cache_definitions import NoNoneOrNegativeValuesCache

################################################
################# ECO CI #######################
################################################

# The 30 days in this file are how long we assume an IP to keep its owner and thereby its location. IPs change owners
# regularly, so a lookup for a measurement older than that may no longer return where the measurement took place.
# This is on purpose independent of carbondb_merge_window_days. Do NOT couple them: A longer merge window does not make
# an IP lookup more reliable, and rows that are out of these 30 days are not missed but shall not be looked up anymore.

def process(table):

    data = fetch_geo_missing(table)
    print(f"Rows in DB where {table}.lat/lon is missing in last 30 days:", len(data))

    if not data:
        return

    ids = [row[0] for row in data]

    updated_rows = update_geo_from_db_cache(table, ids)
    print('Updated rows', updated_rows)

    updated_ids = {row[0] for row in updated_rows}
    remaining_data = [row for row in data if row[0] not in updated_ids]

    print(f"Rows left after db cached update where {table}.lat/lon is missing in last 30 days:", len(remaining_data))

    backfilled_ids = backfill_geo_missing(table, remaining_data)

    print(f"Rows manually backfilled where {table}.lat/lon was missing in last 30 days:", len(backfilled_ids))

    # Do not go back to the DB to re-check. We already know from the manual backfill above exactly
    # which of the initially-missing ids got updated. Anything else is a leftover - this should never happen.
    remaining_ids = [row[0] for row in remaining_data]
    leftover_ids = [row_id for row_id in remaining_ids if row_id not in backfilled_ids]
    if leftover_ids:
        raise RuntimeError(f"Rows in {table} still have missing lat/lon after backfilling. This should never happen. IDs: {leftover_ids}")

# Eco CI clients can send their own coordinates, so these rows are never looked up by process() and their IP may have no
# entry in ip_data from within 30 days of the row. If the client also had no carbon intensity, backfill_carbon_intensity.py however needs the country from
# there. This only creates the ip_data entry and keeps the coordinates of the client on the row.
def process_missing_country():
    data = fetch_ips_missing_country()
    print("IPs in ci_measurements with own lat/lon and no carbon intensity that are missing in ip_data in last 30 days:", len(data))

    for row in data:
        row_ip = row[0]
        # Private IPs never get an ip_data entry. They would be selected and reported as error by get_geo in every run
        if ipaddress.ip_address(row_ip).is_private:
            continue
        get_geo(row_ip) # stores the result in ip_data

def fetch_ips_missing_country():
    # 30 days is the assumed IP ownership time from the top of this file, not the merge window of backfill_carbon_intensity.py
    query = """
        SELECT DISTINCT from_table.ip_address
        FROM ci_measurements as from_table
        WHERE
            from_table.latitude IS NOT NULL
            AND from_table.longitude IS NOT NULL
            AND from_table.carbon_intensity_g IS NULL
            AND from_table.ip_address IS NOT NULL
            AND from_table.created_at > NOW() - INTERVAL '30 DAYS'
            AND NOT EXISTS (SELECT 1 FROM ip_data WHERE ip_data.ip_address = from_table.ip_address AND ABS(EXTRACT(EPOCH FROM (from_table.created_at - ip_data.created_at))) < EXTRACT(EPOCH FROM INTERVAL '30 DAYS')) -- an older entry may be from a previous owner of the IP
    """
    data = DB().fetch_all(query)

    return data if data else []

def update_geo_from_db_cache(table, ids):
    # Only looking back 30 days max, as we believe IP data will typically be stable in that interval
    # but might change for longer timeframes
    query = f"""
        WITH geo_missing AS (
            SELECT DISTINCT ON (from_table.id)
                from_table.id,
                ip.latitude,
                ip.longitude
            FROM {table} from_table
            JOIN ip_data ip
              ON
                  ip.ip_address = from_table.ip_address
                  AND ABS(EXTRACT(EPOCH FROM (from_table.created_at - ip.created_at::timestamp))) < EXTRACT(EPOCH FROM INTERVAL '30 DAYS')
            WHERE
                from_table.id = ANY(%s)
            ORDER BY
                from_table.id,
                ABS(EXTRACT(EPOCH FROM (from_table.created_at - ip.created_at::timestamp))) ASC
        )
        UPDATE {table} from_table
        SET
            latitude = gm.latitude,
            longitude = gm.longitude
        FROM geo_missing gm
        WHERE from_table.id = gm.id
          AND gm.latitude IS NOT NULL
          AND gm.longitude IS NOT NULL
        RETURNING from_table.id;
    """

    return DB().fetch_all(query, params=(ids,))

def fetch_geo_missing(table):
    # 30 days is the assumed IP ownership time from the top of this file, not the merge window of backfill_carbon_intensity.py
    query = f"""
        SELECT id, ip_address
        FROM {table} as from_table
        WHERE
            (from_table.longitude is NULL OR from_table.latitude IS NULL)
            AND from_table.carbon_intensity_g IS NULL -- indicates it is not user set
            AND from_table.ip_address IS NOT NULL -- needed to ignore carbondb data rows copied from scenario runner which never have an ip address
            AND created_at > NOW() - INTERVAL '30 DAYS'
    """
    data = DB().fetch_all(query)

    return data if data else []

def backfill_geo_missing(table, data):
    query = f"UPDATE {table} SET latitude = %s, longitude = %s WHERE id = %s"

    updated_ids = []
    for row in data:
        row_id = row[0]
        row_ip = row[1]
        (latitude, longitude) = get_geo(row_ip) # since this function is cached we will not over-query API
        print('Filling', latitude, longitude, 'for id', row_id)
        DB().query(query, params=(latitude, longitude, row_id))
        updated_ids.append(row_id)

    return updated_ids


# The decorator will not work between workers, but since uvicorn_worker.UvicornWorker is using asyncIO it has some functionality between requests
@cached(cache=NoNoneOrNegativeValuesCache(maxsize=1024, ttl=86400)) # 24 hours
def get_geo(ip):
    ip_obj = ipaddress.ip_address(ip) # may raise a ValueError
    if ip_obj.is_private:
        error_helpers.log_error(f"Private IP was submitted to get_geo {ip}. This is normal in development, but should not happen in production.")
        return('52.53721666833642', '13.424863870661927')

    latitude, longitude = get_geo_ip_api_com(ip)

    if not latitude:
        latitude, longitude = get_geo_ipapi_co(ip)
    if not latitude:
        latitude, longitude = get_geo_ip_ipinfo(ip)
    if not latitude:
        latitude, longitude = get_geo_ip2location(ip)
    if not latitude:
        raise RuntimeError(f"Could not get Geo-IP for {ip} after 4 tries")

    return (latitude, longitude)


def get_geo_ipapi_co(ip):

    print(f"Accessing https://ipapi.co/{ip}/json/")
    try:
        response = requests.get(f"https://ipapi.co/{ip}/json/", timeout=10)
    except Exception as exc: #pylint: disable=broad-exception-caught
        error_helpers.log_error('API request to ipapi.co failed ...', exception=exc)
        return (None, None)

    if response.status_code == 200:
        resp_data = response.json()

        if 'error' in resp_data or 'latitude' not in resp_data or 'longitude' not in resp_data:
            return (None, None)

        query = "INSERT INTO ip_data (ip_address, latitude, longitude, city, zip, org, country_code) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        DB().query(
            query=query,
            params=(ip, resp_data['latitude'], resp_data['longitude'], resp_data['city'], resp_data['postal'], resp_data['org'], resp_data['country_code'])
        )

        return (resp_data['latitude'], resp_data['longitude'])

    error_helpers.log_error(f"Could not get Geo-IP from ipapi.co for {ip}. Trying next ...", response=response)

    return (None, None)

def get_geo_ip_api_com(ip):

    print(f"Accessing http://ip-api.com/json/{ip}")
    try:
        response = requests.get(f"http://ip-api.com/json/{ip}", timeout=10)
    except Exception as exc: #pylint: disable=broad-exception-caught
        error_helpers.log_error('API request to ip-api.com failed ...', exception=exc)
        return (None, None)

    if response.status_code == 200:
        resp_data = response.json()

        if ('status' in resp_data and resp_data.get('status') == 'fail') or 'lat' not in resp_data or 'lon' not in resp_data:
            return (None, None)

        query = "INSERT INTO ip_data (ip_address, latitude, longitude, city, zip, org, country_code) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        DB().query(
            query=query,
            params=(ip, resp_data['lat'], resp_data['lon'], resp_data['city'], resp_data['zip'], resp_data['org'], resp_data['countryCode'])
        )
        return (resp_data['lat'], resp_data['lon'])

    error_helpers.log_error(f"Could not get Geo-IP from ip-api.com for {ip}. Trying next ...", response=response)

    return (None, None)

def get_geo_ip_ipinfo(ip):

    print(f"Accessing https://ipinfo.io/{ip}/json")
    try:
        response = requests.get(f"https://ipinfo.io/{ip}/json", timeout=10)
    except Exception as exc: #pylint: disable=broad-exception-caught
        error_helpers.log_error('API request to ipinfo.io failed ...', exception=exc)
        return (None, None)

    if response.status_code == 200:
        resp_data = response.json()

        if 'bogon' in resp_data or 'loc' not in resp_data:
            return (None, None)

        latitude, longitude = resp_data['loc'].split(',')

        query = "INSERT INTO ip_data (ip_address, latitude, longitude, city, zip, org, country_code) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        DB().query(
            query=query,
            params=(ip, latitude, longitude, resp_data['city'], resp_data['postal'], resp_data['org'], resp_data['country'])
        )

        return (latitude, longitude)

    error_helpers.log_error(f"Could not get Geo-IP from ipinfo.io for {ip}. Trying next ...", response=response)

    return (None, None)

def get_geo_ip2location(ip):

    print(f"Accessing https://api.ip2location.io/?ip={ip}")
    params = {'ip': ip}
    api_key = os.getenv('IP2LOCATION_API_KEY')
    if api_key:
        params['key'] = api_key

    try:
        response = requests.get('https://api.ip2location.io/', params=params, timeout=10)
    except Exception as exc: #pylint: disable=broad-exception-caught
        error_helpers.log_error('API request to ip2location.io failed ...', exception=exc)
        return (None, None)

    if response.status_code == 200:
        resp_data = response.json()

        if 'error' in resp_data or 'latitude' not in resp_data or 'longitude' not in resp_data:
            return (None, None)

        query = "INSERT INTO ip_data (ip_address, latitude, longitude, city, zip, org, country_code) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        DB().query(
            query=query,
            params=(
                ip,
                resp_data['latitude'],
                resp_data['longitude'],
                resp_data.get('city_name', ''),
                resp_data.get('zip_code', ''),
                resp_data.get('as', ''),
                resp_data.get('country_code', ''),
            )
        )

        return (resp_data['latitude'], resp_data['longitude'])

    error_helpers.log_error(f"Could not get Geo-IP from ip2location.io for {ip}. Trying next ...", response=response)

    return (None, None)

if __name__ == '__main__':
    try:
        GlobalConfig().override_config(config_location=f"{os.path.dirname(os.path.realpath(__file__))}/../manager-config.yml")

        lock_path = os.path.join(runtime_dir(), "gmt_backfill_geo.lock")
        with open(lock_path, "w", encoding='UTF-8') as lock_file:

            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB) # can raise BlockingIOError

            process('ci_measurements')
            process('hog_simplified_measurements')
            process('carbondb_data_raw')
            process_missing_country()

            fcntl.flock(lock_file, fcntl.LOCK_UN) # release lock here only after successful processing. not in finally

    except Exception as exc: # pylint: disable=broad-except
        error_helpers.log_error(f'Processing in {__file__} failed.', exception=exc, machine=GlobalConfig().config['machine']['description'])
    finally:
        DB.shutdown_if_initialized()
