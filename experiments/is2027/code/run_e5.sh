#!/bin/bash
# E5 on both engines, five seeds each (about 100 minutes on a 4-vCPU machine).
# Needs: DB_DIR with analytics.duckdb (pvldb2027/code/gen_db.py) and PostgreSQL on port 5433 (pg_load.py).
set -e
cd "$(dirname "$0")"
OUT=${OUT:-../results}
for S in 11 12 13 14 15; do
  [ -f $OUT/e5_duck_s$S.json ] || python3 e5_closed_loop.py --engine duckdb --db "$DB_DIR/analytics.duckdb" --threshold 5793600 --seed $S --out $OUT/e5_duck_s$S.json
done
for S in 11 12 13 14 15; do
  [ -f $OUT/e5_pg_s$S.json ] || python3 e5_closed_loop.py --engine postgres --dsn "${PG_DSN:-host=localhost port=5433 user=postgres dbname=qg}" --threshold 2000000 --seed $S --out $OUT/e5_pg_s$S.json
done
