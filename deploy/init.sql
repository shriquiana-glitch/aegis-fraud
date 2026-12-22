-- Executed once by the PostgreSQL image on an empty data volume.
DO $init$
DECLARE
    credential text := btrim(pg_read_file('/run/secrets/pg_app'), E' \t\r\n');
BEGIN
    IF length(credential) < 32 THEN
        RAISE EXCEPTION 'Use a dedicated database credential of at least 32 characters';
    END IF;
    EXECUTE format('CREATE ROLE aegis_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', credential);
END;
$init$;
REVOKE ALL ON DATABASE aegis FROM PUBLIC;
GRANT CONNECT ON DATABASE aegis TO aegis_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA ledger AUTHORIZATION aegis_app;
ALTER ROLE aegis_app IN DATABASE aegis SET search_path = ledger;
