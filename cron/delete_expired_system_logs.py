#!/usr/bin/env python3

import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

import os

from lib.global_config import GlobalConfig
from lib.db import DB
from lib import error_helpers

# Deletes system_logs with level 'warning' that are older than admin.system_logs_warning_retention_days.
# Warnings are expected, client-caused failures (e.g. 4xx API requests from crawlers) that are only relevant as a
# recent trend. Errors are never deleted here; they must be removed manually through the cluster status page.

def delete_expired_system_logs(retention_days):
    # Day granularity, aligned with the per-day chart on the cluster status page (/v1/system-logs/stats)
    deleted = DB().fetch_all('''
        DELETE FROM system_logs
        WHERE level = 'warning'
            AND created_at < current_date - (%s::int - 1)
        RETURNING id
    ''', params=(retention_days, ))
    return len(deleted or [])


if __name__ == '__main__':
    try:
        GlobalConfig().override_config(config_location=f"{os.path.dirname(os.path.realpath(__file__))}/../manager-config.yml")

        deleted_rows = delete_expired_system_logs(error_helpers.get_system_logs_warning_retention_days())
        print('Deleted expired system log warnings:', deleted_rows)
    except Exception as exc: # pylint: disable=broad-except
        error_helpers.log_error(f'Processing in {__file__} failed.', exception=exc, machine=GlobalConfig().config['machine']['description'])
    finally:
        DB.shutdown_if_initialized()
