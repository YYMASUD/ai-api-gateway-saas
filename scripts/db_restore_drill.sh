#!/usr/bin/env bash
# Quarterly backup/restore drill: proves a dump restores into a scratch
# database and that the restored wallet matches the credit ledger.
#
#   DATABASE_URL=postgresql://gateway@host/gateway \
#     scripts/db_restore_drill.sh [--keep]
#
# Requires pg_dump/pg_restore/psql on PATH. The scratch database is dropped
# unless --keep is passed. Never run against production without a read replica.

set -euo pipefail

SOURCE_URL="${DATABASE_URL:?set DATABASE_URL to the database to back up}"
DRILL_DB="restore_drill_$(date -u +%Y%m%d%H%M%S)"
WORK_DIR="$(mktemp -d)"
KEEP=0
[[ "${1:-}" == "--keep" ]] && KEEP=1

cleanup() {
  if [[ "$KEEP" == "0" ]]; then
    psql "$SOURCE_URL" -v ON_ERROR_STOP=1 -q -c "DROP DATABASE IF EXISTS \"$DRILL_DB\" WITH (FORCE);" || true
  else
    echo "Kept scratch database: $DRILL_DB"
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

echo "==> Dumping source database"
pg_dump --format=custom --no-owner --file="$WORK_DIR/dump.pgdump" "$SOURCE_URL"

echo "==> Creating scratch database $DRILL_DB"
psql "$SOURCE_URL" -v ON_ERROR_STOP=1 -q -c "CREATE DATABASE \"$DRILL_DB\";"
DRILL_URL="$SOURCE_URL"
if [[ "$SOURCE_URL" == *"/"* ]]; then
  DRILL_URL="${SOURCE_URL%/*}/$DRILL_DB"
else
  echo "DATABASE_URL must be a connection URI with a database name" >&2
  exit 1
fi

echo "==> Restoring"
pg_restore --no-owner --no-privileges --dbname="$DRILL_URL" "$WORK_DIR/dump.pgdump"

echo "==> Verifying schema and wallet integrity"
psql "$DRILL_URL" -v ON_ERROR_STOP=1 -At <<'SQL'
WITH mismatches AS (
  SELECT b.user_id
  FROM credit_balances b
  LEFT JOIN (
    SELECT user_id, COALESCE(SUM(amount_microcredits), 0) AS ledger_total
    FROM credit_ledger
    GROUP BY user_id
  ) l ON l.user_id = b.user_id
  WHERE b.balance <> COALESCE(l.ledger_total, 0)
)
SELECT 'wallet_mismatches=' || COUNT(*) FROM mismatches;
SELECT 'users=' || COUNT(*) FROM users;
SELECT 'ledger_rows=' || COUNT(*) FROM credit_ledger;
SELECT 'usage_rows=' || COUNT(*) FROM usage_events;
SELECT 'alembic_head=' || COALESCE((SELECT version_num FROM alembic_version), 'none');
SQL

echo "==> Drill complete: dump restored and ledger reconciliation reported above"
