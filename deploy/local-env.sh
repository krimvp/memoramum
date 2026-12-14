#!/bin/sh
set -eu

role=$1
shift
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
secret_dir=$root/.local-secrets
case "$role" in
    migration|app)
        url=${MEMORAMUM_DATABASE_URL:-}
        url_file=${MEMORAMUM_DATABASE_URL_FILE:-}
        ;;
    test)
        url=${MEMORAMUM_TEST_DATABASE_URL:-}
        url_file=
        ;;
    *)
        printf '%s\n' "Unknown local database role: $role" >&2
        exit 2
        ;;
esac
if [ -z "$url" ] && [ -z "$url_file" ]; then
    if [ ! -r "$secret_dir/$role-database-url" ]; then
        printf '%s\n' 'Run make setup and make db, or supply an external database URL.' >&2
        exit 2
    fi
    stored_url=$(cat "$secret_dir/$role-database-url")
    local_url="${stored_url%%@*}@127.0.0.1:${MEMORAMUM_POSTGRES_PORT:-5432}/${stored_url##*/}"
    if [ "$role" = test ]; then
        export MEMORAMUM_TEST_DATABASE_URL="$local_url"
    else
        export MEMORAMUM_DATABASE_URL="$local_url"
        export MEMORAMUM_LOCAL_DATABASE=1
        if [ -z "${MEMORAMUM_ATTESTATION_KEY:-}${MEMORAMUM_ATTESTATION_KEY_FILE:-}" ]; then
            export MEMORAMUM_ATTESTATION_KEY_FILE="$secret_dir/attestation-key"
        fi
    fi
fi
exec "$@"
