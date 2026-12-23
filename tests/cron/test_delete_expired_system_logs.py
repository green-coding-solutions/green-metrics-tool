from lib.db import DB
from cron.delete_expired_system_logs import delete_expired_system_logs

def _insert_logs():
    DB().query('''
        INSERT INTO system_logs (id, title, message, level, created_at) VALUES
            (1, 'w', 'w', 'warning', current_date + interval '1 hour'),
            (2, 'w', 'w', 'warning', current_date - interval '6 days' + interval '1 hour'),
            (3, 'w', 'w', 'warning', current_date - interval '7 days' + interval '1 hour'),
            (4, 'w', 'w', 'warning', current_date - interval '100 days'),
            (5, 'e', 'e', 'error', current_date - interval '7 days' + interval '1 hour'),
            (6, 'e', 'e', 'error', current_date - interval '100 days')
    ''')

def test_deletes_only_warnings_older_than_retention():
    _insert_logs()

    deleted = delete_expired_system_logs(7)

    assert deleted == 2
    remaining = [row[0] for row in DB().fetch_all('SELECT id FROM system_logs ORDER BY id')]
    assert remaining == [1, 2, 5, 6] # 7 days = today and the 6 days before, as in the /v1/system-logs/stats chart

def test_retention_of_one_day_keeps_only_today():
    _insert_logs()

    delete_expired_system_logs(1)

    remaining = [row[0] for row in DB().fetch_all('SELECT id FROM system_logs ORDER BY id')]
    assert remaining == [1, 5, 6]
