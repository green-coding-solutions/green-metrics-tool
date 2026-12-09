UPDATE users
SET capabilities = jsonb_set(
    capabilities,
    '{api,routes}',
    (capabilities->'api'->'routes') || '"/v1/measurements/metrics/{run_id}"'::jsonb
)
WHERE
    capabilities->'api'->'routes' ? '/v1/measurements/single/{run_id}'
    AND NOT (capabilities->'api'->'routes' ? '/v1/measurements/metrics/{run_id}');
