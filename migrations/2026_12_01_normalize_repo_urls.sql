-- Repository URLs are now normalized on submission (lib/utils.py::normalize_repo_url), so that
-- e.g. https://github.com/o/r, https://github.com/o/r/ and https://github.com/o/r.git all end up
-- as the same runs.uri and thus in the same timeline / comparison.
-- This migration brings existing rows into the same form:
--   - trailing slashes are removed from all URLs (http(s)://, ssh://, git:// and git@host:path shorthand)
--   - a trailing .git is removed only for the known forges github.com, gitlab.com, bitbucket.org, codeberg.org
-- Local folder URIs (uri_type 'folder') are left untouched.
-- Host lowercasing and default port removal are only done by the Python code for new submissions.
-- The migration is idempotent and safe to run twice.

CREATE OR REPLACE FUNCTION pg_temp.gmt_normalize_repo_url(url text) RETURNS text AS $$
DECLARE
    normalized text := btrim(url);
BEGIN
    IF normalized !~* '^(https?|ssh|git)://' AND normalized !~ '^[^@/:]+@[^/:]+:' THEN
        RETURN url;
    END IF;

    normalized := regexp_replace(normalized, '/+$', '');

    IF normalized ~* '^((https?|ssh|git)://([^/]*@)?|[^@/:]+@)(www\.)?(github\.com|gitlab\.com|bitbucket\.org|codeberg\.org)[:/]' THEN
        normalized := regexp_replace(regexp_replace(normalized, '\.git$', ''), '/+$', '');
    END IF;

    RETURN normalized;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

UPDATE runs SET uri = pg_temp.gmt_normalize_repo_url(uri)
WHERE uri IS DISTINCT FROM pg_temp.gmt_normalize_repo_url(uri);

UPDATE jobs SET url = pg_temp.gmt_normalize_repo_url(url)
WHERE url IS NOT NULL AND url IS DISTINCT FROM pg_temp.gmt_normalize_repo_url(url);

UPDATE watchlist SET repo_url = pg_temp.gmt_normalize_repo_url(repo_url)
WHERE repo_url IS DISTINCT FROM pg_temp.gmt_normalize_repo_url(repo_url);

-- software_tasks has a unique index on (name, uri, branch, filename, machine_id, phase).
-- Rows whose normalized form would collide with another task are left as they are and must be
-- merged manually, as deleting either one could lose task configuration. Of several
-- not-yet-normalized duplicates only the one with the lowest id is normalized (unless an already
-- normalized row exists).
UPDATE software_tasks AS st SET uri = pg_temp.gmt_normalize_repo_url(st.uri)
WHERE st.uri IS DISTINCT FROM pg_temp.gmt_normalize_repo_url(st.uri)
    AND NOT EXISTS (
        SELECT 1 FROM software_tasks AS other
        WHERE other.id != st.id
            AND (other.uri = pg_temp.gmt_normalize_repo_url(other.uri) OR other.id < st.id)
            AND other.name = st.name
            AND pg_temp.gmt_normalize_repo_url(other.uri) = pg_temp.gmt_normalize_repo_url(st.uri)
            AND other.branch = st.branch
            AND other.filename = st.filename
            AND other.machine_id = st.machine_id
            AND other.phase = st.phase
    );
