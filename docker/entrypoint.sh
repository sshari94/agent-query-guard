#!/bin/sh
# Entry point for the agent-query-guard image.
set -e
cmd="${1:-demo}"
[ $# -gt 0 ] && shift
case "$cmd" in
  demo)      exec python /app/examples/supervisor_demo.py "$@" ;;
  quickstart) exec python /app/examples/quickstart.py "$@" ;;
  test)      cd /app && exec python -m pytest -q tests "$@" ;;
  gendb)     exec python /app/experiments/pvldb2027/code/gen_db.py --db /data/analytics.duckdb "$@" ;;
  pgload)    exec python /app/experiments/pvldb2027/code/pg_load.py --src /data/analytics.duckdb --dsn "$PG_DSN" "$@" ;;
  e4)        cd /app/experiments/is2027/code && \
             python e4_supervisor.py --engine duckdb --db /data/analytics.duckdb --threshold 5793600 \
               --labels ../../pvldb2027/results/e1_ground_truth.json.gz --out /data/e4_duck.json && \
             python e4_supervisor.py --engine postgres --dsn "$PG_DSN" --threshold 2000000 \
               --labels ../../pvldb2027/results/e1_pg_ground_truth.json.gz --out /data/e4_pg.json ;;
  e5)        cd /app/experiments/is2027/code && DB_DIR=/data OUT=/data exec bash run_e5.sh "$@" ;;
  analyze)   cd /app/experiments/is2027/code && exec python analyze_is.py "${RES:-../results}" /data "$@" ;;
  mcp)       exec agent-query-guard mcp "$@" ;;
  shell)     exec /bin/sh "$@" ;;
  *)         exec "$cmd" "$@" ;;
esac
