#!/bin/sh
# Restore drill: prove the newest backup can be restored, without touching the live database.
# Runs in the backup container (postgres image, PG* settings point at the live database):
#   docker compose -f compose.prod.yaml --env-file .env.production exec -T backup sh < docker/restore-drill.sh
#   (or with a file: ... exec -T backup sh -s -- /backups/db-20261129T141110Z.dump < docker/restore-drill.sh)
# It restores the dump into a scratch database "restore_drill", compares it with the live one, then drops it.
# The comparison counts only rows created up to the dump's time (tables with a created_at column), so rows
# added since do not count as differences. Exit 0 when the restore is complete, 1 when it is not.
set -eu

dump=${1:-$(ls -t /backups/db-*.dump 2>/dev/null | head -1)}
[ -n "$dump" ] && [ -f "$dump" ] || { echo "no backup file found in /backups" >&2; exit 1; }
live=${PGDATABASE:-commerce}
drill=restore_drill
# db-20261129T141110Z.dump -> 2026-11-29 14:11:10+00
stamp=$(basename "$dump" | sed -E 's/^db-([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z\.dump$/\1-\2-\3 \4:\5:\6+00/')

cleanup() { dropdb --if-exists "$drill" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
createdb "$drill"
echo "restoring $dump ($(du -h "$dump" | cut -f1)) into $drill"
# The rules of row-level security name this role; roles are not part of a dump, so a new server lacks it.
psql -v ON_ERROR_STOP=1 -q -d "$drill" -c "DO \$\$ BEGIN CREATE ROLE patuhdata_tenant NOLOGIN NOSUPERUSER NOBYPASSRLS; EXCEPTION WHEN duplicate_object THEN NULL; END \$\$"
if ! pg_restore --no-owner --exit-on-error --dbname="$drill" "$dump"; then
    echo "FAIL: pg_restore stopped with an error"
    exit 1
fi

tables_sql="select table_name from information_schema.tables where table_schema='public' and table_type='BASE TABLE' order by 1"
live_tables=$(psql -d "$live" -Atc "$tables_sql")
drill_tables=$(psql -d "$drill" -Atc "$tables_sql")
missing=$(printf '%s\n' "$live_tables" | grep -vxF "$drill_tables" || true)
echo "tables: live $(printf '%s\n' "$live_tables" | grep -c .), restored $(printf '%s\n' "$drill_tables" | grep -c .)"

failed=0
if [ -n "$missing" ]; then
    echo "FAIL: tables missing from the restore (a migration after the dump adds these):"
    printf '  %s\n' $missing
    failed=1
fi

# Rows created up to the dump's time must be the same in both. The ledger, stock movements and invoices are
# never deleted, so any difference there fails the drill; elsewhere a row deleted since the dump is reported.
strict="accounting_journalentry accounting_journalline orders_inventorymovement tax_invoice tax_invoiceitem"
compared=0
diffs=0
for table in $(psql -d "$drill" -Atc "select table_name from information_schema.columns where table_schema='public'
        and column_name='created_at' order by 1"); do
    printf '%s\n' "$live_tables" | grep -qxF "$table" || continue
    q="select count(*) from \"$table\" where created_at <= '$stamp'"
    a=$(psql -d "$live" -Atc "$q")
    b=$(psql -d "$drill" -Atc "$q")
    compared=$((compared + 1))
    if [ "$a" != "$b" ]; then
        diffs=$((diffs + 1))
        case " $strict " in
            *" $table "*) echo "FAIL: $table live $a, restored $b"; failed=1 ;;
            *) echo "note: $table live $a, restored $b (rows deleted or edited since the dump)" ;;
        esac
    fi
done
journal=$(psql -d "$drill" -Atc "select count(*) from accounting_journalentry")
invoices=$(psql -d "$drill" -Atc "select count(*) from tax_invoice")
echo "compared $compared tables up to $stamp; $diffs differ; restored copy holds $journal journal entries, $invoices invoices"
if [ "$failed" = 0 ]; then
    echo "OK: the backup restores completely"
else
    echo "FAIL: see above"
fi
exit "$failed"
