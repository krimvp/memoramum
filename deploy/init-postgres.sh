#!/bin/sh
set -eu

# Compose provisions URL-safe passwords in these URIs; pass them via the
# environment so they never appear in the psql command line or SQL source.
get_password() {
    url=$(cat "/run/secrets/$1")
    userinfo=${url#*://}
    password_and_host=${userinfo#*:}
    printf '%s' "${password_and_host%%@*}"
}
MIGRATE_PASSWORD=$(get_password migration-database-url)
APP_PASSWORD=$(get_password app-database-url)
TEST_PASSWORD=$(get_password test-database-url)
export MIGRATE_PASSWORD APP_PASSWORD TEST_PASSWORD

psql --no-psqlrc --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv migrate_password MIGRATE_PASSWORD
\getenv app_password APP_PASSWORD
\getenv test_password TEST_PASSWORD

CREATE ROLE memoramum_migrate LOGIN PASSWORD :'migrate_password';
CREATE ROLE memoramum_app LOGIN PASSWORD :'app_password';
CREATE ROLE memoramum_test LOGIN PASSWORD :'test_password';
CREATE DATABASE memoramum OWNER memoramum_migrate;
CREATE DATABASE memoramum_test OWNER memoramum_test;
ALTER DATABASE memoramum SET timezone = 'UTC';
ALTER DATABASE memoramum_test SET timezone = 'UTC';
REVOKE ALL ON DATABASE memoramum, memoramum_test FROM PUBLIC;
GRANT CONNECT ON DATABASE memoramum TO memoramum_app;

\connect memoramum
CREATE EXTENSION vector;
CREATE EXTENSION pg_trgm;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO memoramum_app;

\connect memoramum_test
-- Tests install their tables in a private schema. Preinstall privileged
-- extensions in a shared schema so the dedicated test owner can use them.
CREATE SCHEMA extensions;
CREATE EXTENSION vector WITH SCHEMA extensions;
CREATE EXTENSION pg_trgm WITH SCHEMA extensions;
GRANT USAGE ON SCHEMA extensions TO memoramum_test;
ALTER ROLE memoramum_test IN DATABASE memoramum_test SET search_path = public, extensions;
SQL
