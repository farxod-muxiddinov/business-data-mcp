# Business Data MCP Server

**Live demo:** https://farxod-muxiddinov.github.io/business-data-mcp/

An [MCP](https://modelcontextprotocol.io) server that lets Claude (or any MCP client) work with a company's
orders, customers, stock and support tickets **without** handing the model a database password.
Every guardrail sits below the model, in code and in the database engine, not in the prompt.

![Security tests](docs/security.png)

## What an agent can do

| Role | Tools | Can see contact details |
|---|---|---|
| `analyst` | `list_tables`, `run_sql`, `sales_summary`, `low_stock` | no (columns read as NULL) |
| `support` | `list_tables`, `find_customer`, `get_order`, `open_tickets`, `update_ticket`, `request_refund` | masked (`l***@example.com`, `***-***-5919`) |
| `manager` | all of the above + `pending_approvals` | yes |

Plus a `schema://overview` resource and a `weekly_ops_report` prompt template.
A role's missing tools are not listed to the agent at all.

## Guardrails

- **Read-only SQL, enforced by SQLite.** `run_sql` uses a `mode=ro` connection with `PRAGMA query_only` and an
  authorizer callback that approves each operation before it runs. Only reads, `SELECT` and an allow-list
  of functions pass; `DROP`, `UPDATE`, writes hidden in a CTE, `ATTACH`, `PRAGMA`, `load_extension` and the
  internal approval table are refused by the engine.
- **Column-level PII.** For roles without access, `customers.email` and `customers.phone` read as NULL, also
  inside `WHERE`, so they can't be extracted with `LIKE 'a%'` probing.
- **Budgets.** Queries stop after 2 s, results are capped at 200 rows, and each session is rate-limited
  (60 calls/min by default).
- **Money needs a human.** `request_refund` checks order status and the amount left to refund, then only
  queues a request. Approving is a CLI command, not an MCP tool, so no agent can approve its own request.
- **Audit log.** Every call (role, tool, arguments, outcome, duration) goes to `logs/audit.jsonl`, with
  emails and phone numbers redacted.
- **Tool annotations** (`readOnlyHint`, `destructiveHint`, `idempotentHint`) tell clients which calls change data.

## Run it

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"    # bin/pip on macOS/Linux
python -m bizmcp seed                                             # demo database in data/store.db
pytest                                                            # 24 tests

python -m bizmcp serve --role support                             # stdio
python -m bizmcp serve --role analyst --http --port 8848          # streamable HTTP on 127.0.0.1
python -m bizmcp approvals list
python -m bizmcp approvals approve 1 --by "Dana (ops lead)"
```

**Claude Code:** `claude mcp add business-data -- python -m bizmcp serve --role support`

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "business-data": {
      "command": "C:/path/to/business-data-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "bizmcp", "serve", "--role", "support",
               "--db", "C:/path/to/business-data-mcp/data/store.db",
               "--audit", "C:/path/to/business-data-mcp/logs/audit.jsonl"]
    }
  }
}
```

The HTTP transport binds to localhost only; put an authenticating reverse proxy in front before exposing it.

## Layout

```
bizmcp/server.py      tools, roles, rate limit, audit wrapper, approval decision
bizmcp/safety.py      read-only connection, SQLite authorizer, PII columns, time and row budgets
bizmcp/audit.py       JSONL audit log with redaction
bizmcp/db.py          demo store database (fixed seed, fictional data)
tests/                24 tests through the official MCP client (in memory)
demo/record_session.py  starts the server over stdio and records the sessions shown on the demo page
index.html, app.js    the demo page (renders demo/session.json)
```

Using your own data: point `--db` at your SQLite file, list sensitive columns in `PII_COLUMNS`, and adapt the
tools. The same design carries over to Postgres, with a read-only role and row-level security taking the
authorizer's place.

The store, customers and orders in the demo are fictional. Built with the official `mcp` Python SDK 2.x.

---
Built by [Farxod Muxiddinov](https://github.com/farxod-muxiddinov) · AI automation, MCP servers, Telegram bots and web apps.
