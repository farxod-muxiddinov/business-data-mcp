"""CLI.

  python -m bizmcp seed [--db data/store.db]
  python -m bizmcp serve --role support [--db data/store.db] [--audit logs/audit.jsonl]
  python -m bizmcp serve --role analyst --http --port 8848        # streamable HTTP on localhost
  python -m bizmcp approvals list
  python -m bizmcp approvals approve 3 --by "Dana (ops lead)"
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from .db import create_demo_db
from .server import ROLE_TOOLS, build_server, decide

DEFAULT_DB = "data/store.db"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bizmcp")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed", help="create the demo database")
    s.add_argument("--db", default=DEFAULT_DB)
    v = sub.add_parser("serve", help="run the MCP server")
    v.add_argument("--role", choices=sorted(ROLE_TOOLS), default="support")
    v.add_argument("--db", default=DEFAULT_DB)
    v.add_argument("--audit", default="logs/audit.jsonl")
    v.add_argument("--http", action="store_true", help="streamable HTTP instead of stdio")
    v.add_argument("--port", type=int, default=8848)
    a = sub.add_parser("approvals", help="human approval queue")
    a.add_argument("action", choices=["list", "approve", "reject"])
    a.add_argument("request_id", type=int, nargs="?")
    a.add_argument("--by", default="manager")
    a.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args(argv)

    if args.cmd == "seed":
        from pathlib import Path
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)
        print(f"created {create_demo_db(args.db)}")
        return 0
    if args.cmd == "serve":
        server, _ = build_server(args.db, args.role, audit_path=args.audit)
        if args.http:
            # Bound to localhost: put an authenticating reverse proxy in front before exposing it.
            server.run(transport="streamable-http", host="127.0.0.1", port=args.port)
        else:
            server.run()  # stdio, for Claude Desktop / Claude Code
        return 0
    if args.action == "list":
        con = sqlite3.connect(args.db)
        for row in con.execute("SELECT id, kind, payload, requested_by, created_at FROM action_requests "
                               "WHERE status = 'pending_approval' ORDER BY id"):
            print(row[0], row[1], row[2], row[3], row[4])
        return 0
    if args.request_id is None:
        ap.error("request_id is required")
    try:
        print(json.dumps(decide(args.db, args.request_id, args.action == "approve", args.by)))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
