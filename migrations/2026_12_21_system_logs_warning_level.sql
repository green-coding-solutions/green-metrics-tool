ALTER TABLE system_logs
    ADD CONSTRAINT system_logs_level_check CHECK (level IN ('error', 'warning'));

-- Client-caused API failures (4xx incl. validation errors) are now logged as warnings and expire.
-- Re-classify the ones logged so far so that the existing crawler noise is cleaned up by the new cron job
UPDATE system_logs
SET level = 'warning'
WHERE level = 'error'
    AND (
        message LIKE '%Error in API call - validation_exception_handler%'
        OR (
            message LIKE '%Error in API call - http_exception_handler%'
            AND message ~ 'Exception \(HTTPException\): 4[0-9][0-9]:'
        )
    );

UPDATE users
SET capabilities = jsonb_set(
    capabilities,
    '{api,routes}',
    (capabilities->'api'->'routes') || '"/v1/system-logs/stats"'::jsonb
)
WHERE capabilities->'api'->'routes' ? '/v1/system-logs'
    AND NOT (capabilities->'api'->'routes' ? '/v1/system-logs/stats');
