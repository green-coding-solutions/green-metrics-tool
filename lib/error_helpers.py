import sys
import traceback

from lib.terminal_colors import TerminalColors
from lib.global_config import GlobalConfig
from lib.db import DB
from lib.utils import filter_sensitive_data


def end_error(*messages, **kwargs):
    log_error(*messages, **kwargs)
    sys.exit(1)


def format_error(*messages, **kwargs):
    err = '\n'.join(messages)
    err += '\n\n'
    err += '\n'.join([f"{key.capitalize()} ({value.__class__.__name__}): {value}" for key, value in kwargs.items()])
    if 'run_id' in kwargs and kwargs['run_id']:
        err += f"\nRun-ID Link: {GlobalConfig().config['cluster']['metrics_url']}/stats.html?id={kwargs['run_id']}"

    if kwargs.get('traceback_first', True):
        error_string = f"""
\n<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<< 0_o >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>\n
{traceback.format_exc()}
\n<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<< 0_o >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>\n
Error: {err}
\n<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<< 0_o >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>\n
    """
    else:
        error_string = f"""
\n<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<< 0_o >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>\n
Error: {err}
\n<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<< 0_o >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>\n
{traceback.format_exc()}
\n<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<< 0_o >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>\n
    """

    error_string = error_string.replace('\x00', '0x00') # If we store to DB: Postgres cannot handle null bytes (\x00) in text fields or \u0000 in JSONB columns
    error_string = filter_sensitive_data(error_string)
    return error_string


# log_label: HTTP status code for API failures (e.g. '404'), otherwise 'other'. Keyword-only so it is not part of the message
def log_error(*messages, log_label='other', **kwargs):
    err = format_error(*messages, **kwargs, traceback_first=True)

    if error_file := GlobalConfig().config['admin']['error_file']:
        try:
            with open(error_file, 'a', encoding='utf-8') as file:
                print(err, file=file)
        except (IOError ,FileNotFoundError, PermissionError):
            print(TerminalColors.FAIL, "\nError: Cannot create file in the specified location because file is not found or not writable", TerminalColors.ENDC, file=sys.stderr)

    print(TerminalColors.FAIL, err, TerminalColors.ENDC, file=sys.stderr)

    err_traceback_last = format_error(*messages, **kwargs, traceback_first=False)

    # No need to catch exception here as the original exception was written to stderr in line 53
    # and if DB insert fails it will also be logged to stderr
    DB().query(
        "INSERT INTO system_logs (title, message, level, label) VALUES (%s, %s, 'error', %s)",
        params=('Green Metrics Tool Error', err_traceback_last, str(log_label))
    )

def get_system_logs_warning_retention_days():
    days = GlobalConfig().config['admin'].get('system_logs_warning_retention_days', 7) # optional key for older installs
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        raise ValueError(f"admin.system_logs_warning_retention_days must be an integer >= 1, but is: {days}")
    return days

# Warnings are for expected, client-caused failures (e.g. 4xx API requests from crawlers) that are only interesting
# as a trend. They are not written to the error_file and are deleted from system_logs after
# admin.system_logs_warning_retention_days by cron/delete_expired_system_logs.py. Errors are kept indefinitely
def log_warning(*messages, log_label='other', **kwargs):
    warning = format_error(*messages, **kwargs, traceback_first=False)

    print(TerminalColors.WARNING, warning, TerminalColors.ENDC, file=sys.stderr)

    DB().query(
        "INSERT INTO system_logs (title, message, level, label) VALUES (%s, %s, 'warning', %s)",
        params=('Green Metrics Tool Warning', warning, str(log_label))
    )
