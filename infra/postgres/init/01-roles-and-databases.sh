#!/bin/bash
# Runs once, when the postgres data volume is empty (official image behaviour).
# Creates the two login roles and the dev + test databases.
#   km_migrator — owns the databases and tables, runs Alembic. Not a superuser.
#   km_app      — used by the API and worker. NOBYPASSRLS, so row-level security always applies.
# Table privileges for km_app are granted per table in migrations (deny by default).
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -v mig_pw="$KM_MIGRATOR_PASSWORD" -v app_pw="$KM_APP_PASSWORD" <<-'EOSQL'
	CREATE ROLE km_migrator LOGIN PASSWORD :'mig_pw'
	    NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
	CREATE ROLE km_app LOGIN PASSWORD :'app_pw'
	    NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;

	CREATE DATABASE krishimitra OWNER km_migrator;
	CREATE DATABASE krishimitra_test OWNER km_migrator;

	-- Only our two roles may connect, and km_app may not create temp tables.
	-- (The owner, km_migrator, keeps all database privileges implicitly.)
	REVOKE CONNECT, TEMPORARY ON DATABASE krishimitra, krishimitra_test FROM PUBLIC;
	GRANT CONNECT ON DATABASE krishimitra, krishimitra_test TO km_app;

	-- Nobody but the superuser may connect to the maintenance database.
	REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
EOSQL
