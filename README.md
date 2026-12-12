# agent-query-guard

**Admission control for SQL written by AI agents.** It sits between an LLM agent and your database and refuses queries that are unsafe, too expensive, or part of a runaway chain, before they slow down everyone else on a shared database.

Text-to-SQL agents are now common on warehouses and analytics databases that also serve dashboards and people. Research on data agents (for example *Data Agents Under Attack*, 2026) found uncontrolled query cost to be one of their main failure modes: one bad join or a loop of retries can turn a two-second question into minutes of full-table scans. Read-only database users stop writes, but they do not stop that. This library adds the missing layer.

## See it work

```text
$ python examples/quickstart.py
good aggregate               ok       5 rows, truncated=True
forgot the join condition    blocked  cartesian_join: customers
self-join blow-up            blocked  plan estimates 800,640,512 rows, limit 10,000,000
tries to write               blocked  not_read_only: delete
reads a file                 blocked  denied_function: read_csv
```

## What it checks

| Layer | When | What it stops |
|---|---|---|
| Static rules | Before the database is touched | Writes and DDL, multiple statements, file and network functions (`read_csv`, `pg_read_file`, `dblink`…), tables outside an allow list, accidental cartesian joins, `SELECT *` on large tables with no filter |
| Cost estimate | `EXPLAIN` only, nothing runs | Plans whose estimated row count or cost is above your limit |
| Runtime limits | While running | Queries that exceed a time budget (interrupted), results larger than a row cap (`LIMIT` is pushed into the query) |
| Session budget | Across queries | Agents that keep firing queries: a rolling budget of execution seconds and query count per session |

Every refusal comes back with a machine-readable reason and a human-readable detail, so the agent can rewrite the query instead of failing. An optional JSONL audit log records every decision.

Supported today: **DuckDB**, **PostgreSQL** (any DB-API connection: psycopg 3 or psycopg2) and **ClickHouse** (clickhouse-connect). The guard is not the only line of defence: on Postgres each query runs in a `READ ONLY` transaction with `statement_timeout`, and on ClickHouse the server itself enforces `readonly`, `max_execution_time` and `max_result_rows` on every query.

## Install

```bash
pip install "agent-query-guard[duckdb]"      # DuckDB
pip install "agent-query-guard[postgres]"    # Postgres
pip install "agent-query-guard[clickhouse]"  # ClickHouse
pip install "agent-query-guard[mcp]"         # MCP server for Claude Desktop, Cursor and other MCP clients
```

## Use it in Python

```python
import duckdb
from query_guard import Policy, QueryGuard

con = duckdb.connect("factory.duckdb", read_only=True)
guard = QueryGuard.for_duckdb(
    con,
    Policy(
        max_estimated_rows=20_000_000,   # refuse plans bigger than this
        timeout_s=5,                     # interrupt anything slower
        max_result_rows=1_000,           # cap what goes back to the LLM
        session_budget_s=30,             # execution seconds per session per 5 minutes
        large_tables=frozenset({"events"}),
    ),
    audit="audit.jsonl",
)

result = guard.run(agent_sql, session=conversation_id)
if result.status == "blocked":
    # e.g. "estimated_rows: plan estimates 8,000,000,000 rows, limit 20,000,000"
    feedback_to_agent = f"Query refused ({result.decision.detail}). Filter or aggregate and try again."
else:
    rows = result.rows
```

Use `guard.check(sql)` to get the decision without running anything.

## Close the loop: diagnose, propose, approve, act

A refusal protects the database but leaves the question unanswered. The supervisor turns a
stopped query into a decision:

1. **Diagnose**: runaway or good, and which fault: missing or wrong join key, self-join,
   missing time filter, unbounded result, full sort, overrun, repair loop, policy violation.
2. **Propose**: ranked counter-actions, each re-checked by the guard before it is offered:
   repair the join key, narrow to the latest days or the first rows, throttle the session,
   defer the query, or hand the reason back to the agent.
3. **Approve**: a policy, a person (any callback: console, chat, ticket) or a supervisor agent
   (any LLM) picks one option or refuses all.
4. **Act**: run the rewrite under the same limits, throttle, defer, or refuse with a reason.

```python
from query_guard.supervisor import JoinGraph, PolicyApprover, Supervisor, console_approver

graph = JoinGraph.from_pairs(["units.lot_id = lots.lot_id", "tests.unit_id = units.unit_id"],
                             time_columns={"units": "created_ts", "tests": "ts"})
sup = Supervisor(guard, graph, PolicyApprover())       # repairs and holds automatically
# sup = Supervisor(guard, graph, console_approver())   # a person approves each proposal
outcome = sup.handle(agent_sql, session=conversation_id)
outcome.status       # ok | repaired | narrowed | throttled | deferred | refused
outcome.final_sql    # what actually ran
outcome.message()    # what to tell the agent
```

`JoinGraph.infer(columns, row_counts)` builds the graph from column names (`units.lot_id`
refers to `lots`). `AgentApprover(complete)` lets a language model act as the supervisor:
pass any function that sends a prompt and returns the reply. Try it:

```text
$ python examples/supervisor_demo.py
good question               ok                                 rows=3
forgot the join condition   repaired  missing_join_predicate   rows=400
                            ran: SELECT u.unit_id, t.measure FROM units AS u JOIN tests AS t ON u.unit_id = t.unit_id WHERE u.lot_id = 42
joined on the wrong key     repaired  wrong_join_key           rows=1000
                            ran: SELECT u.unit_id, l.supplier_id FROM units AS u JOIN lots AS l ON u.lot_id = l.lot_id
every row                   narrowed  unbounded_result         rows=20
                            ran: SELECT * FROM tests LIMIT 20
```

Add `--ask` to approve each proposal yourself.

## Run it with Docker

```bash
docker run --rm ghcr.io/sshari94/agent-query-guard              # the closed-loop demo
docker run --rm -it ghcr.io/sshari94/agent-query-guard demo --ask
docker build -t agent-query-guard .                              # or build it yourself
```

`docker-compose.yml` adds PostgreSQL 16 configured as in the paper and reproduces the
experiments in `experiments/` (`gendb`, `pgload`, `e4`, `e5`, `analyze`).

## Use it as an MCP server

Give any MCP-capable agent a guarded database instead of a raw connection:

```bash
agent-query-guard mcp --duckdb factory.duckdb --timeout 5 --max-rows 1000 --audit audit.jsonl
```

Claude Desktop config (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "factory-db": {
      "command": "agent-query-guard",
      "args": ["mcp", "--duckdb", "/path/to/factory.duckdb", "--max-rows", "1000"]
    }
  }
}
```

The server exposes `run_query`, `check_query` and `list_tables`.

## Use it from the command line

```bash
agent-query-guard check "SELECT * FROM a, b"                    # static rules only, no database
agent-query-guard check --duckdb db.duckdb "SELECT ..."         # adds the cost estimate
agent-query-guard run   --postgres "postgresql://..." "SELECT ..."
agent-query-guard mcp   --clickhouse "clickhouse://user:pass@host:8123/analytics"
```

Exit code is 0 when the query is allowed (or ran successfully) and 1 otherwise, so it also works in CI to lint SQL that agents or people generate.

## Tuning

Start with the audit log in place and generous limits, look at what your agents actually send, then tighten `max_estimated_rows` to just above your largest legitimate query. Optimizer estimates are approximate: they are good at catching queries that are orders of magnitude too big, which is the case that hurts.

## ClickHouse notes

```python
import clickhouse_connect
from query_guard import Policy, QueryGuard

client = clickhouse_connect.get_client(host="localhost", username="agent", password="...")
guard = QueryGuard.for_clickhouse(client, Policy(max_estimated_rows=500_000_000, timeout_s=10))
```

- The cost estimate is the number of rows ClickHouse expects to **read** (`EXPLAIN ESTIMATE`),
  after primary-key and partition pruning. Queries that filter on the sorting key pass; full
  scans of large tables are refused.
- `EXPLAIN ESTIMATE` does not model join output size, so a join blow-up is stopped by the
  server-side `max_execution_time` and `max_result_rows` rather than up front.
- Table functions that reach outside the database (`url`, `s3`, `file`, `remote`, `mysql`,
  `executable`, ...) are refused, and so are `SETTINGS` clauses, which could otherwise lift the
  limits the guard sets on each query.

## Configuration used in the evaluation

The guard's evaluation (a 222-query agent corpus plus dashboard traffic on a synthetic
manufacturing database) used four layers. This is the equivalent `Policy`:

```python
Policy(
    large_tables=frozenset({"unit_events", "test_results", "units"}),  # static rules
    max_estimated_rows=5_793_600,                                      # cost estimate
    timeout_s=5.0, max_result_rows=100_000,                            # runtime limits
    session_budget_s=15.0, session_window_s=60.0,                      # session budget
)
```

The library's extra static rules (denied functions, writes hidden in CTEs, multiple
statements) changed no admission decision on that corpus.

## Roadmap

- Snowflake and BigQuery backends (BigQuery dry-run bytes, Snowflake `EXPLAIN`)
- Per-user and per-team budgets shared across processes (Redis)
- A public benchmark of agent-generated queries labelled harmful or harmless

Contributions are welcome. Please open an issue first for anything large.

## License

Apache-2.0
