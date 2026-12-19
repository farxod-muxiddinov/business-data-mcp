"""The MCP server: business tools for AI agents, scoped by role, guarded and audited."""
from __future__ import annotations

import functools
import json
import math
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .audit import AuditLog
from .db import INTERNAL_TABLES, PII_COLUMNS
from .safety import QueryRejected, SafeReader, mask_email, mask_phone

Role = Literal["analyst", "support", "manager"]

# Which tools each role gets. A tool a role doesn't have is not even listed to the agent.
ROLE_TOOLS: dict[str, set[str]] = {
    "analyst": {"list_tables", "run_sql", "sales_summary", "low_stock"},
    "support": {"list_tables", "find_customer", "get_order", "open_tickets", "update_ticket", "request_refund"},
}
ROLE_TOOLS["manager"] = ROLE_TOOLS["analyst"] | ROLE_TOOLS["support"] | {"pending_approvals"}
ROLE_SEES_PII = {"analyst": False, "support": False, "manager": True}

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE_SAFE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE_REQUEST = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                open_world_hint=False)

INSTRUCTIONS = """Tools for the Harbor & Pine online store (orders, customers, products, support tickets).
Data access is read-only except for two narrow actions: updating a support ticket, and requesting a
refund. Refunds are never executed by the agent: they wait for a human to approve them.
Customer emails and phone numbers are hidden or masked unless the role allows them.
Prefer the specific tools; use run_sql for ad-hoc analysis (SQLite dialect, SELECT only)."""


def build_server(db_path: str | Path, role: Role = "support", *, audit_path: str | Path | None = None,
                 max_calls_per_minute: int = 60,
                 clock: Callable[[], datetime] | None = None) -> tuple[MCPServer, AuditLog]:
    if role not in ROLE_TOOLS:
        raise ValueError(f"unknown role {role!r}; use one of {sorted(ROLE_TOOLS)}")
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"database not found: {db_path} (run: python -m bizmcp seed)")
    clock = clock or (lambda: datetime.now(timezone.utc))
    see_pii = ROLE_SEES_PII[role]
    reader = SafeReader(db_path, see_pii=see_pii)
    audit = AuditLog(audit_path, clock)
    calls: deque[float] = deque()
    mcp = MCPServer("business-data", title="Harbor & Pine business data", version="1.0.0",
                    instructions=INSTRUCTIONS)

    def q(sql: str, params: tuple = ()) -> list[dict]:
        """Run one of our own fixed queries through the same guarded reader."""
        res = reader.query(sql, params)
        return [dict(zip(res.columns, r)) for r in res.rows]

    def writer() -> sqlite3.Connection:
        con = sqlite3.connect(db_path)
        con.execute("PRAGMA foreign_keys = ON")
        return con

    def tool(annotations: ToolAnnotations, title: str):
        """Register a tool only if this role has it, with rate limiting and audit logging."""
        def decorate(fn):
            if fn.__name__ not in ROLE_TOOLS[role]:
                return fn

            @functools.wraps(fn)
            def guarded(*args, **kwargs):
                now = time.monotonic()
                while calls and now - calls[0] > 60:
                    calls.popleft()
                if len(calls) >= max_calls_per_minute:
                    audit.write(role=role, tool=fn.__name__, args=kwargs, outcome="rate_limited")
                    raise ToolError(f"Rate limit: at most {max_calls_per_minute} tool calls per minute.")
                calls.append(now)
                started = time.monotonic()
                try:
                    result = fn(*args, **kwargs)
                except QueryRejected as e:
                    audit.write(role=role, tool=fn.__name__, args=kwargs, outcome="blocked", reason=str(e))
                    raise ToolError(str(e)) from None
                except ToolError as e:
                    audit.write(role=role, tool=fn.__name__, args=kwargs, outcome="refused", reason=str(e))
                    raise
                rows = result.get("row_count") if isinstance(result, dict) else None
                audit.write(role=role, tool=fn.__name__, args=kwargs, outcome="ok", rows=rows,
                            ms=int((time.monotonic() - started) * 1000))
                return result

            mcp.tool(title=title, annotations=annotations)(guarded)
            return fn
        return decorate

    # ---------------------------------------------------------------- data tools

    @tool(READ, "List tables and columns")
    def list_tables() -> dict[str, Any]:
        """List the business tables, their columns and row counts. Start here before writing SQL."""
        out = []
        con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            for name in names:
                if name in INTERNAL_TABLES:
                    continue
                cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')]
                hidden = [c for c in cols if (name, c) in PII_COLUMNS and not see_pii]
                count = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                out.append({"table": name, "rows": count, "columns": cols, "hidden_for_your_role": hidden})
        finally:
            con.close()
        return {"tables": out, "row_count": len(out), "dialect": "SQLite"}

    @tool(READ, "Run a read-only SQL query")
    def run_sql(sql: str) -> dict[str, Any]:
        """Run one read-only SQL SELECT (SQLite dialect) for ad-hoc analysis.

        Returns at most 200 rows; aggregate in SQL instead of pulling raw rows.
        Writes, schema changes, PRAGMA and ATTACH are refused by the database itself.
        Columns your role may not see (customer email/phone) come back as null.
        """
        res = reader.query(sql)
        return {"columns": res.columns, "rows": res.rows, "row_count": len(res.rows),
                "truncated": res.truncated, "ms": res.ms, "pii_hidden": not see_pii}

    @tool(READ, "Sales summary")
    def sales_summary(start: str, end: str,
                      group_by: Literal["day", "week", "month", "category", "city"] = "week") -> dict[str, Any]:
        """Revenue, order count and average order value between two ISO dates (inclusive),
        grouped by day, week, month, product category or customer city. Cancelled orders are excluded."""
        try:
            d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            raise ToolError("Dates must be ISO format, e.g. 2026-11-01.") from None
        if d1 < d0:
            raise ToolError("end is before start.")
        key = {"day": "o.created_at", "week": "strftime('%Y-W%W', o.created_at)",
               "month": "strftime('%Y-%m', o.created_at)", "category": "p.category", "city": "c.city"}[group_by]
        if group_by == "category":
            sql = f"""SELECT {key} AS bucket, round(sum(i.qty * i.unit_price), 2) AS revenue,
                      count(DISTINCT o.id) AS orders, sum(i.qty) AS units
                      FROM orders o JOIN order_items i ON i.order_id = o.id JOIN products p ON p.id = i.product_id
                      WHERE o.status != 'cancelled' AND o.created_at BETWEEN ? AND ?
                      GROUP BY bucket ORDER BY revenue DESC"""
        else:
            sql = f"""SELECT {key} AS bucket, round(sum(o.total), 2) AS revenue, count(*) AS orders,
                      round(avg(o.total), 2) AS avg_order_value
                      FROM orders o JOIN customers c ON c.id = o.customer_id
                      WHERE o.status != 'cancelled' AND o.created_at BETWEEN ? AND ?
                      GROUP BY bucket ORDER BY bucket"""
        rows = q(sql, (d0.isoformat(), d1.isoformat()))
        return {"group_by": group_by, "start": start, "end": end, "rows": rows, "row_count": len(rows),
                "total_revenue": round(sum(r["revenue"] for r in rows), 2)}

    @tool(READ, "Low-stock products")
    def low_stock(limit: int = 20) -> dict[str, Any]:
        """Products at or below their reorder level, with units sold in the last 30 days
        and days of stock left at that pace. Use this to plan purchase orders."""
        today = clock().date()
        since = date.fromordinal(today.toordinal() - 30).isoformat()
        rows = q("""SELECT p.sku, p.name, p.category, p.stock, p.reorder_level,
                    coalesce(sum(CASE WHEN o.created_at >= ? AND o.status != 'cancelled' THEN i.qty END), 0)
                      AS sold_30d
                    FROM products p LEFT JOIN order_items i ON i.product_id = p.id
                    LEFT JOIN orders o ON o.id = i.order_id
                    WHERE p.stock <= p.reorder_level GROUP BY p.id ORDER BY p.stock LIMIT ?""",
                 (since, max(1, min(limit, 100))))
        for r in rows:
            r["days_of_cover"] = round(r["stock"] / (r["sold_30d"] / 30), 1) if r["sold_30d"] else None
        return {"products": rows, "row_count": len(rows)}

    # ------------------------------------------------------------ support tools

    @tool(READ, "Find a customer")
    def find_customer(query: str) -> dict[str, Any]:
        """Find customers by part of their name, or by their exact email address. Contact details are
        masked unless your role may see them; ask the customer to confirm the last 4 digits of their phone."""
        query = query.strip().lower()
        if len(query) < 2:
            raise ToolError("Search needs at least 2 characters.")
        # Escape LIKE wildcards so the agent can't send '%' or '_' patterns.
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        # Roles that can't see emails only get exact email matches: partial matching on a hidden
        # column would let an agent rebuild the address one character at a time.
        email_match = "lower(c.email) LIKE ? ESCAPE '\\'" if see_pii else "lower(c.email) = ?"
        email_param = like if see_pii else query
        con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute(
            """SELECT c.id, c.name, c.email, c.phone, c.city,
               (SELECT count(*) FROM orders o WHERE o.customer_id = c.id) AS orders,
               (SELECT round(coalesce(sum(total), 0), 2) FROM orders o
                 WHERE o.customer_id = c.id AND o.status != 'cancelled') AS lifetime_value,
               (SELECT count(*) FROM tickets t WHERE t.customer_id = c.id AND t.status != 'resolved')
                 AS open_tickets
               FROM customers c WHERE lower(c.name) LIKE ? ESCAPE '\\' OR """ + email_match + " LIMIT 10",
            (like, email_param))]
        con.close()
        if not see_pii:
            for r in rows:
                r["email"], r["phone"] = mask_email(r["email"]), mask_phone(r["phone"])
        return {"customers": rows, "row_count": len(rows), "contact_details": "full" if see_pii else "masked"}

    @tool(READ, "Get an order")
    def get_order(order_id: int) -> dict[str, Any]:
        """Full details of one order: status, line items, customer name, related tickets and
        any refund requests already made for it."""
        order = q("""SELECT o.id, o.status, o.created_at, o.total, c.id AS customer_id, c.name AS customer
                     FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = ?""", (order_id,))
        if not order:
            raise ToolError(f"Order {order_id} not found.")
        items = q("""SELECT p.sku, p.name, i.qty, i.unit_price, round(i.qty * i.unit_price, 2) AS line_total
                     FROM order_items i JOIN products p ON p.id = i.product_id WHERE i.order_id = ?""", (order_id,))
        tickets = q("SELECT id, subject, status, priority FROM tickets WHERE order_id = ?", (order_id,))
        return {**order[0], "items": items, "tickets": tickets, "refund_requests": _refunds_for(order_id),
                "row_count": 1}

    @tool(READ, "Open support tickets")
    def open_tickets(priority: Literal["low", "normal", "high"] | None = None) -> dict[str, Any]:
        """Support tickets that are not resolved, oldest first, optionally filtered by priority."""
        sql = """SELECT t.id, t.subject, t.status, t.priority, t.created_at, t.order_id, c.name AS customer
                 FROM tickets t JOIN customers c ON c.id = t.customer_id WHERE t.status != 'resolved'"""
        params: tuple = ()
        if priority:
            sql, params = sql + " AND t.priority = ?", (priority,)
        rows = q(sql + " ORDER BY t.created_at", params)
        return {"tickets": rows, "row_count": len(rows)}

    @tool(WRITE_SAFE, "Update a support ticket")
    def update_ticket(ticket_id: int, status: Literal["open", "waiting_on_customer", "resolved"],
                      note: str) -> dict[str, Any]:
        """Change a ticket's status and add an internal note describing what was done.
        This is the only direct write an agent can make."""
        note = note.strip()
        if not 5 <= len(note) <= 500:
            raise ToolError("note must be 5-500 characters and say what was done.")
        con = writer()
        with con:
            cur = con.execute("UPDATE tickets SET status = ?, note = ? WHERE id = ?",
                              (status, f"[{role} agent {clock().date()}] {note}", ticket_id))
        con.close()
        if cur.rowcount == 0:
            raise ToolError(f"Ticket {ticket_id} not found.")
        return {"ticket_id": ticket_id, "status": status, "row_count": 1}

    def _refunds_for(order_id: int) -> list[dict]:
        con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        rows = con.execute("SELECT id, payload, status FROM action_requests WHERE kind = 'refund'").fetchall()
        con.close()
        out = []
        for rid, payload, status in rows:
            p = json.loads(payload)
            if p["order_id"] == order_id:
                out.append({"request_id": rid, "amount": p["amount"], "status": status})
        return out

    @tool(WRITE_REQUEST, "Request a refund (needs human approval)")
    def request_refund(order_id: int, amount: float, reason: str) -> dict[str, Any]:
        """Ask for a refund on a shipped or delivered order. Nothing is paid out: the request goes to an
        approval queue and a human approves or rejects it. Refunds can't exceed what is left to refund."""
        order = q("SELECT id, status, total FROM orders WHERE id = ?", (order_id,))
        if not order:
            raise ToolError(f"Order {order_id} not found.")
        o = order[0]
        if o["status"] not in ("shipped", "delivered"):
            raise ToolError(f"Order {order_id} is {o['status']}; only shipped or delivered orders can be refunded.")
        if len(reason.strip()) < 10:
            raise ToolError("Give a reason of at least 10 characters (it is shown to the approver).")
        if not math.isfinite(amount):  # NaN slips past both "<= 0" and "> left"
            raise ToolError("Amount must be a finite number.")
        amount = round(amount, 2)
        con = writer()
        con.isolation_level = None  # we manage the transaction ourselves
        try:
            # BEGIN IMMEDIATE takes the write lock first, so two concurrent requests can't both see
            # the same "amount left" and together refund more than the order total.
            con.execute("BEGIN IMMEDIATE")
            already = 0.0
            for (payload,) in con.execute("SELECT payload FROM action_requests "
                                          "WHERE kind = 'refund' AND status != 'rejected'"):
                p = json.loads(payload)
                if p["order_id"] == order_id:
                    already += p["amount"]
            left = round(o["total"] - already, 2)
            if amount <= 0 or amount > left:
                raise ToolError(f"Amount must be between 0.01 and {left:.2f} (order total {o['total']:.2f}, "
                                f"already requested {already:.2f}).")
            cur = con.execute(
                "INSERT INTO action_requests (kind, payload, requested_by, created_at) VALUES ('refund', ?, ?, ?)",
                (json.dumps({"order_id": order_id, "amount": amount, "reason": reason.strip()}, allow_nan=False),
                 f"agent:{role}", clock().isoformat(timespec="seconds")))
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()
        return {"request_id": cur.lastrowid, "status": "pending_approval", "order_id": order_id, "amount": amount,
                "message": "Refund request queued. A person must approve it before any money moves.",
                "row_count": 1}

    @tool(READ, "Pending approvals")
    def pending_approvals() -> dict[str, Any]:
        """Refund requests waiting for a human decision (managers only)."""
        con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        rows = con.execute("SELECT id, kind, payload, requested_by, created_at FROM action_requests "
                           "WHERE status = 'pending_approval' ORDER BY id").fetchall()
        con.close()
        out = [{"request_id": r[0], "kind": r[1], **json.loads(r[2]), "requested_by": r[3], "created_at": r[4]}
               for r in rows]
        return {"requests": out, "row_count": len(out)}

    # ------------------------------------------------------ resource and prompt

    @mcp.resource("schema://overview", title="Database overview", mime_type="text/markdown")
    def schema_overview() -> str:
        """What each table means, for writing correct SQL."""
        return ("# Harbor & Pine data\n"
                "- customers(id, name, email*, phone*, city, created_at)  *hidden unless allowed\n"
                "- products(id, sku, name, category, price, stock, reorder_level)\n"
                "- orders(id, customer_id, status pending|shipped|delivered|cancelled, created_at, total)\n"
                "- order_items(order_id, product_id, qty, unit_price)\n"
                "- tickets(id, customer_id, order_id, subject, status, priority, created_at, note)\n"
                "Dates are ISO strings (YYYY-MM-DD). Revenue excludes cancelled orders.\n")

    @mcp.prompt(title="Weekly operations report")
    def weekly_ops_report(week_start: str) -> str:
        """Ask the agent for a weekly ops report starting at week_start (ISO date)."""
        return (f"Write the weekly operations report for the week starting {week_start}. Use sales_summary "
                "for revenue by day and by category, compare with the previous week, list low_stock items "
                "that need a purchase order, and summarise open high-priority tickets. Keep it under 250 "
                "words with a short 'Actions for this week' list.")

    return mcp, audit


def decide(db_path: str | Path, request_id: int, approve: bool, by: str) -> dict:
    """Human approval step, run from the CLI, never exposed as an MCP tool."""
    con = sqlite3.connect(db_path)
    with con:
        cur = con.execute(
            "UPDATE action_requests SET status = ?, decided_at = ?, decided_by = ? "
            "WHERE id = ? AND status = 'pending_approval'",
            ("approved" if approve else "rejected", datetime.now(timezone.utc).isoformat(timespec="seconds"),
             by, request_id))
    con.close()
    if cur.rowcount == 0:
        raise ValueError(f"request {request_id} is not pending")
    return {"request_id": request_id, "status": "approved" if approve else "rejected", "by": by}
