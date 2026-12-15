#!/usr/bin/env python3

import json
import time
import sys
import requests


ONLY_VALUES = 0x4000
CGI = {'components': ONLY_VALUES}  # simple-sensors + and only values

def get_power(url):
    data = json.loads(requests.get(url, params=CGI, verify=False, auth=None, timeout=15).text)
    return data['sensor_values'][0]['values'][0][4]['v']

def check_system(url):
    try:
        get_power(url)
    except Exception as exc: # pylint: disable=broad-exception-caught
        print(f"Could not read power from Gude power meter at {url}: {exc}", file=sys.stderr)
        sys.exit(1)

def main(sampling_rate, url):
    sampling_rate = float(sampling_rate)

    target_sleep_time = sampling_rate / 1000.0

    while True:  # loop until CTRL+C
        timestamp_before = time.time_ns()
        time.sleep(target_sleep_time)

        power = get_power(url)

        timestamp_after = time.time_ns()
        effective_sleep_time_ns = timestamp_after - timestamp_before
        # print(effective_sleep_time_ns / 1_000_000_000) # DEBUG
        # we want microjoule. Therefore / 10**6 to get to micro-seconds
        conversion_factor = effective_sleep_time_ns / 1_000
        print(int(timestamp_after / 1_000), int(power * conversion_factor), flush=True)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('-i', type=str, help='Resolution')
    parser.add_argument('-c', action='store_true', help='Check if the power meter is reachable and exit')
    parser.add_argument('--ip', type=str, default='192.168.178.32', help='IP of the Gude power meter')

    args = parser.parse_args()

    status_url = f"http://{args.ip}/status.json"

    if args.c:
        check_system(status_url)
        sys.exit(0)

    if args.i is None:
        parser.print_help()
        print('Please supply -i to set sampling_rate in milliseconds')
        sys.exit(1)

    main(args.i, status_url)
