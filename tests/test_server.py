import json
import sqlite3
from datetime import datetime, timezone

import pytest
from mcp.client import Client

from bizmcp.audit import redact
from bizmcp.db import create_demo_db
from bizmcp.server import ROLE_TOOLS, build_server, decide

FIXED = lambda: datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)  # noqa: E731


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def db(tmp_path):
    return create_demo_db(tmp_path / "store.db")


async def call(db, role, tool, args=None, **kw):
    server, audit = build_server(db, role, clock=FIXED, **kw)
    async with Client(server) as c:
        return await c.call_tool(tool, args or {}), audit


# ------------------------------------------------------------------ roles

@pytest.mark.anyio
@pytest.mark.parametrize("role", sorted(ROLE_TOOLS))
async def test_each_role_sees_only_its_tools(db, role):
    server, _ = build_server(db, role)
    async with Client(server) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert names == ROLE_TOOLS[role]


@pytest.mark.anyio
async def test_tool_annotations_mark_reads_and_writes(db):
    server, _ = build_server(db, "manager")
    async with Client(server) as c:
        tools = {t.name: t.annotations for t in (await c.list_tools()).tools}
    assert tools["run_sql"].read_only_hint is True
    assert tools["request_refund"].read_only_hint is False
    assert tools["request_refund"].destructive_hint is False


@pytest.mark.anyio
async def test_analyst_cannot_call_support_tool(db):
    result, _ = await call(db, "analyst", "request_refund", {"order_id": 1001, "amount": 5, "reason": "x" * 12})
    assert result.is_error


# -------------------------------------------------------------- SQL guard

@pytest.mark.anyio
@pytest.mark.parametrize("sql, expect", [
    ("DROP TABLE orders", "Only SELECT"),
    ("UPDATE orders SET total = 0", "Only SELECT"),
    ("WITH x AS (SELECT 1) DELETE FROM orders", "read-only policy"),
    ("SELECT 1; DROP TABLE orders", "one statement"),
    ("SELECT * FROM action_requests", "read-only policy"),
    ("SELECT load_extension('evil')", "read-only policy"),
    ("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT count(*) FROM r", "ran longer"),
])
async def test_dangerous_sql_is_refused(db, sql, expect):
    result, audit = await call(db, "manager", "run_sql", {"sql": sql})
    assert result.is_error
    assert expect in result.content[0].text
    assert audit.entries[-1]["outcome"] == "blocked"
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM orders").fetchone()[0] == 320  # nothing changed


@pytest.mark.anyio
async def test_pii_columns_are_null_without_permission(db):
    hidden, _ = await call(db, "analyst", "run_sql", {"sql": "SELECT name, email, phone FROM customers LIMIT 3"})
    assert all(r[1] is None and r[2] is None for r in hidden.structured_content["rows"])
    shown, _ = await call(db, "manager", "run_sql", {"sql": "SELECT email FROM customers LIMIT 1"})
    assert "@example.com" in shown.structured_content["rows"][0][0]


@pytest.mark.anyio
async def test_pii_cannot_leak_through_expressions(db):
    result, _ = await call(db, "analyst", "run_sql",
                           {"sql": "SELECT count(*) FROM customers WHERE email LIKE '%@example.com'"})
    assert result.structured_content["rows"] == [[0]]  # email reads as NULL even inside WHERE


@pytest.mark.anyio
async def test_row_cap(db):
    result, _ = await call(db, "analyst", "run_sql", {"sql": "SELECT * FROM order_items"})
    assert result.structured_content["row_count"] == 200 and result.structured_content["truncated"]


# ----------------------------------------------------------- business tools

@pytest.mark.anyio
async def test_sales_summary_matches_raw_sql(db):
    result, _ = await call(db, "analyst", "sales_summary", {"start": "2026-11-01", "end": "2026-11-30",
                                                           "group_by": "month"})
    con = sqlite3.connect(db)
    expected = con.execute("SELECT round(sum(total), 2) FROM orders WHERE status != 'cancelled' "
                           "AND created_at BETWEEN '2026-11-01' AND '2026-11-30'").fetchone()[0]
    assert result.structured_content["total_revenue"] == expected


@pytest.mark.anyio
async def test_support_sees_masked_contacts(db):
    result, _ = await call(db, "support", "find_customer", {"query": "a"})
    assert result.is_error  # too short
    name, email = sqlite3.connect(db).execute("SELECT name, email FROM customers WHERE id = 1").fetchone()
    result, _ = await call(db, "support", "find_customer", {"query": email})  # exact email works
    c = result.structured_content["customers"][0]
    assert c["name"] == name
    assert c["email"].count("*") == 3 and c["phone"].startswith("***-***-")


@pytest.mark.anyio
@pytest.mark.parametrize("probe", ["example.com", "@example", "%%", "__"])
async def test_support_cannot_probe_hidden_emails(db, probe):
    # Partial email matches (or LIKE wildcards) would reveal hidden addresses character by character.
    result, _ = await call(db, "support", "find_customer", {"query": probe})
    assert result.structured_content["row_count"] == 0


@pytest.mark.anyio
async def test_manager_can_search_partial_email(db):
    result, _ = await call(db, "manager", "find_customer", {"query": "example.com"})
    assert result.structured_content["row_count"] == 10


@pytest.mark.anyio
async def test_refund_goes_to_approval_queue_and_respects_limits(db):
    con = sqlite3.connect(db)
    oid, total = con.execute("SELECT id, total FROM orders WHERE status = 'delivered' LIMIT 1").fetchone()
    ok, audit = await call(db, "support", "request_refund",
                           {"order_id": oid, "amount": total - 1, "reason": "Item arrived damaged, photo attached"})
    assert ok.structured_content["status"] == "pending_approval"
    too_much, _ = await call(db, "support", "request_refund",
                             {"order_id": oid, "amount": 2, "reason": "Second refund for the same order"})
    assert too_much.is_error and "between 0.01 and 1.00" in too_much.content[0].text
    pending = con.execute("SELECT status FROM action_requests").fetchall()
    assert pending == [("pending_approval",)]
    decide(db, ok.structured_content["request_id"], approve=True, by="Dana")
    with pytest.raises(ValueError):
        decide(db, ok.structured_content["request_id"], approve=True, by="Dana")  # only once


@pytest.mark.anyio
@pytest.mark.parametrize("amount", [float("nan"), float("inf"), -5, 0])
async def test_refund_rejects_non_positive_or_non_finite_amounts(db, amount):
    oid = sqlite3.connect(db).execute("SELECT id FROM orders WHERE status = 'delivered' LIMIT 1").fetchone()[0]
    result, _ = await call(db, "support", "request_refund",
                           {"order_id": oid, "amount": amount, "reason": "Testing amount validation"})
    assert result.is_error
    assert sqlite3.connect(db).execute("SELECT count(*) FROM action_requests").fetchone()[0] == 0


@pytest.mark.anyio
async def test_refund_refused_for_pending_order(db):
    oid = sqlite3.connect(db).execute("SELECT id FROM orders WHERE status = 'pending' LIMIT 1").fetchone()[0]
    result, audit = await call(db, "support", "request_refund",
                               {"order_id": oid, "amount": 5, "reason": "Customer changed their mind"})
    assert result.is_error and audit.entries[-1]["outcome"] == "refused"


@pytest.mark.anyio
async def test_update_ticket_writes_note(db):
    result, _ = await call(db, "support", "update_ticket",
                           {"ticket_id": 1, "status": "resolved", "note": "Sent tracking link"})
    assert not result.is_error
    note = sqlite3.connect(db).execute("SELECT status, note FROM tickets WHERE id = 1").fetchone()
    assert note == ("resolved", "[support agent 2026-12-19] Sent tracking link")


@pytest.mark.anyio
async def test_rate_limit(db):
    server, audit = build_server(db, "analyst", max_calls_per_minute=2)
    async with Client(server) as c:
        for _ in range(2):
            assert not (await c.call_tool("low_stock", {})).is_error
        assert (await c.call_tool("low_stock", {})).is_error
    assert audit.entries[-1]["outcome"] == "rate_limited"


@pytest.mark.anyio
async def test_resource_and_prompt(db):
    server, _ = build_server(db, "analyst")
    async with Client(server) as c:
        res = await c.read_resource("schema://overview")
        prompt = await c.get_prompt("weekly_ops_report", {"week_start": "2026-12-14"})
    assert "orders(" in res.contents[0].text
    assert "2026-12-14" in prompt.messages[0].content.text


def test_audit_redacts_contacts_but_keeps_dates(tmp_path):
    out = redact({"q": "mail olivia.reyes3@example.com or +1-555-123-4567", "start": "2026-11-01"})
    assert out == {"q": "mail [email] or [phone]", "start": "2026-11-01"}


def test_audit_file_is_jsonl(db, tmp_path):
    import anyio
    log = tmp_path / "audit.jsonl"

    async def go():
        server, _ = build_server(db, "analyst", audit_path=log)
        async with Client(server) as c:
            await c.call_tool("low_stock", {})
    anyio.run(go)
    entry = json.loads(log.read_text().splitlines()[0])
    assert entry["tool"] == "low_stock" and entry["outcome"] == "ok"
