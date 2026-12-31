"""FalkorDB connection layer.

Three modes:
- EMBEDDED (default): real FalkorDB engine via falkordblite (redislite).
  No Docker, no server needed. Used for local dev and demo.
- EXTERNAL: connect to a real FalkorDB server (FalkorDB Cloud / Docker)
  when FALKOR_HOST is set. Used at hackathon time.
- MEMORY (fallback): pure-Python in-memory graph when neither works
  (e.g. Vercel serverless blocks the redislite binary). Same data model,
  same API — demo stays fully functional.

Embedded/external run REAL Cypher against a REAL FalkorDB engine.
Memory mode is an honest fallback for serverless (labeled in /api/status).
"""
import os
import traceback

from app.memory_graph import normalize_phone

GRAPH_NAME = "dealership_brain"

# Last graph initialization error (for diagnostics via /api/status)
_last_error = None

# Singleton memory fallback (per process)
_memory_graph = None


def _convo_topic(intent):
    """Human topic label for a conversation — internal intent values
    never reach the public UI."""
    return {"sales": "Sales chat", "service": "Service chat",
            "finance": "Finance chat", "callback": "Callback request",
            "policy": "Policy question"}.get(intent, "General chat")


def _segment_label(segment):
    return {"new": "New customer", "mid": "Mid-range budget",
            "premium": "Premium budget", "budget": "Budget-focused"}.get(
                str(segment or "").lower(), "Customer")


def _plain_words(value):
    return str(value or "").replace("_", " ").strip().capitalize()


def _priority_label(priority):
    return {"high": "Urgent", "normal": "Normal", "low": "Low"}.get(
        str(priority or "").lower(), _plain_words(priority) or "Normal")


def _stage_label(stage):
    return {"received": "Received", "diagnosing": "Diagnosing",
            "parts_ordered": "Parts ordered", "in_progress": "In progress",
            "quality_check": "Quality check", "ready": "Ready"}.get(
                str(stage or "").lower(), _plain_words(stage) or "Received")


def get_last_error():
    return _last_error


_demo_snap_ts = 0
_demo_gen = 0
_demo_tz_override = None


def _demo_store_record():
    """The persisted demo-graph snapshot record, or None."""
    try:
        from app import store as _S
        s = _S.get_store()
        if s is None:
            return None
        return s.get("TenantGraph", "slug", "demo")
    except Exception:
        return None


def _get_memory_graph():
    global _memory_graph, _demo_snap_ts, _demo_gen, _demo_tz_override
    if _memory_graph is None:
        from app.memory_graph import MemoryGraph
        _memory_graph = MemoryGraph(seed_demo=False)
        rec = _demo_store_record()
        if rec and rec.get("graph"):
            # Restore the shared demo state (user captures included) so a
            # cold serverless instance continues where the last one left off
            # instead of reseeding and silently dropping demo work.
            _memory_graph.restore(rec["graph"])
            _demo_snap_ts = int(rec.get("ts") or 0)
            _demo_gen = int(rec.get("gen") or 0)
            _demo_tz_override = rec.get("tz") or None
        else:
            _memory_graph._seed()
            persist_demo_graph()
    return _memory_graph


def _sync_demo_graph():
    """Pull a newer persisted demo snapshot into this process, so work
    done on another serverless instance (e.g. a staff quick-capture)
    is visible here instead of vanishing.

    Deliberately NOT throttled: a throttled sync let a stale instance
    serve (and then re-persist) pre-reset data after another instance
    had reset the demo — the reset appeared not to stick. A demo reset
    bumps the snapshot generation; any instance that sees a higher
    generation adopts it wholesale, timezone override included."""
    global _demo_snap_ts, _demo_gen, _demo_tz_override
    rec = _demo_store_record()
    if not rec or not rec.get("graph"):
        return
    rts = int(rec.get("ts") or 0)
    rgen = int(rec.get("gen") or 0)
    # Generation dominates: NEVER adopt a lower generation, even with a
    # newer timestamp. A stale instance whose persist raced a reset
    # writes pre-reset data with a fresh ts; adopting it by ts alone
    # resurrected wiped entries after a successful reset. Within the
    # same generation, the newer timestamp wins (normal captures).
    if rgen > _demo_gen or (rgen == _demo_gen and rts > _demo_snap_ts):
        _get_memory_graph().restore(rec["graph"])
        _demo_snap_ts = rts
        _demo_gen = rgen
        _demo_tz_override = rec.get("tz") or None


def persist_demo_graph(new_generation=False):
    """Write the demo memory graph to the persistent store (best-effort).
    Without this, demo captures lived only in one serverless instance's
    memory and disappeared on the next cold instance.

    new_generation=True is the explicit demo reset: it bumps the
    generation and clears the demo timezone override, so every other
    instance adopts the fresh seed and no stale instance can resurrect
    pre-reset data by persisting its old in-memory graph afterwards."""
    global _demo_snap_ts, _demo_gen, _demo_tz_override
    if _memory_graph is None:
        return
    try:
        from app import store as _S
        s = _S.get_store()
        if s is None:
            if new_generation:
                _demo_gen += 1
                _demo_tz_override = None
            return
        rec = s.get("TenantGraph", "slug", "demo")
        rgen = int((rec or {}).get("gen") or 0)
        if not new_generation and rgen > _demo_gen:
            # A reset happened on another instance while this request
            # was in flight. Adopt the reset state; never overwrite it
            # with this instance's stale pre-reset graph.
            _sync_demo_graph()
            return
        if new_generation:
            _demo_tz_override = None
            _demo_gen = max(rgen, _demo_gen) + 1
        else:
            _demo_gen = max(rgen, _demo_gen)
        import time as _t
        ts = int(_t.time() * 1000)
        s.put("TenantGraph", "slug", "demo",
              {"ts": ts, "gen": _demo_gen, "tz": _demo_tz_override,
               "graph": _memory_graph.snapshot()})
        _demo_snap_ts = ts
        if new_generation:
            # Confirm the reset generation actually stuck. A stale
            # instance's persist can race ours (read-check-write has
            # no CAS) and regress the stored generation; if that
            # happened, rewrite ours so the reset is final.
            for _ in range(3):
                chk = s.get("TenantGraph", "slug", "demo")
                if int((chk or {}).get("gen") or 0) >= _demo_gen:
                    break
                ts = int(_t.time() * 1000)
                s.put("TenantGraph", "slug", "demo",
                      {"ts": ts, "gen": _demo_gen, "tz": _demo_tz_override,
                       "graph": _memory_graph.snapshot()})
                _demo_snap_ts = ts
    except Exception:
        pass


def demo_timezone_override():
    """The demo workspace's timezone override, synced across instances
    (it rides in the demo snapshot record, so a reset on any instance
    clears it everywhere)."""
    _sync_demo_graph()
    return _demo_tz_override


def set_demo_timezone_override(tz_name):
    """Set/clear the demo timezone override and persist it with the
    demo snapshot so every instance agrees. In FalkorDB modes the
    in-process value is enough (single authoritative graph)."""
    global _demo_tz_override
    _, mode = get_graph()
    if mode == "memory":
        _sync_demo_graph()
        _demo_tz_override = tz_name or None
        persist_demo_graph()
    else:
        _demo_tz_override = tz_name or None


def _is_memory(graph):
    from app.memory_graph import MemoryGraph
    return isinstance(graph, MemoryGraph)


def get_db():
    global _last_error
    host = os.environ.get("FALKOR_HOST")
    if host:
        try:
            from falkordb import FalkorDB
            port = int(os.environ.get("FALKOR_PORT", "6379"))
            password = os.environ.get("FALKOR_PASSWORD") or None
            username = os.environ.get("FALKOR_USERNAME") or None
            use_ssl = (os.environ.get("FALKOR_SSL") or "").strip().lower() in ("1", "true", "yes")
            kwargs = {"host": host, "port": port, "password": password}
            if username:
                kwargs["username"] = username
            if use_ssl:
                kwargs["ssl"] = True
            try:
                db = FalkorDB(**kwargs)
            except TypeError:
                # Older client without username/ssl kwargs — plain connection.
                db = FalkorDB(host=host, port=port, password=password)
            _last_error = None
            return db, "external"
        except Exception as e:
            _last_error = f"External FalkorDB failed: {type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}"
            raise RuntimeError(_last_error)
    try:
        from redislite import FalkorDB
        # Persistent file so seed data survives across processes/restarts.
        # On serverless (Vercel) the app dir (/var/task) is read-only — use /tmp.
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        default_dir = os.path.join(here, "falkordb-data")
        data_dir = os.environ.get("FALKOR_DATA_DIR", default_dir)
        try:
            os.makedirs(data_dir, exist_ok=True)
        except OSError:
            # Read-only filesystem (e.g. Vercel /var/task) — fall back to /tmp
            data_dir = os.path.join("/tmp", "falkordb-data")
            os.makedirs(data_dir, exist_ok=True)
        db = FalkorDB(os.path.join(data_dir, "brain.db"))
        _last_error = None
        return db, "embedded"
    except Exception as e:
        # Embedded FalkorDB failed (e.g. redislite binary blocked on serverless).
        # Fall back to pure-Python in-memory graph — demo stays fully functional.
        _last_error = (f"Embedded FalkorDB (redislite) failed: {type(e).__name__}: {e}. "
                       f"Fell back to in-memory graph.")
        return _get_memory_graph(), "memory"


_seeded_this_process = False


def get_graph(auto_seed=True):
    """Return (graph, mode). ensure_schema runs lazily (idempotent) so the app
    works even when the FastAPI startup event never fires (e.g. Mangum on Vercel).

    When auto_seed is True (default), an empty graph is seeded once per process
    with the fictional demo dataset — this makes cold starts on serverless
    (Vercel) immediately demoable. Pass auto_seed=False from seed() itself to
    avoid re-entry.

    Modes: 'external' | 'embedded' | 'memory' (fallback, same API).
    """
    global _seeded_this_process
    try:
        db, mode = get_db()
    except RuntimeError:
        # External FalkorDB explicitly configured but failed — fall back to memory
        # rather than crash (keeps demo alive; /api/status shows the diagnostic).
        return _get_memory_graph(), "memory"
    except Exception:
        return _get_memory_graph(), "memory"
    if mode == "memory":
        # get_db already returned the memory graph directly; pull any
        # newer persisted demo snapshot so captures from other instances
        # are visible here.
        _sync_demo_graph()
        return db, mode
    graph = db.select_graph(GRAPH_NAME)
    # Lazy schema ensure: idempotent, and guarantees indexes exist even when
    # the FastAPI startup event never runs (e.g. Mangum/lifespan="off" on Vercel).
    try:
        ensure_schema(graph)
    except Exception:
        pass
    if auto_seed and not _seeded_this_process:
        _seeded_this_process = True
        try:
            res = graph.query("MATCH (n) RETURN count(n) AS c")
            count = res.result_set[0][0] if res.result_set else 0
            if count == 0:
                from app import seed as seedmod  # lazy: avoids circular import
                seedmod.seed()
        except Exception:
            pass
    return graph, mode


# Per-tenant memory graphs (SaaS workspaces) — slug -> MemoryGraph
_tenant_memory_graphs = {}


def _get_tenant_memory_graph(slug):
    g = _tenant_memory_graphs.get(slug)
    if g is None:
        from app.memory_graph import MemoryGraph
        g = MemoryGraph(seed_demo=False)
        # Restore the tenant's saved graph from the persistent store
        # (survives serverless cold starts when a store is configured).
        try:
            from app import store as _S
            s = _S.get_store()
            if s is not None:
                snap = s.get("TenantGraph", "slug", slug)
                if snap:
                    g.restore(snap)
        except Exception:
            pass
        _tenant_memory_graphs[slug] = g
    return g


def persist_tenant_graph(slug):
    """Write a tenant's in-memory graph back to the persistent store.
    Called after write requests (see app.main middleware). The demo
    workspace persists too — otherwise demo captures vanish across
    serverless instances. No-op for FalkorDB-backed tenants (already
    durable) and when no store is configured. Best-effort by design."""
    if not slug:
        return
    if slug == "demo":
        persist_demo_graph()
        return
    g = _tenant_memory_graphs.get(slug)
    if g is None:
        return
    try:
        from app import store as _S
        s = _S.get_store()
        if s is not None:
            s.put("TenantGraph", "slug", slug, g.snapshot())
    except Exception:
        pass


def get_tenant_graph(slug):
    """Return (graph, mode) for a SaaS workspace (tenant).

    'demo' (or empty) = the original single demo graph (get_graph()).
    Any other slug gets its OWN graph — FalkorDB: a separate named graph
    'dealership_<slug>'; memory fallback: a separate EMPTY MemoryGraph.
    Tenant graphs are NEVER seeded with the fictional demo dataset;
    app.seed.seed_workspace() gives a new workspace its starter kit.
    """
    if not slug or slug == "demo":
        return get_graph()
    try:
        db, mode = get_db()
    except Exception:
        return _get_tenant_memory_graph(slug), "memory"
    if mode == "memory":
        return _get_tenant_memory_graph(slug), "memory"
    graph = db.select_graph("dealership_" + slug)
    try:
        ensure_schema(graph)
    except Exception:
        pass
    return graph, mode


def wipe_graph(graph):
    """Delete everything (fresh demo reset)."""
    if _is_memory(graph):
        # Just clear; seed() will re-seed fully via its own CREATE queries.
        # (Do NOT call graph._seed() here — that would duplicate everything.)
        graph._nodes.clear()
        graph._rels.clear()
        graph._next_id = 1
        return
    graph.query("MATCH (n) DETACH DELETE n")


SCHEMA_CYPHER = """
// Indexes for fast lookup (idempotent-ish; FalkorDB ignores duplicates gracefully)
CREATE INDEX FOR (c:Customer) ON (c.phone);
CREATE INDEX FOR (v:Vehicle) ON (v.stock_no);
"""


def ensure_schema(graph):
    if _is_memory(graph):
        return  # no indexes needed
    for stmt in [s.strip() for s in SCHEMA_CYPHER.strip().split(";") if s.strip()]:
        try:
            graph.query(stmt)
        except Exception:
            pass  # index may already exist


# ---------------------------------------------------------------------------
# Read helpers used by agents (real Cypher on FalkorDB, native on memory mode)
# ---------------------------------------------------------------------------

def find_customer_by_phone(graph, phone):
    phone = normalize_phone(phone)
    if _is_memory(graph):
        return graph.find_customer_by_phone(phone)
    res = graph.query(
        "MATCH (c:Customer {phone: $phone}) RETURN c.name, c.budget, c.segment, "
        "c.pref_colour, c.pref_body_type, c.pref_transmission",
        params={"phone": phone},
    )
    if not res.result_set:
        return None
    row = res.result_set[0]
    return {"name": row[0], "budget": row[1], "segment": row[2], "phone": phone,
            "pref_colour": row[3], "pref_body_type": row[4],
            "pref_transmission": row[5]}


def update_customer_preferences(graph, phone, name, budget=None, colour=None,
                                body_type=None, transmission=None):
    phone = normalize_phone(phone)
    if _is_memory(graph):
        return graph.update_customer_preferences(
            phone, name, budget=budget, colour=colour,
            body_type=body_type, transmission=transmission)
    graph.query(
        """
        MERGE (c:Customer {phone: $phone})
        ON CREATE SET c.name = $name, c.segment = 'new'
        SET c.budget = coalesce($budget, c.budget),
            c.pref_colour = coalesce($colour, c.pref_colour),
            c.pref_body_type = coalesce($body_type, c.pref_body_type),
            c.pref_transmission = coalesce($transmission, c.pref_transmission)
        """,
        params={"phone": phone, "name": name, "budget": budget,
                "colour": colour, "body_type": body_type,
                "transmission": transmission},
    )
    return find_customer_by_phone(graph, phone)


def customer_history(graph, phone, limit=5):
    phone = normalize_phone(phone)
    """Past conversations + tickets for a customer (memory across sessions)."""
    if _is_memory(graph):
        return graph.customer_history(phone, limit)
    res = graph.query(
        """
        MATCH (c:Customer {phone: $phone})-[:HAD]->(conv:Conversation)
        RETURN conv.timestamp, conv.summary, conv.intent
        ORDER BY conv.timestamp DESC LIMIT $limit
        """,
        params={"phone": phone, "limit": limit},
    )
    convs = [
        {"timestamp": r[0], "summary": r[1], "intent": r[2]} for r in res.result_set
    ]
    res2 = graph.query(
        """
        MATCH (c:Customer {phone: $phone})-[:REPORTED]->(t:Ticket)
        RETURN t.id, t.issue, t.status, t.priority
        ORDER BY t.id DESC LIMIT $limit
        """,
        params={"phone": phone, "limit": limit},
    )
    tickets = [
        {"id": r[0], "issue": r[1], "status": r[2], "priority": r[3]}
        for r in res2.result_set
    ]
    return {"conversations": convs, "tickets": tickets}


def vehicles_in_budget(graph, budget, limit=5, body_type=None, colour=None,
                       max_mileage=None, title_status=None):
    if _is_memory(graph):
        return graph.vehicles_in_budget(budget, limit, body_type=body_type,
                                        colour=colour, max_mileage=max_mileage,
                                        title_status=title_status)
    clauses = ["v.price <= $budget", "v.status = 'available'"]
    params = {"budget": budget, "limit": limit}
    if body_type:
        clauses.append("toLower(v.body_type) = toLower($body_type)")
        params["body_type"] = body_type
    if colour:
        clauses.append("toLower(v.colour) = toLower($colour)")
        params["colour"] = colour
    if max_mileage:
        clauses.append("v.mileage <= $max_mileage")
        params["max_mileage"] = int(max_mileage)
    if title_status:
        clauses.append("toLower(v.title_status) = toLower($title_status)")
        params["title_status"] = title_status
    res = graph.query(
        f"""
        MATCH (v:Vehicle)
        WHERE {" AND ".join(clauses)}
        RETURN v.stock_no, v.make, v.model, v.year, v.price, v.colour,
               v.body_type, v.mileage, v.title_status
        ORDER BY v.price DESC LIMIT $limit
        """,
        params=params,
    )
    return [
        {"stock_no": r[0], "make": r[1], "model": r[2], "year": r[3], "price": r[4],
         "colour": r[5], "body_type": r[6], "mileage": r[7], "title_status": r[8]}
        for r in res.result_set
    ]


def find_policy(graph, topic_keyword):
    if _is_memory(graph):
        return graph.find_policy(topic_keyword)
    res = graph.query(
        """
        MATCH (p:Policy)
        WHERE toLower(p.topic) CONTAINS toLower($kw) OR toLower(p.content) CONTAINS toLower($kw)
        RETURN p.topic, p.content LIMIT 3
        """,
        params={"kw": topic_keyword},
    )
    return [{"topic": r[0], "content": r[1]} for r in res.result_set]


def churn_risk_customers(graph, limit=5):
    """High-value customers with unresolved high-priority tickets (agent ACTS on this)."""
    if _is_memory(graph):
        return graph.churn_risk_customers(limit)
    res = graph.query(
        """
        MATCH (c:Customer)-[:REPORTED]->(t:Ticket)
        WHERE t.status <> 'resolved' AND t.priority = 'high'
        WITH c, count(t) AS open_tickets
        RETURN c.name, c.phone, c.segment, open_tickets
        ORDER BY open_tickets DESC LIMIT $limit
        """,
        params={"limit": limit},
    )
    return [
        {"name": r[0], "phone": r[1], "segment": r[2], "open_tickets": r[3]}
        for r in res.result_set
    ]


def record_conversation(graph, phone, name, summary, intent):
    phone = normalize_phone(phone)
    """Write memory back to the graph after each turn."""
    if _is_memory(graph):
        graph.record_conversation(phone, name, summary, intent)
        return
    graph.query(
        """
        MERGE (c:Customer {phone: $phone})
        ON CREATE SET c.name = $name, c.segment = 'new'
        CREATE (conv:Conversation {timestamp: timestamp(), summary: $summary, intent: $intent})
        CREATE (c)-[:HAD]->(conv)
        """,
        params={"phone": phone, "name": name, "summary": summary, "intent": intent},
    )


def create_ticket(graph, phone, issue, priority="normal"):
    phone = normalize_phone(phone)
    if _is_memory(graph):
        return graph.create_ticket(phone, issue, priority)
    res = graph.query(
        """
        MATCH (c:Customer {phone: $phone})
        CREATE (t:Ticket {id: 'T' + toString(timestamp()),
                          issue: $issue, status: 'open', stage: 'received',
                          priority: $priority, created: timestamp()})
        CREATE (c)-[:REPORTED]->(t)
        RETURN t.id
        """,
        params={"phone": phone, "issue": issue, "priority": priority},
    )
    return res.result_set[0][0] if res.result_set else None


# ---------------------------------------------------------------------------
# Callbacks / Promises / Ticket stages (new features)
# ---------------------------------------------------------------------------

TICKET_STAGES = ["received", "diagnosing", "parts_ordered",
                 "in_progress", "quality_check", "ready"]

STAGE_MESSAGES = {
    "received": "Hi {name}, we've received your car for: {issue}. We'll keep you posted at every step. — Velocity Motors",
    "diagnosing": "Hi {name}, our technicians are now diagnosing your car. We'll update you once we know more. — Velocity Motors",
    "parts_ordered": "Hi {name}, we've ordered the parts needed for your car. We'll notify you when they arrive. — Velocity Motors",
    "in_progress": "Hi {name}, repair work on your car has started. Our team is on it. — Velocity Motors",
    "quality_check": "Hi {name}, your car is in final quality check. Almost ready! — Velocity Motors",
    "ready": "Hi {name}, great news! Your car is ready for pickup. Please visit us at your convenience. — Velocity Motors",
}


# --- Duplicate guard -------------------------------------------------------
# Running a guided demo twice (or asking for the same 3 PM callback in
# chat twice) must not stack identical open records. An open callback /
# promise for the SAME customer with the SAME wording and the SAME
# deadline is one commitment, not two. Deadlines match when they are
# identical, less than an hour apart (the "simulate missed callback"
# run stamps now-3h, so two runs minutes apart differ slightly), or
# both already overdue (the same missed commitment re-logged). A
# genuinely different time or wording still creates a new record, and
# completed records never block a fresh one.
_DEDUPE_WINDOW_MS = 3600 * 1000


def _norm_commitment_text(text):
    import re as _re
    t = str(text or "").lower()
    # Chat-captured promises carry their callback id: "Call back X (CB-…)".
    t = _re.sub(r"\(\s*(cb|pr)-[0-9a-z\-]+\s*\)", " ", t)
    t = _re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def _customer_key(phone, name):
    phone = normalize_phone(phone)
    if phone:
        return "p:" + phone
    return "n:" + _norm_commitment_text(name)


def _same_customer(a_phone, a_name, b_phone, b_name):
    """Same customer across entry paths: phones decide when both are
    present; otherwise a matching name counts (the form path carries a
    phone, quick capture often does not — keying on phone alone let
    the same commitment slip past the duplicate guard)."""
    pa = normalize_phone(a_phone)
    pb = normalize_phone(b_phone)
    if pa and pb:
        return pa == pb
    na = _norm_commitment_text(a_name)
    nb = _norm_commitment_text(b_name)
    return bool(na) and na == nb


def _deadlines_match(a, b):
    import time as _t
    a, b = int(a or 0), int(b or 0)
    if not a or not b:
        return a == b
    if abs(a - b) < _DEDUPE_WINDOW_MS:
        return True
    now = int(_t.time() * 1000)
    return a <= now and b <= now


# Generic callback topics carry no subject of their own: "call me back
# at 3 PM" (no topic) and guided Run 1's "…at 3:00 PM about the SUV"
# are the same commitment for the same customer at the same time, so a
# generic topic matches any topic in the duplicate guard. Two
# different specific topics (SUV pricing vs warranty) never match.
_GENERIC_CALLBACK_TOPICS = {
    "", "callback requested in chat", "callback promised by staff",
    "callback", "callback request", "call back", "follow up call",
    "followup call",
}


def _callback_topics_match(a, b):
    na, nb = _norm_commitment_text(a), _norm_commitment_text(b)
    return na == nb or na in _GENERIC_CALLBACK_TOPICS or nb in _GENERIC_CALLBACK_TOPICS


def find_open_callback(graph, customer_phone, customer_name, topic, promised_at):
    """The existing OPEN callback identical to the one about to be
    created (same customer, same topic, same deadline), or None."""
    for c in list_callbacks(graph):
        if c.get("status") == "done":
            continue
        if not _same_customer(c.get("customer_phone"),
                              c.get("customer_name"),
                              customer_phone, customer_name):
            continue
        if not _callback_topics_match(c.get("topic"), topic):
            continue
        if _deadlines_match(c.get("promised_at"), promised_at):
            return c
    return None


def find_open_promise(graph, customer_phone, customer_name, promise, deadline_at,
                      callback_id=None):
    """The existing OPEN promise identical to the one about to be
    created (same customer, same wording, same deadline), or None.
    A promise linked to a callback is identified by that callback:
    the same callback can only ever carry one tracked promise, even
    if the wording gained a topic ("…about the SUV") on a repeat ask."""
    promises = list_promises(graph)
    if callback_id:
        for p in promises:
            if p.get("status") != "done" and p.get("callback_id") == callback_id:
                return p
    text = _norm_commitment_text(promise)
    for p in promises:
        if p.get("status") == "done":
            continue
        if not _same_customer(p.get("customer_phone"),
                              p.get("customer_name"),
                              customer_phone, customer_name):
            continue
        if _norm_commitment_text(p.get("promise")) != text:
            continue
        if _deadlines_match(p.get("deadline_at"), deadline_at):
            return p
    # Cross-wording guard: the same commitment logged through a different
    # path carries different wording ("Send the price sheet" via the form
    # vs "I'll send Test Dup the price sheet tomorrow" via quick capture)
    # and used to slip past as a second copy. Same customer + same
    # deadline + strongly overlapping wording counts as the same promise.
    _stop = {"the", "a", "an", "for", "to", "i", "ll", "will", "we",
             "tomorrow", "today", "tonight", "by", "at", "on", "in",
             "please", "customer"}
    _name_tokens = set(_norm_commitment_text(customer_name or "").split())

    def _content_tokens(s):
        return {t for t in _norm_commitment_text(s).split()
                if t not in _stop and t not in _name_tokens}

    new_tokens = _content_tokens(promise)
    if len(new_tokens) >= 2:
        for p in promises:
            if p.get("status") == "done":
                continue
            if not _same_customer(p.get("customer_phone"),
                                  p.get("customer_name"),
                                  customer_phone, customer_name):
                continue
            if not _deadlines_match(p.get("deadline_at"), deadline_at):
                continue
            old_tokens = _content_tokens(p.get("promise"))
            if len(old_tokens) < 2:
                continue
            overlap = len(new_tokens & old_tokens)
            union = len(new_tokens | old_tokens)
            if union and overlap >= 2 and overlap / union >= 0.5:
                return p
    return None


def _update_callback_topic(graph, cb_id, topic):
    """Refine a generic callback topic when a repeat ask names the
    subject (the duplicate guard keeps the original record)."""
    if _is_memory(graph):
        found = graph._find("Callback", id=cb_id)
        if found:
            found[0][1]["props"]["topic"] = topic
        return
    graph.query("MATCH (c:Callback {id: $id}) SET c.topic = $topic",
                params={"id": cb_id, "topic": topic})


def add_callback_ex(graph, customer_phone, customer_name, staff, topic, promised_at,
                    force=False):
    customer_phone = normalize_phone(customer_phone)
    """(callback_id, created). created=False means an identical open
    callback already existed and was returned instead of duplicated.
    force=True is the user's explicit "log anyway" — a genuinely
    separate commitment with the same wording and time."""
    existing = None if force else find_open_callback(
        graph, customer_phone, customer_name, topic, promised_at)
    if existing:
        if (_norm_commitment_text(existing.get("topic")) in _GENERIC_CALLBACK_TOPICS
                and _norm_commitment_text(topic) not in _GENERIC_CALLBACK_TOPICS):
            _update_callback_topic(graph, existing["id"], topic)
        return existing["id"], False
    if _is_memory(graph):
        return graph.add_callback(customer_phone, customer_name, staff, topic,
                                  promised_at, force=force), True
    import time as _t
    cb_id = f"CB-{_t.time_ns() // 1000}"
    graph.query(
        """CREATE (:Callback {id: $id, customer_phone: $phone, customer_name: $name,
                              staff: $staff, topic: $topic, promised_at: $promised_at,
                              created_at: timestamp(), status: 'pending'})""",
        params={"id": cb_id, "phone": customer_phone, "name": customer_name,
                "staff": staff, "topic": topic, "promised_at": promised_at},
    )
    return cb_id, True


def add_callback(graph, customer_phone, customer_name, staff, topic, promised_at):
    cb_id, _created = add_callback_ex(graph, customer_phone, customer_name,
                                      staff, topic, promised_at)
    return cb_id


def list_callbacks(graph):
    import time as _t
    now = int(_t.time() * 1000)
    if _is_memory(graph):
        return graph.list_callbacks()
    res = graph.query(
        """MATCH (c:Callback) RETURN c.id, c.customer_phone, c.customer_name,
           c.staff, c.topic, c.promised_at, c.created_at, c.status,
           c.done_at, c.done_on_time, c.reassigned_at_ms
           ORDER BY c.promised_at""")
    out = []
    for r in res.result_set:
        p = {"id": r[0], "customer_phone": r[1], "customer_name": r[2], "staff": r[3],
             "topic": r[4], "promised_at": r[5], "created_at": r[6], "status": r[7],
             "done_at": r[8], "done_on_time": r[9],
             "reassigned_at_ms": r[10] if len(r) > 10 else None}
        if p["status"] == "pending" and (p["promised_at"] or 0) < now:
            p["overdue"] = True
            p["overdue_ms"] = now - p["promised_at"]
        else:
            p["overdue"] = False
            p["due_in_ms"] = max(0, (p["promised_at"] or 0) - now)
        out.append(p)
    return out


def complete_callback(graph, cb_id):
    if _is_memory(graph):
        return graph.complete_callback(cb_id)
    res = graph.query(
        """MATCH (c:Callback {id: $id})
           SET c.status = 'done', c.done_at = timestamp(),
               c.done_on_time = (timestamp() <= c.promised_at)
           RETURN c.id, c.done_on_time""",
        params={"id": cb_id})
    if not res.result_set:
        return None
    return {"id": res.result_set[0][0], "done_on_time": res.result_set[0][1]}


def ontime_pct(on_time, done_total, overdue_open):
    """THE on-time rate, one definition everywhere (Callback SLA,
    Promise Tracker, Pilot Report, leaderboard): kept on time divided
    by everything that came due — kept (on time + late) plus still-open
    overdue items, which are by definition not on time. Every surface
    that shows a percentage calls this with its own scope's counts, so
    two surfaces can only differ when their labeled scopes differ."""
    denom = int(done_total or 0) + int(overdue_open or 0)
    return round(100 * int(on_time or 0) / denom, 1) if denom else 100.0


def callback_stats_from(cbs):
    """Stats computed from ONE already-fetched callback list, so the count
    a surface shows always matches the rows in that same payload (the
    review found overdue counts drifting 2/1/3 between views that each
    re-fetched at a different instant)."""
    total = len(cbs)
    done = [c for c in cbs if c["status"] == "done"]
    on_time = [c for c in done if c.get("done_on_time")]
    overdue_now = [c for c in cbs if c.get("overdue")]
    return {"total": total, "done": len(done), "on_time": len(on_time),
            "compliance_pct": ontime_pct(len(on_time), len(done), len(overdue_now)),
            "overdue_now": len(overdue_now)}


def callback_stats(graph):
    return callback_stats_from(list_callbacks(graph))


PROMISE_DUE_SOON_MS = 24 * 3600 * 1000  # matches agents.DUE_SOON_MS


def promise_counts_from(promises):
    """Overdue/due-soon/ok/done counts from ONE already-fetched promise
    list — the single source every surface (badges, tracker, sweep
    summary) reads, so the overdue number can never disagree."""
    counts = {"overdue": 0, "due_soon": 0, "ok": 0, "done": 0,
              "done_on_time": 0}
    for p in promises:
        if p.get("status") == "done":
            counts["done"] += 1
            if p.get("done_on_time"):
                counts["done_on_time"] += 1
        elif p.get("overdue"):
            counts["overdue"] += 1
        elif (p.get("due_in_ms") or 0) <= PROMISE_DUE_SOON_MS:
            counts["due_soon"] += 1
        else:
            counts["ok"] += 1
    # Same single-source rate as every other surface (promises scope).
    counts["compliance_pct"] = ontime_pct(counts["done_on_time"],
                                          counts["done"], counts["overdue"])
    return counts


def add_promise_ex(graph, customer_phone, customer_name, staff, promise, deadline_at,
                   source=None, callback_id=None, force=False):
    customer_phone = normalize_phone(customer_phone)
    """(promise_id, created). created=False means an identical open
    promise already existed and was returned instead of duplicated.
    force=True is the user's explicit "log anyway"."""
    existing = None if force else find_open_promise(
        graph, customer_phone, customer_name, promise, deadline_at,
        callback_id=callback_id)
    if existing:
        return existing["id"], False
    if _is_memory(graph):
        return graph.add_promise(customer_phone, customer_name, staff, promise,
                                 deadline_at, source=source,
                                 callback_id=callback_id, force=force), True
    import time as _t
    pr_id = f"PR-{_t.time_ns() // 1000}"
    graph.query(
        """CREATE (:Promise {id: $id, customer_phone: $phone, customer_name: $name,
                             staff: $staff, promise: $promise, deadline_at: $deadline_at,
                             created_at: timestamp(), status: 'pending',
                             source: $source, callback_id: $callback_id})""",
        params={"id": pr_id, "phone": customer_phone, "name": customer_name,
                "staff": staff, "promise": promise, "deadline_at": deadline_at,
                "source": source or "", "callback_id": callback_id or ""},
    )
    return pr_id, True


def add_promise(graph, customer_phone, customer_name, staff, promise, deadline_at,
                source=None, callback_id=None):
    pr_id, _created = add_promise_ex(graph, customer_phone, customer_name,
                                     staff, promise, deadline_at,
                                     source=source, callback_id=callback_id)
    return pr_id


def list_promises(graph):
    import time as _t
    now = int(_t.time() * 1000)
    if _is_memory(graph):
        return graph.list_promises()
    res = graph.query(
        """MATCH (p:Promise) RETURN p.id, p.customer_phone, p.customer_name,
           p.staff, p.promise, p.deadline_at, p.created_at, p.status,
           p.source, p.callback_id, p.done_at, p.reassigned_at_ms
           ORDER BY p.deadline_at""")
    out = []
    for r in res.result_set:
        p = {"id": r[0], "customer_phone": r[1], "customer_name": r[2], "staff": r[3],
             "promise": r[4], "deadline_at": r[5], "created_at": r[6], "status": r[7],
             "source": r[8], "callback_id": r[9], "done_at": r[10],
             "reassigned_at_ms": r[11] if len(r) > 11 else None}
        p["done_on_time"] = bool(p["status"] == "done" and p["done_at"]
                                 and p["done_at"] <= (p["deadline_at"] or 0))
        if p["status"] == "pending" and (p["deadline_at"] or 0) < now:
            p["overdue"] = True
            p["overdue_ms"] = now - p["deadline_at"]
        else:
            p["overdue"] = False
            p["due_in_ms"] = max(0, (p["deadline_at"] or 0) - now)
        out.append(p)
    return out


def complete_promise(graph, pr_id):
    if _is_memory(graph):
        return graph.complete_promise(pr_id)
    res = graph.query(
        """MATCH (p:Promise {id: $id})
           SET p.status = 'done', p.done_at = timestamp()
           RETURN p.id""",
        params={"id": pr_id})
    return {"id": res.result_set[0][0]} if res.result_set else None


def list_tickets(graph):
    if _is_memory(graph):
        return graph.list_tickets()
    res = graph.query(
        """MATCH (c:Customer)-[:REPORTED]->(t:Ticket)
           RETURN t.id, t.issue, t.status, t.priority, t.stage,
                  c.name, c.phone ORDER BY t.created DESC""")
    return [{"id": r[0], "issue": r[1], "status": r[2], "priority": r[3],
             "stage": r[4] or "received", "customer_name": r[5],
             "customer_phone": r[6]} for r in res.result_set]


def advance_ticket(graph, ticket_id):
    """Move a ticket to the next service stage; returns stage + customer message."""
    if _is_memory(graph):
        return graph.advance_ticket(ticket_id)
    # Cypher path: read current, compute next in Python, write back
    res = graph.query(
        """MATCH (c:Customer)-[:REPORTED]->(t:Ticket {id: $id})
           RETURN t.stage, t.issue, c.name""",
        params={"id": ticket_id})
    if not res.result_set:
        return None
    cur, issue, name = res.result_set[0]
    cur = cur or "received"
    try:
        idx = TICKET_STAGES.index(cur)
    except ValueError:
        idx = 0
    nxt = TICKET_STAGES[min(idx + 1, len(TICKET_STAGES) - 1)]
    new_status = "resolved" if nxt == "ready" else "open"
    graph.query(
        "MATCH (t:Ticket {id: $id}) SET t.stage = $stage, t.status = $status",
        params={"id": ticket_id, "stage": nxt, "status": new_status})
    msg = STAGE_MESSAGES[nxt].format(name=name or "there", issue=issue or "", id=ticket_id)
    return {"id": ticket_id, "stage": nxt, "stages": TICKET_STAGES,
            "customer_message": msg}


# ---------------------------------------------------------------------------
# Neighborhood graph / Smart Match / Staff leaderboard (advisor features)
# ---------------------------------------------------------------------------

def neighborhood(graph, phone):
    phone = normalize_phone(phone)
    """Customer-centered subgraph -> {nodes, edges} for vis.js."""
    if _is_memory(graph):
        return graph.neighborhood(phone)
    cust = find_customer_by_phone(graph, phone)
    if not cust:
        return {"nodes": [], "edges": [], "error": "customer not found"}
    nodes, edges, seen = [], [], set()

    def add_node(key, group, label, title):
        if key not in seen:
            seen.add(key)
            nodes.append({"id": key, "group": group, "label": label, "title": title})

    def add_edge(frm, to, label):
        edges.append({"from": frm, "to": to, "label": label})

    c_key = f"c:{phone}"
    add_node(c_key, "customer", cust["name"] or phone,
             f"Customer: {cust['name']}<br>Phone: {phone}<br>"
             f"Budget: ${(cust.get('budget') or 0):,}<br>Customer type: {_segment_label(cust.get('segment'))}")
    res = graph.query(
        """MATCH (c:Customer {phone: $phone})-[r]->(n)
           RETURN labels(n)[0], n, type(r)""",
        params={"phone": phone})

    def _props(node):
        # falkordb-py returns Node objects; be liberal in what we accept
        if hasattr(node, "properties"):
            return dict(node.properties)
        if isinstance(node, dict):
            return dict(node)
        try:
            return dict(node)
        except Exception:
            return {}

    for r in res.result_set:
        label, props, rtype = r[0], _props(r[1]), r[2]
        key = None
        if label == "Vehicle":
            key = f"v:{props.get('stock_no')}"
            add_node(key, "vehicle", f"{props.get('make')} {props.get('model')}",
                     f"{props.get('year')} {props.get('make')} {props.get('model')}<br>"
                     f"${(props.get('price') or 0):,} · {(props.get('mileage') or 0):,} miles · "
                     f"{props.get('title_status') or ''} title · {props.get('colour')} · {props.get('body_type')}")
        elif label == "Ticket":
            key = f"t:{props.get('id')}"
            add_node(key, "ticket", f"🎫 {props.get('id')}",
                     f"Service ticket {props.get('id')}: {props.get('issue')}<br>Status: {_plain_words(props.get('status'))}")
        elif label == "Conversation":
            key = f"cv:{props.get('timestamp')}"
            add_node(key, "conversation", f"💬 {str(props.get('summary') or '')[:28]}",
                     f"Chat: {props.get('summary')}<br>Topic: {_convo_topic(props.get('intent'))}")
        if key:
            add_edge(c_key, key, rtype)
    # callbacks + promises linked by phone
    for lbl, keypre, group, icon in (("Callback", "cb", "callback", "📞"),
                                     ("Promise", "pr", "promise", "🤝")):
        res2 = graph.query(
            f"""MATCH (x:{lbl}) WHERE x.customer_phone = $phone
                RETURN x.id, x.topic, x.promise, x.staff, x.status""",
            params={"phone": phone})
        for r in res2.result_set:
            key = f"{keypre}:{r[0]}"
            txt = r[1] or r[2] or ""
            add_node(key, group, f"{icon} {str(txt)[:24]}",
                     f"{lbl}: {txt}<br>Staff: {r[3]} · Status: {_plain_words(r[4])}")
            add_edge(c_key, key, "OWES" if lbl == "Callback" else "PROMISED")
    return {"nodes": nodes, "edges": edges,
            "customer": {"name": cust["name"], "phone": phone}}


def list_vehicles(graph):
    if _is_memory(graph):
        return graph.list_vehicles()
    res = graph.query(
        """MATCH (v:Vehicle) RETURN v.stock_no, v.make, v.model, v.year,
           v.price, v.colour, v.body_type, v.status, v.mileage, v.title_status
           ORDER BY v.stock_no""")
    return [{"stock_no": r[0], "make": r[1], "model": r[2], "year": r[3],
             "price": r[4], "colour": r[5], "body_type": r[6], "status": r[7],
             "mileage": r[8], "title_status": r[9]}
            for r in res.result_set]


def add_vehicle(graph, stock_no, make, model, year, price, colour, body_type,
                status="available", mileage=None, title_status=None):
    if _is_memory(graph):
        return graph.add_vehicle(stock_no, make, model, year, price,
                                 colour, body_type, status,
                                 mileage=mileage, title_status=title_status)
    graph.query(
        """CREATE (:Vehicle {stock_no: $stock_no, make: $make, model: $model,
                             year: $year, price: $price, colour: $colour,
                             body_type: $body_type, status: $status,
                             mileage: $mileage, title_status: $title_status})""",
        params={"stock_no": stock_no, "make": make, "model": model, "year": year,
                "price": price, "colour": colour, "body_type": body_type,
                "status": status, "mileage": int(mileage or 0),
                "title_status": (title_status or "clean").lower()})
    return stock_no


def smart_match(graph, stock_no):
    """Rank customers for a vehicle. Cypher path mirrors memory logic."""
    if _is_memory(graph):
        return graph.smart_match(stock_no)
    vehs = [v for v in list_vehicles(graph) if v["stock_no"] == stock_no]
    if not vehs:
        return {"vehicle": None, "matches": [], "error": "vehicle not found"}
    veh = vehs[0]
    price, v_body = veh.get("price") or 0, (veh.get("body_type") or "").lower()
    v_make = (veh.get("make") or "").lower()
    res = graph.query(
        """MATCH (c:Customer)
           OPTIONAL MATCH (c)-[r:INTERESTED_IN|VIEWED]->(v:Vehicle)
           OPTIONAL MATCH (c)-[:OWNS]->(owned:Vehicle {stock_no: $stock_no})
           OPTIONAL MATCH (c)-[:HAD]->(conv:Conversation)
           RETURN c.name, c.phone, c.budget, c.segment,
                  collect(DISTINCT {rel: type(r), body: v.body_type, make: v.make}) AS iv,
                  count(DISTINCT owned) AS owns,
                  count(DISTINCT conv) AS convs""",
        params={"stock_no": stock_no})
    matches = []
    for r in res.result_set:
        name, phone, budget, segment, iv, owns, convs = r[0], r[1], r[2] or 0, r[3], r[4] or [], r[5] or 0, r[6] or 0
        if owns:
            continue
        if not budget:
            b_score, b_reason = 0, "budget not stated yet"
        elif price <= budget:
            b_score, b_reason = 40, f"within budget (${budget:,})"
        elif price <= budget * 1.15:
            b_score, b_reason = 20, f"slightly over budget (${budget:,})"
        else:
            b_score, b_reason = 0, f"over budget (${budget:,})"
        i_score, i_reasons = 0, []
        for item in iv:
            if not item.get("rel"):
                continue
            if (item.get("body") or "").lower() == v_body and v_body:
                i_score = max(i_score, 25 if item["rel"] == "INTERESTED_IN" else 20)
                rel_word = "interested in" if item["rel"] == "INTERESTED_IN" else "viewed"
                i_reasons.append(f"{rel_word} a {v_body} before")
            if (item.get("make") or "").lower() == v_make and v_make:
                i_score = max(i_score, 15 if item["rel"] == "INTERESTED_IN" else 12)
                rel_word = "interested in" if item["rel"] == "INTERESTED_IN" else "viewed"
                i_reasons.append(f"{rel_word} {veh.get('make')} before")
        e_score = 20 if convs else 0
        total = b_score + i_score + e_score
        if total <= 0:
            continue
        matches.append({"name": name, "phone": phone, "budget": budget,
                        "segment": segment, "score": total,
                        "reasons": list(dict.fromkeys(
                            [b_reason] + i_reasons +
                            [f"{convs} past conversation(s)" if convs else "no prior conversations"]))})
    matches.sort(key=lambda m: m["score"], reverse=True)
    return {"vehicle": veh, "matches": matches[:8]}


def staff_leaderboard(graph):
    if _is_memory(graph):
        return graph.staff_leaderboard()
    import time as _t
    now = int(_t.time() * 1000)
    res = graph.query("MATCH (s:Staff) RETURN s.name, s.role")
    staff = {r[0]: {"name": r[0], "role": r[1], "cb_total": 0, "cb_done": 0,
                    "cb_on_time": 0, "cb_overdue": 0, "pr_total": 0,
                    "pr_kept": 0, "pr_overdue": 0}
             for r in res.result_set}
    res = graph.query("MATCH (c:Callback) RETURN c.staff, c.status, c.done_on_time, c.promised_at")
    for r in res.result_set:
        s = staff.setdefault(r[0], {"name": r[0], "role": "", "cb_total": 0, "cb_done": 0,
                                    "cb_on_time": 0, "cb_overdue": 0, "pr_total": 0,
                                    "pr_kept": 0, "pr_overdue": 0})
        s["cb_total"] += 1
        if r[1] == "done":
            s["cb_done"] += 1
            if r[2]:
                s["cb_on_time"] += 1
        elif (r[3] or 0) < now:
            s["cb_overdue"] += 1
    res = graph.query("MATCH (p:Promise) RETURN p.staff, p.status, p.deadline_at")
    for r in res.result_set:
        s = staff.setdefault(r[0], {"name": r[0], "role": "", "cb_total": 0, "cb_done": 0,
                                    "cb_on_time": 0, "cb_overdue": 0, "pr_total": 0,
                                    "pr_kept": 0, "pr_overdue": 0})
        s["pr_total"] += 1
        if r[1] == "done":
            s["pr_kept"] += 1
        elif (r[2] or 0) < now:
            s["pr_overdue"] += 1
    board = list(staff.values())
    for s in board:
        s["score"] = s["cb_on_time"] * 10 + s["pr_kept"] * 10 + s["cb_done"] * 2
        # Same on-time definition as every other surface.
        _den = s["cb_done"] + s.get("cb_overdue", 0)
        s["cb_due"] = _den  # callbacks that came due: done + still-overdue
        s["cb_compliance"] = (ontime_pct(s["cb_on_time"], s["cb_done"],
                                         s.get("cb_overdue", 0))
                              if _den else None)
    board.sort(key=lambda s: s["score"], reverse=True)
    return {"leaderboard": board}


# ---------------------------------------------------------------------------
# Trade-in valuation / Finance pre-check (pure calculation, no graph needed)
# ---------------------------------------------------------------------------

TRADEIN_BASE_PRICES = {
    # (make, model) -> approx new price USD (fictional demo reference values)
    ("toyota", "corolla"): 24000,
    ("honda", "civic"): 27000,
    ("kia", "sportage"): 29000,
    ("suzuki", "swift"): 19000,
    ("toyota", "fortuner"): 48000,
    ("honda", "city"): 21000,
    ("hyundai", "tucson"): 28000,
    ("toyota", "yaris"): 20000,
    ("toyota", "rav4"): 31000,
    ("honda", "cr-v"): 32000,
    ("ford", "f-150"): 45000,
    ("jeep", "wrangler"): 38000,
    ("nissan", "rogue"): 29000,
    ("chevrolet", "equinox"): 28000,
}
MAKE_MULTIPLIER = {"toyota": 1.10, "honda": 1.05, "kia": 0.95,
                   "hyundai": 0.95, "suzuki": 0.80, "ford": 1.00,
                   "jeep": 1.05, "nissan": 0.90, "chevrolet": 0.92}
CONDITION_MULT = {"excellent": 1.00, "good": 0.92, "fair": 0.80, "poor": 0.62}


def valuate_tradein(make, model, year, mileage_miles, condition="good"):
    """Transparent trade-in estimate (USD, miles). Returns low/mid/high + breakdown."""
    import time as _t
    mk, md = (make or "").strip().lower(), (model or "").strip().lower()
    if not mk or not md:
        return {"error": "Please enter the make and model of your car "
                          "so we can value it."}
    import time as _t2
    _cur = _t2.gmtime().tm_year
    try:
        _yr = int(year)
    except (TypeError, ValueError):
        return {"error": "Please enter a valid year for your car."}
    if _yr < 1950 or _yr > _cur + 1:
        return {"error": f"Please enter a year between 1950 and {_cur + 1}."}
    try:
        _miles = int(mileage_miles or 0)
    except (TypeError, ValueError):
        return {"error": "Please enter the mileage as a number."}
    if _miles < 0:
        return {"error": "Mileage cannot be negative."}
    cond = (condition or "good").strip().lower()
    if cond not in CONDITION_MULT:
        cond = "good"
    base = TRADEIN_BASE_PRICES.get((mk, md))
    if base is None:
        base = 26000 * MAKE_MULTIPLIER.get(mk, 0.90)
        base_note = f"estimated base for {make} {model} (not in reference table)"
    else:
        base_note = f"reference new price for {make} {model}"
    cur_year = _t.gmtime().tm_year
    age = max(0, cur_year - int(year or cur_year))
    dep_factor = 0.88 ** age
    expected_miles = age * 12000
    mileage_miles = max(0, int(mileage_miles or 0))
    # Low mileage bonus / high mileage penalty, clamped
    mileage_factor = max(0.70, min(1.10, 1.0 - (mileage_miles - expected_miles) / 250000))
    cond_factor = CONDITION_MULT[cond]
    mid = base * dep_factor * mileage_factor * cond_factor
    steps = [
        f"Base ({base_note}): ${base:,.0f}",
        f"Age depreciation: {age} yr × 12%/yr → factor {dep_factor:.3f}",
        f"Mileage adjustment: {mileage_miles:,} miles vs expected {expected_miles:,} miles → factor {mileage_factor:.3f}",
        f"Condition '{cond}' → factor {cond_factor:.2f}",
        f"Estimate = ${base:,.0f} × {dep_factor:.3f} × {mileage_factor:.3f} × {cond_factor:.2f}",
    ]
    return {
        "make": make, "model": model, "year": year,
        "mileage_miles": mileage_miles, "mileage_km": mileage_miles,
        "condition": cond,
        "low": round(mid * 0.92), "mid": round(mid), "high": round(mid * 1.08),
        "breakdown": steps,
        "note": "Fictional demo estimate — final offer needs physical inspection.",
    }


def finance_quote(price, down_payment, months, annual_rate_pct=8.9):
    """Monthly payment quote via standard reducing-balance formula (USD)."""
    price = float(price or 0)
    down = min(float(down_payment or 0), price)
    n = max(1, int(months or 12))
    principal = price - down
    r = (float(annual_rate_pct) or 0) / 100 / 12
    if r <= 0:
        emi = principal / n
    else:
        emi = principal * r * (1 + r) ** n / ((1 + r) ** n - 1)
    total = emi * n
    interest = total - principal
    first_interest = principal * r
    return {
        "price": round(price), "down_payment": round(down),
        "financed": round(principal), "months": n,
        "annual_rate_pct": annual_rate_pct,
        "emi": round(emi), "total_payable": round(total + down),
        "total_interest": round(interest),
        "first_month": {"interest": round(first_interest),
                        "principal": round(emi - first_interest)},
        "last_month_approx": {"emi": round(emi)},
        "note": "Demo quote at 8.9% APR, reducing balance — actual lender terms may differ.",
    }


# ---------------------------------------------------------------------------
# Test-drive bookings
# ---------------------------------------------------------------------------

TESTDRIVE_SLOTS = ["10:00 AM", "11:30 AM", "1:00 PM", "2:30 PM", "4:00 PM", "5:30 PM"]


def book_testdrive(graph, customer_phone, customer_name, stock_no, date, time_slot):
    customer_phone = normalize_phone(customer_phone)
    if _is_memory(graph):
        return graph.book_testdrive(customer_phone, customer_name, stock_no,
                                    date, time_slot)
    import time as _t
    if time_slot not in TESTDRIVE_SLOTS:
        return {"ok": False, "error": f"invalid slot (choose from {TESTDRIVE_SLOTS})"}
    veh = graph.query("MATCH (v:Vehicle {stock_no: $s}) RETURN v.stock_no",
                      params={"s": stock_no})
    if not veh.result_set:
        return {"ok": False, "error": "vehicle not found"}
    clash = graph.query(
        """MATCH (t:TestDrive {stock_no: $s, date: $d, time_slot: $slot})
           WHERE t.status = 'booked' RETURN t.id LIMIT 1""",
        params={"s": stock_no, "d": date, "slot": time_slot})
    if clash.result_set:
        return {"ok": False, "error": "slot already booked for this vehicle"}
    td_id = f"TD-{int(_t.time() * 1000)}"
    graph.query(
        """MERGE (c:Customer {phone: $phone})
           ON CREATE SET c.name = $name, c.segment = 'new'
           CREATE (t:TestDrive {id: $id, customer_phone: $phone, customer_name: $name,
                                stock_no: $s, date: $d, time_slot: $slot,
                                status: 'booked', created_at: timestamp()})
           CREATE (c)-[:BOOKED]->(t)""",
        params={"id": td_id, "phone": customer_phone, "name": customer_name,
                "s": stock_no, "d": date, "slot": time_slot})
    return {"ok": True, "id": td_id}


def list_testdrives(graph):
    if _is_memory(graph):
        return graph.list_testdrives()
    res = graph.query(
        """MATCH (t:TestDrive)
           OPTIONAL MATCH (v:Vehicle {stock_no: t.stock_no})
           RETURN t.id, t.customer_phone, t.customer_name, t.stock_no,
                  v.make, v.model, v.year, t.date, t.time_slot, t.status
           ORDER BY t.date, t.time_slot""")
    return [{"id": r[0], "customer_phone": r[1], "customer_name": r[2],
             "stock_no": r[3], "make": r[4], "model": r[5], "year": r[6],
             "date": r[7], "time_slot": r[8], "status": r[9]}
            for r in res.result_set]


# ---------------------------------------------------------------------------
# Service reminders
# ---------------------------------------------------------------------------

SERVICE_INTERVAL_DAYS = 180


def service_due(graph):
    """Vehicles due/overdue for service, most urgent first."""
    import time as _t
    now_ms = int(_t.time() * 1000)
    day = 24 * 3600 * 1000
    if _is_memory(graph):
        return graph.service_due()
    res = graph.query(
        """MATCH (v:Vehicle)
           OPTIONAL MATCH (c:Customer)-[:OWNS]->(v)
           RETURN v.stock_no, v.make, v.model, v.year, v.status,
                  v.last_service_date, v.service_interval_miles,
                  c.name, c.phone""")
    out = []
    for r in res.result_set:
        last = r[5] or 0
        due_at = last + SERVICE_INTERVAL_DAYS * day if last else 0
        days_left = (due_at - now_ms) / day if due_at else 0
        out.append({
            "stock_no": r[0], "make": r[1], "model": r[2], "year": r[3],
            "status": r[4], "last_service_date": last,
            "service_interval_miles": r[6] or 5000,
            "owner_name": r[7], "owner_phone": r[8],
            "days_overdue": round(-days_left) if days_left < 0 else 0,
            "due_in_days": round(days_left) if days_left >= 0 else 0,
            "urgency": "overdue" if days_left < 0 else
                       "due_soon" if days_left <= 30 else "ok",
        })
    out.sort(key=lambda v: (0 if v["urgency"] == "overdue" else
                            1 if v["urgency"] == "due_soon" else 2,
                            -v["days_overdue"]))
    return {"reminders": out, "interval_days": SERVICE_INTERVAL_DAYS}


# ---------------------------------------------------------------------------
# "Brain remembers" — full customer memory card
# ---------------------------------------------------------------------------

def customer_memory(graph, phone):
    phone = normalize_phone(phone)
    """Everything the brain knows about a customer, in one card."""
    cust = find_customer_by_phone(graph, phone)
    if not cust:
        return {"error": "customer not found", "phone": phone}
    hist = customer_history(graph, phone)
    promises = [p for p in list_promises(graph)
                if normalize_phone(p.get("customer_phone")) == phone and p.get("status") == "pending"]
    callbacks = [c for c in list_callbacks(graph)
                 if normalize_phone(c.get("customer_phone")) == phone and c.get("status") == "pending"]
    if _is_memory(graph):
        veh = graph.customer_vehicles(phone)
    else:
        res = graph.query(
            """MATCH (c:Customer {phone: $phone})-[r:INTERESTED_IN|VIEWED|OWNS]->(v:Vehicle)
               RETURN type(r), v.stock_no, v.make, v.model, v.year, v.price,
                      v.colour, v.body_type, v.mileage, v.title_status""",
            params={"phone": phone})
        veh = {"interested_in": [], "viewed": [], "owns": []}
        for r in res.result_set:
            entry = {"stock_no": r[1], "make": r[2], "model": r[3], "year": r[4],
                     "price": r[5], "colour": r[6], "body_type": r[7],
                     "mileage": r[8], "title_status": r[9]}
            key = {"INTERESTED_IN": "interested_in", "VIEWED": "viewed",
                   "OWNS": "owns"}.get(r[0])
            if key:
                veh[key].append(entry)
    # inferred preferences
    bodies, makes = {}, {}
    for bucket in ("interested_in", "viewed"):
        for v in veh.get(bucket, []):
            b, m = (v.get("body_type") or "").lower(), (v.get("make") or "").lower()
            if b:
                bodies[b] = bodies.get(b, 0) + 1
            if m:
                makes[m] = makes.get(m, 0) + 1
    inferred = {
        "preferred_body_types": sorted(bodies, key=bodies.get, reverse=True)[:3],
        "preferred_makes": sorted(makes, key=makes.get, reverse=True)[:3],
        # Stated preferences (what the customer actually asked for) —
        # Customer Notes shows these, never an empty Preferences box
        # after the customer stated budget/colour/transmission.
        "stated_budget": cust.get("budget"),
        "stated_colour": cust.get("pref_colour"),
        "stated_body_type": cust.get("pref_body_type"),
        "stated_transmission": cust.get("pref_transmission"),
    }
    return {
        "customer": cust,
        "vehicles": veh,
        "tickets": hist["tickets"],
        "conversations": hist["conversations"],
        "pending_promises": promises,
        "pending_callbacks": callbacks,
        "inferred_preferences": inferred,
        "memory_note": "Every chat is saved to this customer's notes, so the next visit starts with context.",
    }


# ---------------------------------------------------------------------------
# Alert log — audit trail for SLA escalations (Alert nodes, both modes)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Workspace approval settings — named manager + named backup approver
#
# Operator rule (DealerRefresh feedback, Dec 2026): the backup approver is
# a desk person who is NOT in the deal (used car manager / closer), named
# at the start of the shift so nobody has to decide at 5:45 PM. The
# manager gets a short approval window — 15 minutes for a same-day
# promise, 30 for a next-day one — then the pending recovery draft moves
# to the named backup. Whoever touches the draft claims it by name, so
# the customer is never double-texted. After hours is a workspace choice:
# hold for the morning's first owner (default) or let the backup approve
# that night.
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "manager_name": "",
    "backup_approver": "",
    "after_hours_rule": "morning_owner",  # | "backup_approves"
    "after_hours_start": 20,              # local hour, workspace timezone
    # Morning Board (TroyD/Alex, 29 Dec 2026): the opening manager /
    # internet-side opener owns the morning list — not the desk manager.
    "morning_owner": "",
    "service_rings_from": "07:30",        # service phones start ringing
    "list_ready_by": "08:30",             # morning list done by
    "doors_open": "09:00",                # doors open
    "sweep_time": "10:00",                # untouched-at-10 sweep
}

_TIME_SETTINGS = ("service_rings_from", "list_ready_by", "doors_open",
                  "sweep_time")


def _clean_hhmm(value, default):
    try:
        h, m = str(value).strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f"{h:02d}:{m:02d}"
    except Exception:
        pass
    return default

APPROVAL_WINDOW_SAME_DAY_MIN = 15
APPROVAL_WINDOW_NEXT_DAY_MIN = 30
MORNING_OWNER_HOUR = 8


def get_workspace_settings(graph):
    """The workspace's approval settings (defaults when never set)."""
    out = dict(DEFAULT_SETTINGS)
    try:
        if _is_memory(graph):
            found = graph._find("WorkspaceSettings", id="settings")
            if found:
                out.update({k: v for k, v in found[0][1]["props"].items()
                            if k in DEFAULT_SETTINGS})
        else:
            res = graph.query(
                "MATCH (s:WorkspaceSettings {id: 'settings'}) "
                "RETURN s.manager_name, s.backup_approver, "
                "s.after_hours_rule, s.after_hours_start, "
                "s.morning_owner, s.service_rings_from, s.list_ready_by, "
                "s.doors_open, s.sweep_time")
            if res.result_set:
                r = res.result_set[0]
                out.update({"manager_name": r[0] or "",
                            "backup_approver": r[1] or "",
                            "after_hours_rule": r[2] or "morning_owner",
                            "after_hours_start": r[3] if r[3] is not None else 20,
                            "morning_owner": r[4] or "",
                            "service_rings_from": r[5] or "07:30",
                            "list_ready_by": r[6] or "08:30",
                            "doors_open": r[7] or "09:00",
                            "sweep_time": r[8] or "10:00"})
    except Exception:
        pass
    if out.get("after_hours_rule") not in ("morning_owner", "backup_approves"):
        out["after_hours_rule"] = "morning_owner"
    try:
        out["after_hours_start"] = max(0, min(23, int(out["after_hours_start"])))
    except Exception:
        out["after_hours_start"] = 20
    out["morning_owner"] = str(out.get("morning_owner") or "").strip()
    for k in _TIME_SETTINGS:
        out[k] = _clean_hhmm(out.get(k), DEFAULT_SETTINGS[k])
    return out


def set_workspace_settings(graph, fields):
    """Save whitelisted approval settings. Returns the full settings."""
    clean = {}
    for k, v in (fields or {}).items():
        if k not in DEFAULT_SETTINGS:
            continue
        if k in ("manager_name", "backup_approver", "morning_owner"):
            clean[k] = str(v or "").strip()[:80]
        elif k == "after_hours_rule":
            clean[k] = v if v in ("morning_owner", "backup_approves") \
                else "morning_owner"
        elif k == "after_hours_start":
            try:
                clean[k] = max(0, min(23, int(v)))
            except Exception:
                clean[k] = 20
        elif k in _TIME_SETTINGS:
            clean[k] = _clean_hhmm(v, DEFAULT_SETTINGS[k])
    merged = {**get_workspace_settings(graph), **clean}
    if _is_memory(graph):
        found = graph._find("WorkspaceSettings", id="settings")
        if found:
            found[0][1]["props"].update(merged)
        else:
            graph._add_node("WorkspaceSettings", {"id": "settings", **merged})
    else:
        graph.query(
            """MERGE (s:WorkspaceSettings {id: 'settings'})
               SET s.manager_name = $manager_name,
                   s.backup_approver = $backup_approver,
                   s.after_hours_rule = $after_hours_rule,
                   s.after_hours_start = $after_hours_start,
                   s.morning_owner = $morning_owner,
                   s.service_rings_from = $service_rings_from,
                   s.list_ready_by = $list_ready_by,
                   s.doors_open = $doors_open,
                   s.sweep_time = $sweep_time""",
            params=merged)
    return merged


def morning_board(graph, tz, at_hhmm=None):
    """The Morning Board (TroyD/Alex whiteboard, 29 Dec 2026).

    One shared board for the whole floor: a column per person, every
    open promise/callback as a card carrying customer, promise,
    promised time and the responsible name — no card without both.
    The list is ready before doors (list_ready_by, default 08:30 for
    a 09:00 open; service rings from 07:30) with the first three
    calls on top. Anything still open and already due at the sweep
    time (default 10:00) lands in the red "Untouched at 10 — needs
    a name" strip: visibly named, never silently auto-escalated —
    a person reassigns it. Computed on read from the workspace
    clock (no cron); `at_hhmm` previews the board at a given local
    time today, labelled preview by the caller.
    """
    from app import timeutil
    settings = get_workspace_settings(graph)
    now = timeutil.now_in(tz)
    preview = False
    if at_hhmm:
        hhmm = _clean_hhmm(at_hhmm, "")
        if hhmm:
            h, m = (int(x) for x in hhmm.split(":"))
            now = now.replace(hour=h, minute=m, second=0, microsecond=0)
            preview = True
    now_ms = timeutil.to_ms(now)
    sweep_h, sweep_m = (int(x) for x in settings["sweep_time"].split(":"))
    sweep_ms = timeutil.to_ms(now.replace(hour=sweep_h, minute=sweep_m,
                                          second=0, microsecond=0))
    today = now.date()

    callbacks = list_callbacks(graph)
    cb_ids = {c.get("id") for c in callbacks}
    cards = []

    def add(kind, row, text, due_ms):
        due_ms = int(due_ms or 0)
        owner = (row.get("staff") or "").strip() or "Unassigned"
        done = row.get("status") == "done"
        if done:
            chip = "Done"
        elif due_ms and due_ms < now_ms:
            chip = "Overdue"
        elif due_ms and timeutil.from_ms(due_ms, tz).date() <= today:
            chip = "Due this morning"
        else:
            chip = "Due later"
        # Alex, 29 Dec late: board shows current state, log shows
        # history. A moved card carries "Reassigned HH:MM" beside the
        # new owner — never the original name; that stays in the
        # Alert Log behind the board.
        reassigned_at = int(row.get("reassigned_at_ms") or 0)
        reassigned_label = ""
        if reassigned_at:
            when = timeutil.from_ms(reassigned_at, tz)
            if when.date() == today:
                reassigned_label = when.strftime("%H:%M")
        cards.append({
            "kind": kind, "id": row.get("id"),
            "customer_name": row.get("customer_name") or "",
            "customer_phone": row.get("customer_phone") or "",
            "text": text or "", "owner": owner,
            "due_ms": due_ms,
            "due_label": timeutil.fmt_ms(due_ms, tz) if due_ms else "",
            "status": row.get("status") or "pending", "chip": chip,
            "reassigned_label": reassigned_label,
            "untouched": bool(not done and now_ms >= sweep_ms
                              and due_ms and due_ms <= sweep_ms),
        })

    for c in callbacks:
        if c.get("status") == "done":
            done_at = int(c.get("done_at") or 0)
            if not done_at or timeutil.from_ms(done_at, tz).date() != today:
                continue
        add("callback", c, c.get("topic"), c.get("promised_at"))
    for p in list_promises(graph):
        # A promise linked to a callback is the same commitment —
        # one card, not two.
        if p.get("callback_id") and p["callback_id"] in cb_ids:
            continue
        if p.get("status") == "done":
            done_at = int(p.get("done_at") or 0)
            if not done_at or timeutil.from_ms(done_at, tz).date() != today:
                continue
        add("promise", p, p.get("promise"), p.get("deadline_at"))

    cards.sort(key=lambda c: (c["status"] == "done", c["due_ms"] or 0))
    open_cards = [c for c in cards if c["status"] != "done"]
    columns = {}
    for c in cards:
        columns.setdefault(c["owner"], []).append(c)
    staff = [s["name"] for s in list_staff(graph) if s.get("name")]
    for name in staff:
        columns.setdefault(name, [])
    return {
        "ok": True, "preview": preview,
        "board_time": now.strftime("%H:%M"),
        "timezone": str(tz), "settings": settings,
        "morning_owner": settings["morning_owner"],
        "first_three": open_cards[:3],
        "untouched": [c for c in open_cards if c["untouched"]],
        "columns": [{"owner": name, "cards": columns[name]}
                    for name in sorted(columns)],
        "staff": staff,
        "counts": {"open": len(open_cards),
                   "overdue": sum(1 for c in open_cards
                                  if c["chip"] == "Overdue"),
                   "overdue_promises": sum(
                       1 for c in open_cards
                       if c["chip"] == "Overdue" and c["kind"] == "promise"),
                   "overdue_callbacks": sum(
                       1 for c in open_cards
                       if c["chip"] == "Overdue" and c["kind"] == "callback"),
                   "untouched": sum(1 for c in open_cards if c["untouched"])},
    }


def morning_reassign(graph, kind, item_id, to_name, by_name):
    """Morning owner moves a card to a named person. Recorded in the
    Alert Log; an empty name is refused — untouched-at-10 is a people
    problem, so the fix always carries a name."""
    to_name = (to_name or "").strip()
    by_name = (by_name or "").strip()
    if not to_name:
        return None, "a name is required — pick who owns this now"
    if kind not in ("promise", "callback"):
        return None, "unknown card kind"
    label = "Promise" if kind == "promise" else "Callback"
    import time as _t
    reassigned_at_ms = int(_t.time() * 1000)
    if _is_memory(graph):
        found = graph._find(label, id=item_id)
        if not found:
            return None, "card not found"
        props = found[0][1]["props"]
        was = (props.get("staff") or "").strip() or "Unassigned"
        props["staff"] = to_name
        props["reassigned_at_ms"] = reassigned_at_ms
        row = dict(props)
    else:
        res = graph.query(
            f"MATCH (n:{label} {{id: $id}}) RETURN n.staff, "
            "n.customer_name, n.customer_phone",
            params={"id": item_id})
        if not res.result_set:
            return None, "card not found"
        was = (res.result_set[0][0] or "").strip() or "Unassigned"
        row = {"customer_name": res.result_set[0][1],
               "customer_phone": res.result_set[0][2]}
        graph.query(
            f"MATCH (n:{label} {{id: $id}}) SET n.staff = $staff, "
            "n.reassigned_at_ms = $reassigned_at_ms",
            params={"id": item_id, "staff": to_name,
                    "reassigned_at_ms": reassigned_at_ms})
    record_alert(
        graph, "morning_reassigned", item_id,
        row.get("customer_name") or "", row.get("customer_phone") or "",
        to_name,
        f"Morning Board: moved from {was} to {to_name}"
        + (f" by {by_name}" if by_name else ""),
        "reassigned", 0,
        f"{was} → {to_name}")
    return {"kind": kind, "id": item_id, "owner": to_name, "was": was}, None


def approval_window_min(created_ms, deadline_ms, tz):
    """Manager approval window for a recovery draft: 15 minutes when the
    promise was a same-day commitment, 30 when it was made for a later
    day (operator rule: same-evening 15, next-day 30)."""
    from app import timeutil
    try:
        created = timeutil.from_ms(int(created_ms or 0), tz)
        deadline = timeutil.from_ms(int(deadline_ms or 0), tz)
        if deadline.date() > created.date():
            return APPROVAL_WINDOW_NEXT_DAY_MIN
    except Exception:
        pass
    return APPROVAL_WINDOW_SAME_DAY_MIN


def _is_after_hours(now_dt, settings):
    start = int(settings.get("after_hours_start", 20))
    return now_dt.hour >= start or now_dt.hour < MORNING_OWNER_HOUR


def _next_morning_ms(now_dt, tz):
    """Next 8:00 AM local (today's if still ahead, else tomorrow's)."""
    from app import timeutil
    from datetime import timedelta
    morning = now_dt.replace(hour=MORNING_OWNER_HOUR, minute=0,
                             second=0, microsecond=0)
    if morning <= now_dt:
        morning = morning + timedelta(days=1)
    return timeutil.to_ms(morning)


def _approval_stamp(graph, created_ms, deadline_ms, tz):
    """Approval routing fields for a fresh recovery draft: who owns the
    approval first (the named manager), who the named backup is, how
    long the manager's window runs, and when it expires. After hours
    under the morning-owner rule the window starts at 8:00 AM instead —
    the draft stays flagged overdue overnight, it does not wake anyone."""
    import time as _t
    from app import timeutil
    settings = get_workspace_settings(graph)
    window = approval_window_min(created_ms, deadline_ms, tz)
    now_ms = int(_t.time() * 1000)
    now_dt = timeutil.from_ms(now_ms, tz)
    held = (_is_after_hours(now_dt, settings)
            and settings["after_hours_rule"] == "morning_owner")
    if held:
        due_at = _next_morning_ms(now_dt, tz) + window * 60000
    else:
        due_at = now_ms + window * 60000
    return {
        "approver": settings.get("manager_name") or "Manager",
        "backup_approver": settings.get("backup_approver") or "",
        "approval_window_min": window,
        "approval_due_at": due_at,
        "escalated_to_backup_at": 0,
        "claimed_by": "",
        "claimed_at": 0,
        "after_hours_held": 1 if held else 0,
    }


def record_alert(graph, event, ref_id, customer_name, customer_phone, staff,
                 reason, outcome, http_status=0, message="", recovery_draft="",
                 approval=None):
    """Persist one escalation attempt so the manager can see who was alerted,
    when, and what happened. outcome: webhook_sent | webhook_preview | webhook_failed.
    `recovery_draft` is the customer-facing recovery message the manager
    approves before it is sent — stored so the Alert Log can show it.
    `approval` carries the routing stamp (approver, named backup, window)
    for drafts; see _approval_stamp."""
    import time as _t
    import uuid as _uuid
    approval = approval or {}
    if _is_memory(graph):
        return graph.record_alert(event, ref_id, customer_name, customer_phone,
                                  staff, reason, outcome, http_status, message,
                                  recovery_draft, approval)
    # Timestamp + random suffix: two alerts in the same millisecond (e.g. a
    # Promise Watch sweep) must never share an ID.
    al_id = f"AL-{int(_t.time() * 1000)}-{_uuid.uuid4().hex[:6]}"
    graph.query(
        """CREATE (:Alert {id: $id, event: $event, ref_id: $ref_id,
                           customer_name: $customer_name, customer_phone: $customer_phone,
                           staff: $staff, reason: $reason, outcome: $outcome,
                           http_status: $http_status, message: $message,
                           recovery_draft: $recovery_draft,
                           approval_status: $approval_status, approved_at: 0,
                           approved_by: '', send_status: 'not_sent',
                           sent_at: 0, send_channel: '', send_note: '',
                           customer_email: '',
                           approver: $approver,
                           backup_approver: $backup_approver,
                           approval_window_min: $approval_window_min,
                           approval_due_at: $approval_due_at,
                           escalated_to_backup_at: 0,
                           claimed_by: '', claimed_at: 0,
                           after_hours_held: $after_hours_held,
                           created_at: timestamp()})""",
        params={"id": al_id, "event": event, "ref_id": ref_id,
                "customer_name": customer_name, "customer_phone": customer_phone,
                "staff": staff, "reason": reason, "outcome": outcome,
                "http_status": http_status, "message": message,
                "recovery_draft": recovery_draft or "",
                "approval_status": "pending" if recovery_draft else "",
                "approver": approval.get("approver") or "",
                "backup_approver": approval.get("backup_approver") or "",
                "approval_window_min": approval.get("approval_window_min") or 0,
                "approval_due_at": approval.get("approval_due_at") or 0,
                "after_hours_held": approval.get("after_hours_held") or 0},
    )
    return al_id


def list_alerts(graph, limit=50):
    """Newest-first escalation history for the manager's Alert Log."""
    if _is_memory(graph):
        return graph.list_alerts(limit)
    res = graph.query(
        """MATCH (a:Alert) RETURN a.id, a.event, a.ref_id, a.customer_name,
           a.customer_phone, a.staff, a.reason, a.outcome, a.http_status,
           a.message, a.created_at, a.recovery_draft,
           coalesce(a.approval_status, ''), coalesce(a.approved_at, 0),
           coalesce(a.approved_by, ''), coalesce(a.send_status, 'not_sent'),
           coalesce(a.sent_at, 0), coalesce(a.send_channel, ''),
           coalesce(a.send_note, ''), coalesce(a.customer_email, ''),
           coalesce(a.approver, ''), coalesce(a.backup_approver, ''),
           coalesce(a.approval_window_min, 0),
           coalesce(a.approval_due_at, 0),
           coalesce(a.escalated_to_backup_at, 0),
           coalesce(a.claimed_by, ''), coalesce(a.claimed_at, 0),
           coalesce(a.after_hours_held, 0)
           ORDER BY a.created_at DESC LIMIT $limit""",
        params={"limit": int(limit)})
    return [{"id": r[0], "event": r[1], "ref_id": r[2], "customer_name": r[3],
             "customer_phone": r[4], "staff": r[5], "reason": r[6],
             "outcome": r[7], "http_status": r[8], "message": r[9],
             "created_at": r[10], "recovery_draft": r[11] or "",
             "approval_status": r[12] or ("pending" if r[11] else ""),
             "approved_at": r[13] or 0, "approved_by": r[14] or "",
             "send_status": r[15] or "not_sent", "sent_at": r[16] or 0,
             "send_channel": r[17] or "", "send_note": r[18] or "",
             "customer_email": r[19] or "",
             "approver": r[20] or "", "backup_approver": r[21] or "",
             "approval_window_min": r[22] or 0,
             "approval_due_at": r[23] or 0,
             "escalated_to_backup_at": r[24] or 0,
             "claimed_by": r[25] or "", "claimed_at": r[26] or 0,
             "after_hours_held": r[27] or 0}
            for r in res.result_set]


_ALERT_UPDATE_FIELDS = ("approval_status", "approved_at", "approved_by",
                        "send_status", "sent_at", "send_channel",
                        "send_note", "customer_email",
                        "approver", "backup_approver", "approval_window_min",
                        "approval_due_at", "escalated_to_backup_at",
                        "claimed_by", "claimed_at", "after_hours_held")


def get_alert(graph, al_id):
    """One alert by id (with approval/send state), or None."""
    for a in list_alerts(graph, 500):
        if a.get("id") == al_id:
            return a
    return None


def update_alert(graph, al_id, fields):
    """Set whitelisted approval/send fields on one alert. Returns the
    updated alert, or None when the id is unknown."""
    fields = {k: v for k, v in (fields or {}).items()
              if k in _ALERT_UPDATE_FIELDS}
    if not fields:
        return get_alert(graph, al_id)
    if _is_memory(graph):
        return graph.update_alert(al_id, fields)
    sets = ", ".join(f"a.{k} = ${k}" for k in fields)
    res = graph.query(
        f"MATCH (a:Alert {{id: $id}}) SET {sets} RETURN a.id",
        params={"id": al_id, **fields})
    if not res.result_set:
        return None
    return get_alert(graph, al_id)


def _fmt_overdue(overdue_ms):
    total_min = max(0, int(overdue_ms or 0)) // 60000
    if total_min < 1:
        return "<1m"
    d, rem = divmod(total_min, 24 * 60)
    h, m = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def _recovery_draft(customer_name, staff, subject, tz=None):
    """Customer-facing recovery message for a broken promise/missed callback.

    Names a concrete new commitment in the workspace timezone (today by
    6:00 PM, or tomorrow by 10:00 AM when the day is nearly over). This is
    a DRAFT for the manager to approve — Dealership Brain never sends it
    to the customer automatically.
    """
    from app import timeutil
    from datetime import timedelta
    tz = tz or timeutil.tz_for(None)
    now = timeutil.now_in(tz)
    if now.hour < 17:
        when = timeutil.when_label(now.replace(hour=18, minute=0, second=0), now)
    else:
        nxt = (now + timedelta(days=1)).replace(hour=10, minute=0, second=0)
        when = timeutil.when_label(nxt, now)
    first = (customer_name or "there").split()[0]
    return (f"Hi {first}, this is {staff} from Velocity Motors. I owe you "
            f"an apology — {subject} didn't happen when we said it would. "
            f"I'll call you {when} with an update. Thank you for your "
            f"patience.")


def _post_webhook(payload):
    """POST to N8N_WEBHOOK_URL when configured. Returns
    (outcome, http_status, note): note only set for preview mode."""
    import json as _json
    import urllib.request as _urlreq
    url = os.environ.get("N8N_WEBHOOK_URL", "").strip()
    if not url:
        return ("webhook_preview", 0,
                "Manager-alert channel not connected yet — draft prepared "
                "for manager approval")
    try:
        req = _urlreq.Request(url, data=_json.dumps(payload).encode(),
                              headers={"Content-Type": "application/json"})
        with _urlreq.urlopen(req, timeout=8) as resp:
            return ("webhook_sent", resp.status, "")
    except Exception as e:
        return ("webhook_failed", 0,
                f"manager alert could not be delivered ({type(e).__name__})")


# ---------------------------------------------------------------------------
# n8n webhook alerts for broken promises / missed callbacks
# ---------------------------------------------------------------------------

def _existing_alert(graph, event, ref_id):
    """The Alert Log entry already recorded for this escalation, if any.
    One escalation per missed commitment: re-running a guided demo or
    double-clicking Manager alert must not stack duplicate alerts."""
    try:
        for a in list_alerts(graph, 500):
            if a.get("event") == event and a.get("ref_id") == ref_id:
                return a
    except Exception:
        pass
    return None


def send_promise_alert(graph, pr_id, tz=None):
    """Build the n8n payload for an overdue promise; POST it if a webhook is
    configured; ALWAYS record the attempt in the Alert Log (with the
    customer recovery draft the manager approves before sending).
    If this promise was already escalated, the existing Alert Log entry
    is returned instead of recording a duplicate."""
    import time as _t
    target = next((p for p in list_promises(graph) if p.get("id") == pr_id), None)
    if not target:
        return {"ok": False, "error": "promise not found"}
    existing = _existing_alert(graph, "promise_overdue", pr_id)
    if existing:
        return {"ok": True, "sent": existing.get("outcome") == "webhook_sent",
                "deduped": True, "alert_id": existing.get("id"),
                "payload": {"event": "promise_overdue", "promise_id": pr_id,
                            "recovery_draft": existing.get("recovery_draft") or "",
                            "suggested_whatsapp_message": existing.get("message") or ""}}
    now = int(_t.time() * 1000)
    overdue_ms = max(0, now - (target.get("deadline_at") or now))
    wa_msg = (
        f"Hi {target.get('staff')}, this is Dealership Brain. Your promise to "
        f"{target.get('customer_name')} — “{target.get('promise')}” — is overdue by "
        f"{_fmt_overdue(overdue_ms)}. Please call the customer ({target.get('customer_phone')}) "
        f"today with an update. — Velocity Motors"
    )
    recovery = _recovery_draft(target.get("customer_name"), target.get("staff"),
                               f"our promise (“{target.get('promise')}”)", tz)
    payload = {
        "event": "promise_overdue",
        "promise_id": pr_id,
        "customer": {"name": target.get("customer_name"),
                     "phone": target.get("customer_phone")},
        "staff": target.get("staff"),
        "promise": target.get("promise"),
        "deadline_at": target.get("deadline_at"),
        "overdue_ms": overdue_ms,
        "suggested_whatsapp_message": wa_msg,
        "recovery_draft": recovery,
        "source": "dealership-brain",
    }
    outcome, http_status, note = _post_webhook(payload)
    from app import timeutil
    stamp = _approval_stamp(graph, target.get("created_at"),
                            target.get("deadline_at"),
                            tz or timeutil.tz_for(None))
    payload["approver"] = stamp["approver"]
    payload["backup_approver"] = stamp["backup_approver"]
    payload["approval_window_min"] = stamp["approval_window_min"]
    record_alert(graph, "promise_overdue", pr_id,
                 target.get("customer_name"), target.get("customer_phone"),
                 target.get("staff"),
                 f"Promise overdue by {_fmt_overdue(overdue_ms)}: “{target.get('promise')}”",
                 outcome, http_status, wa_msg, recovery, approval=stamp)
    if outcome == "webhook_failed":
        return {"ok": False, "sent": False, "error": note, "payload": payload}
    return {"ok": True, "sent": outcome == "webhook_sent",
            "http_status": http_status,
            "reason": note or None, "payload": payload}


# ---------------------------------------------------------------------------
# Staff quick-capture context + Pilot report
# ---------------------------------------------------------------------------

def list_customers(graph):
    """[{name, phone}] for every customer in the workspace (staff
    quick-capture matching + manager pickers)."""
    if _is_memory(graph):
        return graph.list_customers()
    res = graph.query(
        "MATCH (c:Customer) RETURN c.name, c.phone ORDER BY c.name")
    return [{"name": r[0] or "", "phone": r[1] or ""} for r in res.result_set]


def list_staff(graph):
    """[{name, role}] for every team member in the workspace."""
    if _is_memory(graph):
        return graph.list_staff()
    res = graph.query(
        "MATCH (s:Staff) RETURN s.name, s.role ORDER BY s.name")
    return [{"name": r[0] or "", "role": r[1] or ""} for r in res.result_set]


def pilot_report(graph, tz=None):
    """One-page pilot report computed ONLY from this workspace's records.

    Every number comes from the actual callback/promise/alert rows — no
    invented money figures. Compliance = kept-on-time / (kept + missed),
    where a still-open overdue item counts as missed (it is, by
    definition, not on time)."""
    import time as _t
    from app import timeutil
    tz = tz or timeutil.tz_for(None)
    now_ms = int(_t.time() * 1000)
    cbs = list_callbacks(graph)
    prs = list_promises(graph)
    alerts = list_alerts(graph, 500)

    def _split(rows, deadline_key):
        done = [r for r in rows if r.get("status") == "done"]
        on_time = [r for r in done if r.get("done_on_time")]
        late = [r for r in done if not r.get("done_on_time")]
        missed_open = [r for r in rows if r.get("overdue")]
        open_ok = [r for r in rows if r.get("status") != "done"
                   and not r.get("overdue")]
        return done, on_time, late, missed_open, open_ok

    cb_done, cb_on, cb_late, cb_missed, cb_open = _split(cbs, "promised_at")
    pr_done, pr_on, pr_late, pr_missed, pr_open = _split(prs, "deadline_at")

    captured = len(prs) + len(cbs)
    kept_on_time = len(cb_on) + len(pr_on)
    kept_late = len(cb_late) + len(pr_late)
    missed_open = len(cb_missed) + len(pr_missed)
    # One definition (ontime_pct) for every scope: the callbacks rate
    # here is exactly the Callback SLA number, the promises rate is
    # exactly the Promise Tracker number, and the combined rate is
    # their sum — no surface can contradict another.
    compliance = ontime_pct(kept_on_time, kept_on_time + kept_late, missed_open)
    cb_pct = ontime_pct(len(cb_on), len(cb_done), len(cb_missed))
    pr_pct = ontime_pct(len(pr_on), len(pr_done), len(pr_missed))

    escalations = [a for a in alerts
                   if a.get("event") in ("promise_overdue", "callback_overdue")]
    reminders = [a for a in alerts if a.get("event") == "promise_reminder"]
    drafts = [a for a in alerts if a.get("recovery_draft")]
    approved = [a for a in drafts if a.get("approval_status") == "approved"]
    sent = [a for a in drafts if a.get("send_status") == "sent"]
    would_send = [a for a in drafts
                  if a.get("send_status") == "demo_would_send"]

    by_source = {}
    for p in prs:
        src = p.get("source") or "staff"
        by_source[src] = by_source.get(src, 0) + 1

    created = [r.get("created_at") or 0 for r in prs + cbs]
    created = [c for c in created if c]
    period_start = min(created) if created else now_ms

    # "What this saved you" — plain sentences from the real counts only.
    saved = []
    if captured:
        saved.append(f"{captured} promise{'s' if captured != 1 else ''} and "
                     f"callback{'s' if len(cbs) != 1 else ''} were captured "
                     f"and watched against a deadline — none of them lived "
                     f"only in someone's memory.")
    if kept_on_time:
        saved.append(f"{kept_on_time} were kept on time "
                     f"({compliance}% of everything that came due).")
    if escalations:
        saved.append(f"{len(escalations)} missed deadline"
                     f"{'s' if len(escalations) != 1 else ''} reached the "
                     f"manager with a recovery draft ready, instead of "
                     f"surfacing later as a complaint.")
    if reminders:
        saved.append(f"{len(reminders)} reminder"
                     f"{'s' if len(reminders) != 1 else ''} went out before "
                     f"a deadline slipped.")
    if missed_open:
        saved.append(f"{missed_open} item{'s' if missed_open != 1 else ''} "
                     f"still need attention right now — they are listed in "
                     f"the tracker, not lost.")
    if missed_open and not escalations:
        # Truthful zero: overdue items exist but no Promise Watch check
        # has escalated them yet — say so instead of implying all is well.
        saved.append("No escalations have been raised yet because the "
                     "Promise Watch check has not run on these overdue "
                     "items — run it from Promise Watch and they "
                     "will reach the manager with recovery drafts.")

    return {
        "generated_at": now_ms,
        "generated_at_local": timeutil.fmt_ms(now_ms, tz),
        "period_start": period_start,
        "period_start_local": timeutil.fmt_ms(period_start, tz),
        "timezone": str(tz),
        "promises_captured": len(prs),
        "callbacks_captured": len(cbs),
        "captured_total": captured,
        "kept_on_time": kept_on_time,
        "kept_late": kept_late,
        "missed_open": missed_open,
        "open_on_track": len(cb_open) + len(pr_open),
        "compliance_pct": compliance,
        "escalations_raised": len(escalations),
        "reminders_logged": len(reminders),
        "recovery_drafts": len(drafts),
        "recoveries_approved": len(approved),
        "recoveries_sent": len(sent),
        "recoveries_demo_would_send": len(would_send),
        "by_source": by_source,
        "callbacks": {"total": len(cbs), "done": len(cb_done),
                      "on_time": len(cb_on), "late": len(cb_late),
                      "missed_open": len(cb_missed),
                      "compliance_pct": cb_pct,
                      "due_total": len(cb_done) + len(cb_missed)},
        "promises": {"total": len(prs), "done": len(pr_done),
                     "on_time": len(pr_on), "late": len(pr_late),
                     "missed_open": len(pr_missed),
                     "compliance_pct": pr_pct,
                     "due_total": len(pr_done) + len(pr_missed)},
        "due_total": kept_on_time + kept_late + missed_open,
        "saved_summary": saved,
        "note": ("Every number on this report is counted from this "
                 "workspace's own records. No revenue estimate is shown — "
                 "the counts are the evidence."),
    }


def send_callback_alert(graph, cb_id, tz=None):
    """Build the n8n payload for a missed callback SLA; POST if configured;
    ALWAYS record the attempt in the Alert Log (with the customer recovery
    draft the manager approves before sending)."""
    import time as _t
    target = next((c for c in list_callbacks(graph) if c.get("id") == cb_id), None)
    if not target:
        return {"ok": False, "error": "callback not found"}
    existing = _existing_alert(graph, "callback_overdue", cb_id)
    if existing:
        # Already escalated (e.g. guided run 3 clicked twice): return
        # the recorded escalation instead of logging a duplicate.
        return {"ok": True, "sent": existing.get("outcome") == "webhook_sent",
                "deduped": True, "alert_id": existing.get("id"),
                "payload": {"event": "callback_overdue", "callback_id": cb_id,
                            "recovery_draft": existing.get("recovery_draft") or "",
                            "suggested_whatsapp_message": existing.get("message") or ""}}
    now = int(_t.time() * 1000)
    overdue_ms = max(0, now - (target.get("promised_at") or now))
    wa_msg = (
        f"Hi {target.get('staff')}, this is Dealership Brain. You promised to call "
        f"{target.get('customer_name')} about “{target.get('topic')}” — it is "
        f"overdue by {_fmt_overdue(overdue_ms)}. Please call {target.get('customer_phone')} "
        f"now. — Velocity Motors"
    )
    recovery = _recovery_draft(target.get("customer_name"), target.get("staff"),
                               f"the callback we promised you about "
                               f"{target.get('topic')}", tz)
    payload = {
        "event": "callback_overdue",
        "callback_id": cb_id,
        "customer": {"name": target.get("customer_name"),
                     "phone": target.get("customer_phone")},
        "staff": target.get("staff"),
        "topic": target.get("topic"),
        "promised_at": target.get("promised_at"),
        "overdue_ms": overdue_ms,
        "suggested_whatsapp_message": wa_msg,
        "recovery_draft": recovery,
        "source": "dealership-brain",
    }
    outcome, http_status, note = _post_webhook(payload)
    from app import timeutil
    stamp = _approval_stamp(graph, target.get("created_at"),
                            target.get("promised_at"),
                            tz or timeutil.tz_for(None))
    payload["approver"] = stamp["approver"]
    payload["backup_approver"] = stamp["backup_approver"]
    payload["approval_window_min"] = stamp["approval_window_min"]
    record_alert(graph, "callback_overdue", cb_id,
                 target.get("customer_name"), target.get("customer_phone"),
                 target.get("staff"),
                 f"Callback SLA missed by {_fmt_overdue(overdue_ms)}: “{target.get('topic')}”",
                 outcome, http_status, wa_msg, recovery, approval=stamp)
    if outcome == "webhook_failed":
        return {"ok": False, "sent": False, "error": note, "payload": payload}
    return {"ok": True, "sent": outcome == "webhook_sent",
            "http_status": http_status,
            "reason": note or None, "payload": payload}


# ---------------------------------------------------------------------------
# Approval routing — window expiry -> named backup; ownership claim
# ---------------------------------------------------------------------------

def pending_drafts(graph):
    """Recovery drafts still waiting for approval, oldest first. The
    manager seeing the pending draft matters more than the approval
    itself, so this list is always surfaced in the manager view."""
    rows = [a for a in list_alerts(graph, 500)
            if a.get("recovery_draft")
            and a.get("approval_status") == "pending"]
    rows.sort(key=lambda a: a.get("created_at") or 0)
    return rows


def approval_sweep(graph, tz=None, now_ms=None):
    """Move pending drafts whose manager approval window has expired to
    the named backup approver, recording every move in the Alert Log.

    Idempotent: an alert already with the backup is never re-escalated.
    After hours under the morning-owner rule, an expired window is held
    (flagged, logged once) until 8:00 AM, when the first owner gets a
    fresh window before the backup. Under backup-approves, the draft
    moves to the backup that night."""
    import time as _t
    from app import timeutil
    tz = tz or timeutil.tz_for(None)
    settings = get_workspace_settings(graph)
    now_ms = int(now_ms or _t.time() * 1000)
    now_dt = timeutil.from_ms(now_ms, tz)
    after_hours = _is_after_hours(now_dt, settings)
    moved, held, skipped = [], [], []
    for a in pending_drafts(graph):
        if a.get("escalated_to_backup_at"):
            continue
        due_at = int(a.get("approval_due_at") or 0)
        if not due_at:
            # Draft logged before approval routing existed: start its
            # window now rather than escalating it instantly.
            window = int(a.get("approval_window_min") or
                         APPROVAL_WINDOW_SAME_DAY_MIN)
            update_alert(graph, a["id"], {
                "approver": a.get("approver") or
                settings.get("manager_name") or "Manager",
                "backup_approver": a.get("backup_approver") or
                settings.get("backup_approver") or "",
                "approval_window_min": window,
                "approval_due_at": now_ms + window * 60000})
            skipped.append({"id": a["id"], "reason": "window started"})
            continue
        if now_ms < due_at:
            continue
        backup = (a.get("backup_approver") or
                  settings.get("backup_approver") or "").strip()
        if after_hours and settings["after_hours_rule"] == "morning_owner":
            window = int(a.get("approval_window_min") or
                         APPROVAL_WINDOW_SAME_DAY_MIN)
            new_due = _next_morning_ms(now_dt, tz) + window * 60000
            if int(a.get("after_hours_held") or 0) and due_at >= new_due:
                continue
            update_alert(graph, a["id"], {"after_hours_held": 1,
                                          "approval_due_at": new_due})
            if not _existing_alert(graph, "approval_held_after_hours",
                                   a["id"]):
                record_alert(
                    graph, "approval_held_after_hours", a["id"],
                    a.get("customer_name"), a.get("customer_phone"),
                    a.get("staff"),
                    "After hours — approval held for the morning's first "
                    "owner; the promise stays flagged overdue overnight",
                    "reminder_logged", 0,
                    f"Recovery draft for {a.get('customer_name')} is "
                    f"waiting. After-hours rule: held until "
                    f"{timeutil.fmt_ms(new_due - window * 60000, tz)}, "
                    f"then {a.get('approver') or 'the manager'} gets "
                    f"{window} minutes before it moves to "
                    f"{backup or 'the backup approver'}.")
            held.append({"id": a["id"], "customer": a.get("customer_name"),
                         "due_at": new_due})
            continue
        if not backup:
            skipped.append({"id": a["id"],
                            "reason": "no backup approver named"})
            continue
        window = int(a.get("approval_window_min") or
                     APPROVAL_WINDOW_SAME_DAY_MIN)
        manager = a.get("approver") or settings.get("manager_name") \
            or "Manager"
        msg = (f"Hi {backup}, this is Dealership Brain. The recovery "
               f"draft for {a.get('customer_name')} waited {window} "
               f"minutes with {manager} and was not approved, so it "
               f"moves to you as the named backup approver. Open the "
               f"Alert Log, claim it, and approve or send it — your "
               f"name goes on the record so the customer is not "
               f"double-texted.")
        outcome, http_status, _note = _post_webhook({
            "event": "approval_escalated", "alert_id": a["id"],
            "customer": {"name": a.get("customer_name"),
                         "phone": a.get("customer_phone")},
            "from_approver": manager, "backup_approver": backup,
            "approval_window_min": window,
            "recovery_draft": a.get("recovery_draft") or "",
            "suggested_whatsapp_message": msg,
            "source": "dealership-brain"})
        update_alert(graph, a["id"], {
            "approver": backup, "backup_approver": backup,
            "escalated_to_backup_at": now_ms, "after_hours_held": 0})
        record_alert(
            graph, "approval_escalated", a["id"],
            a.get("customer_name"), a.get("customer_phone"),
            a.get("staff"),
            f"Approval window ({window} min) passed with no approval "
            f"from {manager} — draft moved to backup approver {backup}",
            outcome, http_status, msg)
        moved.append({"id": a["id"], "customer": a.get("customer_name"),
                      "from": manager, "to": backup, "window_min": window})
    return {"moved_to_backup": moved, "held_after_hours": held,
            "skipped": skipped,
            "pending_count": len(pending_drafts(graph))}


def claim_alert(graph, al_id, claimed_by):
    """Ownership claim: whoever touches the draft owns it, by name, so
    nobody else approves or sends it and the customer is never
    double-texted. Returns (alert, error)."""
    import time as _t
    name = (claimed_by or "").strip()
    if not name:
        return None, "a name is required to claim the draft"
    alert = get_alert(graph, al_id)
    if not alert:
        return None, "alert not found"
    if not alert.get("recovery_draft"):
        return None, "this alert has no recovery draft"
    existing = (alert.get("claimed_by") or "").strip()
    if existing and existing.lower() != name.lower():
        return None, (f"already claimed by {existing} — only "
                      f"{existing} can approve or send this draft")
    if existing:
        return alert, None  # same person re-claiming: no duplicate log
    now_ms = int(_t.time() * 1000)
    updated = update_alert(graph, al_id, {"claimed_by": name,
                                          "claimed_at": now_ms})
    record_alert(
        graph, "draft_claimed", al_id,
        alert.get("customer_name"), alert.get("customer_phone"),
        alert.get("staff"),
        f"Recovery draft claimed by {name} — {name} owns it now; "
        f"nobody else approves or sends it",
        "reminder_logged", 0,
        f"{name} claimed the recovery draft for "
        f"{alert.get('customer_name')}. The name is on the record so "
        f"the customer is not double-texted.")
    return updated, None
