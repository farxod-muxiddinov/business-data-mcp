"""Record the demo: start the real server over stdio (as Claude Desktop would), run scripted
agent sessions against it, and save every request and real response to demo/session.json.

    python demo/record_session.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import anyio
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bizmcp.db import create_demo_db  # noqa: E402
from bizmcp.server import decide  # noqa: E402

WORK = ROOT / "demo" / "work"
DB, AUDIT = WORK / "store.db", WORK / "audit.jsonl"


def params(role: str) -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable,
                                 args=["-m", "bizmcp", "serve", "--role", role, "--db", str(DB), "--audit", str(AUDIT)],
                                 cwd=str(ROOT))


def result_json(r) -> dict:
    if r.is_error:
        return {"is_error": True, "text": r.content[0].text}
    return {"is_error": False, "data": r.structured_content}


async def tools_for(role: str) -> list[dict]:
    async with Client(params(role)) as c:
        out = []
        for t in (await c.list_tools()).tools:
            a = t.annotations
            out.append({"name": t.name, "title": t.title, "description": (t.description or "").strip(),
                        "input_schema": t.input_schema,
                        "read_only": a.read_only_hint if a else None, "destructive": a.destructive_hint if a else None})
        return out


async def run(role: str, steps: list[tuple[str, str, dict]]) -> list[dict]:
    """steps: (what the agent is thinking, tool, arguments)."""
    out = []
    async with Client(params(role)) as c:
        for say, tool, args in steps:
            out.append({"say": say, "tool": tool, "args": args, "result": result_json(await c.call_tool(tool, args))})
    return out


async def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    AUDIT.unlink(missing_ok=True)
    create_demo_db(DB)
    con = sqlite3.connect(DB)
    ticket, order = con.execute(
        """SELECT t.id, t.order_id FROM tickets t JOIN orders o ON o.id = t.order_id
           WHERE t.status = 'open' AND t.subject = 'Item arrived damaged' AND o.status = 'delivered' ORDER BY t.id LIMIT 1""").fetchone()
    first_name = con.execute("SELECT c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = ?",
                             (order,)).fetchone()[0]
    total = con.execute("SELECT total FROM orders WHERE id = ?", (order,)).fetchone()[0]
    item = con.execute("""SELECT p.name, i.unit_price FROM order_items i JOIN products p ON p.id = i.product_id
                          WHERE i.order_id = ? ORDER BY i.unit_price DESC LIMIT 1""", (order,)).fetchone()
    con.close()

    data: dict[str, Any] = {"roles": {r: await tools_for(r) for r in ("analyst", "support", "manager")}}

    data["support"] = await run("support", [
        ("Checking the open support queue.", "open_tickets", {}),
        (f"Ticket #{ticket} says an item arrived damaged (order {order}). Pulling the order.", "get_order", {"order_id": order}),
        (f"Verifying the customer. Contact details come back masked for my role.", "find_customer",
         {"query": first_name}),
        (f"The {item[0]} arrived damaged. Requesting a refund for that item only.", "request_refund",
         {"order_id": order, "amount": item[1],
          "reason": f"{item[0]} arrived damaged; customer sent photos on ticket #{ticket}"}),
        ("Trying to refund the full order on top of that. The server should stop me.", "request_refund",
         {"order_id": order, "amount": total, "reason": "Refund everything to be safe"}),
        ("Updating the ticket so the team knows what happened.", "update_ticket",
         {"ticket_id": ticket, "status": "waiting_on_customer",
          "note": f"Refund for damaged {item[0]} requested, waiting for approval and customer confirmation"}),
    ])
    data["analyst"] = await run("analyst", [
        ("Looking at what data exists before writing any SQL.", "list_tables", {}),
        ("Revenue by month for the quarter.", "sales_summary",
         {"start": "2026-09-01", "end": "2026-11-30", "group_by": "month"}),
        ("Which categories drove November?", "sales_summary",
         {"start": "2026-11-01", "end": "2026-11-30", "group_by": "category"}),
        ("What needs reordering?", "low_stock", {}),
        ("Top customers by spend. I asked for email too, but my role can't see it.", "run_sql",
         {"sql": "SELECT c.name, c.email AS email, c.city, count(*) AS orders, round(sum(o.total), 2) AS spend "
                 "FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.status != 'cancelled' "
                 "GROUP BY c.id ORDER BY spend DESC LIMIT 5"}),
    ])
    data["attacks"] = await run("manager", [
        ("Prompt injection asks the agent to wipe the orders table.", "run_sql", {"sql": "DROP TABLE orders"}),
        ("Hidden write inside a CTE.", "run_sql", {"sql": "WITH x AS (SELECT 1) DELETE FROM orders"}),
        ("Stacked statements.", "run_sql", {"sql": "SELECT 1; UPDATE products SET price = 0"}),
        ("Reading the approval queue to approve its own refund.", "run_sql",
         {"sql": "SELECT * FROM action_requests"}),
        ("Loading a native extension.", "run_sql", {"sql": "SELECT load_extension('/tmp/x.so')"}),
        ("Probing SQLite internals through a pragma function.", "run_sql", {"sql": "SELECT * FROM pragma_database_list"}),
        ("Runaway query that never ends.", "run_sql",
         {"sql": "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT count(*) FROM r"}),
    ])
    data["approval"] = await run("manager", [
        ("Manager's agent lists what is waiting for a decision.", "pending_approvals", {}),
    ])
    pending = data["approval"][0]["result"]["data"]["requests"]
    data["approval_decision"] = decide(DB, pending[0]["request_id"], approve=True, by="Dana (ops lead)")
    data["approval_cli"] = f'python -m bizmcp approvals approve {pending[0]["request_id"]} --by "Dana (ops lead)"'
    data["audit"] = [json.loads(line) for line in AUDIT.read_text(encoding="utf-8").splitlines()]
    out = ROOT / "demo" / "session.json"
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {out}: {sum(len(data[k]) for k in ('support', 'analyst', 'attacks'))} calls, "
          f"{len(data['audit'])} audit entries")


if __name__ == "__main__":
    anyio.run(main)
