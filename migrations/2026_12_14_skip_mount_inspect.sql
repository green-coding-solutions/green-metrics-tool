-- The user setting measurement.skip_volume_inspect was renamed to measurement.skip_mount_inspect,
-- as it now skips the size inspection of all mounts (repository, relations, volumes and bind mounts).
-- The current value of the user is kept. Safe to run twice.

UPDATE users
SET capabilities = jsonb_set(
    capabilities #- '{measurement,skip_volume_inspect}',
    '{measurement,skip_mount_inspect}',
    COALESCE(capabilities->'measurement'->'skip_volume_inspect', capabilities->'measurement'->'skip_mount_inspect', 'false'::jsonb),
    true
);

UPDATE users
SET capabilities = jsonb_set(
    capabilities,
    '{user,updateable_settings}',
    (
        SELECT COALESCE(jsonb_agg(DISTINCT CASE WHEN setting = 'measurement.skip_volume_inspect' THEN 'measurement.skip_mount_inspect' ELSE setting END), '[]'::jsonb)
        FROM jsonb_array_elements_text(capabilities->'user'->'updateable_settings') AS setting
    ),
    true
) WHERE capabilities->'user'->'updateable_settings' ? 'measurement.skip_volume_inspect';
