"""Dealership Brain — FastAPI demo app.

Endpoints:
  GET  /                      -> chat UI
  POST /api/chat               {phone, name, message} -> agent reply + trace
  GET  /api/churn              -> churn-risk report (manager view)
  GET  /api/promise/tracking   -> promise-completion status (read-only)
  POST /api/promise/watch      -> run Promise Watch agent (reminders + escalations)
  GET  /api/graph/stats        -> node counts per label (proves real graph)
  POST /api/seed                -> reseed fictional demo data
  GET  /api/status             -> db mode, llm provider (honest capabilities)

All demo data is FICTIONAL. The UI says so.
"""
import os
import time
from contextvars import ContextVar

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

from app import graph as G
from app import accounts
from app import agents
from app import llm
from app import mailer
from app import timeutil

app = FastAPI(title="Dealership Brain — Graph Hacks prep")

# --- SaaS tenancy -----------------------------------------------------------
# Every request belongs to a workspace (tenant). A valid session token
# (Authorization: Bearer ...) selects that account's workspace; anything else
# lands in the public "demo" workspace, so the demo keeps working openly
# while real dealership data stays private behind login.
_tenant_var: ContextVar[str] = ContextVar("tenant_slug", default="demo")


class _TenantMiddleware:
    """Pure ASGI middleware: resolve the tenant BEFORE routing so the
    contextvar is visible inside every endpoint (BaseHTTPMiddleware would
    run the endpoint in a copied context)."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        slug = "demo"
        if scope.get("type") == "http":
            try:
                headers = dict(scope.get("headers") or [])
                auth = headers.get(b"authorization", b"").decode("latin1")
                if auth.lower().startswith("bearer "):
                    acct = accounts.account_for_token(auth[7:].strip())
                    if acct:
                        slug = acct["workspace_slug"]
            except Exception:
                slug = "demo"
            _tenant_var.set(slug)
        await self.app(scope, receive, send)
        # Persist the workspace graph after any write request, so data
        # survives cold starts when a store is configured. The demo
        # workspace persists too — demo captures must not vanish when a
        # later request lands on a different serverless instance.
        if (scope.get("type") == "http"
                and scope.get("method") not in ("GET", "HEAD", "OPTIONS")):
            try:
                G.persist_tenant_graph(slug)
            except Exception:
                pass


app.add_middleware(_TenantMiddleware)


class ChatIn(BaseModel):
    phone: str
    name: str = ""
    message: str
    lang: str = "en"  # "en" | "ur" (Roman Urdu)


class CallbackIn(BaseModel):
    customer_phone: str
    customer_name: str = ""
    staff: str = "Ryan Brooks"
    topic: str = ""
    promised_in_hours: float = 2.0  # demo-friendly: hours from now (can be negative for overdue demo)
    promised_local: str = ""  # optional 'YYYY-MM-DDTHH:MM' in the workspace timezone
    force: bool = False  # explicit "log anyway" past the duplicate guard


class PromiseIn(BaseModel):
    customer_phone: str
    customer_name: str = ""
    staff: str = "Jake Turner"
    promise: str = ""
    deadline_in_days: float = 3.0
    deadline_local: str = ""  # optional 'YYYY-MM-DDTHH:MM' in the workspace timezone (time-of-day deadlines)
    force: bool = False  # explicit "log anyway" past the duplicate guard


@app.on_event("startup")
def _startup():
    # Defensive: never crash the function at startup (Vercel runs this even
    # with Mangum lifespan="off"). Graph errors are reported via /api/status.
    try:
        graph, _ = G.get_graph()
        G.ensure_schema(graph)
    except Exception:
        pass  # /api/status will show the diagnostic


@app.get("/", response_class=HTMLResponse)
def index():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "..", "static", "index.html")) as f:
        return f.read()


# Vercel rewrite target: when "/" is rewritten to "/api/index", serve the UI.
# (Some Vercel Python runtimes don't normalize the path before Mangum sees it.)
@app.get("/api/index", response_class=HTMLResponse)
def index_via_rewrite():
    return index()


@app.get("/api/status")
def status():
    _, mode = G.get_tenant_graph(_tenant_var.get())
    out = {
        "falkordb_mode": mode,  # embedded | external | memory (fallback)
        "graph": G.GRAPH_NAME,
        "workspace": _tenant_var.get(),
        "timezone": accounts.workspace_timezone(_tenant_var.get()),
        "saas": {
            "tenancy": True,
            "persistence": accounts.persistence_mode(),
            "store": accounts.store_name(),
        },
        "llm_provider": llm.provider_name(),
        "email_channel": mailer.channel_name(),
        "demo_data": True,
        "demo_data_note": "All customers, vehicles, tickets are FICTIONAL demo data.",
    }
    if mode == "memory":
        out["note"] = "In-memory graph fallback (redislite unavailable on this host). Same data model, demo fully functional."
    err = G.get_last_error()
    if err:
        out["diagnostic"] = err[:500]
    return out


def _current_slug():
    return _tenant_var.get()


def _need_graph():
    """Return the CURRENT workspace's graph (never crashes — falls back to memory)."""
    graph, _ = G.get_tenant_graph(_current_slug())
    return graph


def _dealer_brand():
    slug = _current_slug()
    if slug == "demo":
        return "Velocity Motors"
    ws = accounts.workspace_for_slug(slug)
    return (ws or {}).get("name") or "Velocity Motors"


def _ws_tz():
    """The current workspace's timezone (demo: America/New_York)."""
    return timeutil.tz_for(accounts.workspace_timezone(_current_slug()))


@app.post("/api/chat")
def chat(body: ChatIn):
    graph = _need_graph()
    lang = (body.lang or "en").strip().lower()
    if lang not in ("en", "ur"):
        lang = "en"
    result = agents.handle_message(graph, body.phone.strip(),
                                   body.name.strip(), body.message.strip(),
                                   lang=lang,
                                   timezone=accounts.workspace_timezone(_current_slug()))
    return JSONResponse(result)


@app.get("/api/churn")
def churn():
    graph = _need_graph()
    return JSONResponse(agents.churn_report(graph))


@app.get("/api/graph/stats")
def graph_stats():
    graph = _need_graph()
    if G._is_memory(graph):
        return {"counts": graph.stats(), "mode": "memory"}
    res = graph.query("MATCH (n) RETURN labels(n)[0] AS label, count(n) AS c ORDER BY label")
    return {"counts": {r[0]: r[1] for r in res.result_set}}


@app.post("/api/seed")
def reseed():
    if _current_slug() != "demo":
        return JSONResponse({"ok": False, "error": "reseed is demo-workspace only"},
                            status_code=403)
    from app import seed as seedmod  # lazy: only needed for manual reseeds
    seedmod.seed()
    accounts.reset_demo_timezone()
    return {"ok": True, "note": "reseeded with FICTIONAL demo data"}


# ---------------------------------------------------------------------------
# SaaS — accounts, login, workspace info
# ---------------------------------------------------------------------------

class SignupIn(BaseModel):
    dealership_name: str
    owner_name: str = ""
    email: str
    password: str
    timezone: str = ""  # IANA name; defaults to America/New_York


class LoginIn(BaseModel):
    email: str
    password: str


def _bearer(request: Request):
    auth = request.headers.get("authorization") or ""
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


@app.post("/api/auth/signup")
def signup(body: SignupIn):
    res, err = accounts.create_account(body.owner_name, body.email,
                                       body.password, body.dealership_name,
                                       timezone=body.timezone or None)
    if err:
        code = 409 if "already exists" in err else 400
        return JSONResponse({"ok": False, "error": err}, status_code=code)
    # Starter kit for the new workspace: owner as staff + standard policies.
    # NO fictional demo data — the dealership adds its own real data.
    try:
        from app import seed as seedmod
        graph, mode = G.get_tenant_graph(res["workspace"]["slug"])
        seedmod.seed_workspace(graph, mode, res["workspace"]["name"],
                               body.owner_name or "Owner")
    except Exception:
        pass  # workspace exists; starter kit is best-effort
    return {"ok": True, **res}


@app.post("/api/auth/login")
def login(body: LoginIn):
    res = accounts.authenticate(body.email, body.password)
    if not res:
        return JSONResponse({"ok": False, "error": "wrong email or password"},
                            status_code=401)
    return {"ok": True, **res}


@app.get("/api/auth/me")
def me(request: Request):
    acct = accounts.account_for_token(_bearer(request))
    if not acct:
        return JSONResponse({"ok": False, "error": "not logged in"}, status_code=401)
    return {"ok": True, "account": acct, "workspace": acct["workspace"]}


@app.post("/api/auth/logout")
def logout(request: Request):
    accounts.logout(_bearer(request))
    return {"ok": True}


@app.get("/api/workspace")
def workspace_info():
    slug = _current_slug()
    graph = _need_graph()
    counts = {}
    try:
        if G._is_memory(graph):
            counts = graph.stats()
        else:
            res = graph.query("MATCH (n) RETURN labels(n)[0] AS label, count(n) AS c")
            counts = {r[0]: r[1] for r in res.result_set}
    except Exception:
        counts = {}
    if slug == "demo":
        ws = {"slug": "demo", "name": "Velocity Motors (Demo)",
              "plan": "demo", "trial_days_left": None,
              "timezone": timeutil.DEFAULT_TIMEZONE}
    else:
        ws = accounts.workspace_for_slug(slug) or {"slug": slug, "name": slug,
                                                    "plan": "trial"}
    return {"ok": True, "workspace": ws, "counts": counts,
            "onboarding": {
                "has_vehicles": counts.get("Vehicle", 0) > 0,
                "has_customers": counts.get("Customer", 0) > 0,
                "has_staff": counts.get("Staff", 0) > 0,
            }}


# ---------------------------------------------------------------------------
# Callback SLA Tracker — "nobody returns my calls" (real complaint #1)
# ---------------------------------------------------------------------------

@app.post("/api/callbacks")
def create_callback(body: CallbackIn):
    import time
    graph = _need_graph()
    # No nameless entries: a callback needs a customer name, a phone
    # and a topic. The page shows the same rule inline; this is the
    # server-side backstop so no client can create an empty record.
    missing = []
    if not body.customer_name.strip():
        missing.append("customer name")
    if not body.customer_phone.strip():
        missing.append("customer phone")
    if not body.topic.strip():
        missing.append("callback topic")
    if body.promised_local.strip() and \
            timeutil.parse_local(body.promised_local, _ws_tz()) is None:
        missing.append("a valid callback time")
    if missing:
        return JSONResponse(
            {"ok": False, "missing": missing,
             "error": "Missing: " + ", ".join(missing)}, status_code=400)
    local_dt = timeutil.parse_local(body.promised_local, _ws_tz())
    if local_dt is not None:
        promised_at = timeutil.to_ms(local_dt)
    else:
        promised_at = int(time.time() * 1000 + body.promised_in_hours * 3600 * 1000)
    cb_id, created = G.add_callback_ex(graph, body.customer_phone.strip(),
                                       body.customer_name.strip(),
                                       body.staff.strip(), body.topic.strip(), promised_at,
                                       force=body.force)
    resp = {"ok": True, "id": cb_id, "duplicate": not created,
            "promised_at_local": timeutil.fmt_ms(promised_at, _ws_tz()),
            "timezone": str(_ws_tz())}
    # A callback created already overdue (e.g. the demo's "Simulate missed
    # callback") escalates immediately — manager alert + Alert Log entry
    # with the recovery draft — instead of waiting for a sweep. The page
    # promises "every escalation recorded", so no escalation path may skip
    # the log.
    if promised_at <= int(time.time() * 1000):
        try:
            resp["alert"] = G.send_callback_alert(graph, cb_id, tz=_ws_tz())
            resp["escalated"] = True
        except Exception:
            resp["escalated"] = False
    return resp


@app.get("/api/callbacks")
def get_callbacks():
    graph = _need_graph()
    rows = G.list_callbacks(graph)
    # Stats ride in the same payload, computed from these exact rows, so
    # the overdue count can never disagree with the list beside it.
    return {"callbacks": rows, "stats": G.callback_stats_from(rows),
            "timezone": str(_ws_tz())}


@app.post("/api/callbacks/{cb_id}/done")
def done_callback(cb_id: str):
    graph = _need_graph()
    res = G.complete_callback(graph, cb_id)
    if res is None:
        return JSONResponse({"ok": False, "error": "callback not found"}, status_code=404)
    return {"ok": True, **res}


@app.get("/api/callbacks/stats")
def get_callback_stats():
    graph = _need_graph()
    return G.callback_stats(graph)


# ---------------------------------------------------------------------------
# Promise Tracker — "promised a spare key, 24 days, nothing"
# ---------------------------------------------------------------------------

@app.post("/api/promises")
def create_promise(body: PromiseIn):
    import time
    graph = _need_graph()
    # No nameless entries: a promise needs a customer name, a phone,
    # the promise text and a deadline. The page shows the same rule
    # inline; this is the server-side backstop.
    missing = []
    if not body.customer_name.strip():
        missing.append("customer name")
    if not body.customer_phone.strip():
        missing.append("customer phone")
    if not body.promise.strip():
        missing.append("promise text")
    if not body.deadline_local.strip():
        missing.append("deadline")
    elif timeutil.parse_local(body.deadline_local, _ws_tz()) is None:
        missing.append("a valid deadline")
    if missing:
        return JSONResponse(
            {"ok": False, "missing": missing,
             "error": "Missing: " + ", ".join(missing)}, status_code=400)
    # Time-of-day deadlines: 'deadline_local' is read in the workspace
    # timezone; 'deadline_in_days' stays as the simple fallback.
    local_dt = timeutil.parse_local(body.deadline_local, _ws_tz())
    if local_dt is not None:
        deadline_at = timeutil.to_ms(local_dt)
    else:
        deadline_at = int(time.time() * 1000 + body.deadline_in_days * 24 * 3600 * 1000)
    pr_id, created = G.add_promise_ex(graph, body.customer_phone.strip(),
                                      body.customer_name.strip(),
                                      body.staff.strip(), body.promise.strip(), deadline_at,
                                      source="staff", force=body.force)
    resp = {"ok": True, "id": pr_id, "duplicate": not created,
            "deadline_at_local": timeutil.fmt_ms(deadline_at, _ws_tz()),
            "timezone": str(_ws_tz())}
    # Same rule as callbacks: a promise logged with an already-past
    # deadline escalates now (Alert Log entry + recovery draft) rather
    # than waiting for the next Promise Watch sweep. The sweep dedupes
    # on the Alert Log, so this never double-escalates.
    if deadline_at <= int(time.time() * 1000):
        try:
            resp["alert"] = G.send_promise_alert(graph, pr_id, tz=_ws_tz())
            resp["escalated"] = True
        except Exception:
            resp["escalated"] = False
    return resp


@app.get("/api/promises")
def get_promises():
    graph = _need_graph()
    rows = G.list_promises(graph)
    # Counts ride in the same payload, computed from these exact rows —
    # badges, tracker and sweep summary all read this one source.
    return {"promises": rows, "counts": G.promise_counts_from(rows),
            "timezone": str(_ws_tz())}


@app.post("/api/promises/{pr_id}/done")
def done_promise(pr_id: str):
    graph = _need_graph()
    res = G.complete_promise(graph, pr_id)
    if res is None:
        return JSONResponse({"ok": False, "error": "promise not found"}, status_code=404)
    return {"ok": True, **res}


# ---------------------------------------------------------------------------
# Promise Watch — agent sweep: promise -> deadline -> reminder -> escalation -> log
# ---------------------------------------------------------------------------

@app.get("/api/promise/tracking")
def promise_tracking():
    """Read-only: classify all promises (overdue / due soon / ok / done). No side effects."""
    graph = _need_graph()
    return JSONResponse(agents.promise_watch(graph, dry_run=True))


@app.post("/api/promise/watch")
def run_promise_watch():
    """Run the Promise Watch agent: log reminders for due-soon promises,
    escalate overdue promises (webhook when configured), record every step
    in the Alert Log. One reminder/escalation per promise — never duplicates."""
    graph = _need_graph()
    return JSONResponse(agents.promise_watch(graph, dry_run=False, tz=_ws_tz()))


# ---------------------------------------------------------------------------
# Service Progress Updates — "car 4 days in workshop, zero updates"
# ---------------------------------------------------------------------------

@app.get("/api/tickets")
def get_tickets():
    graph = _need_graph()
    return {"tickets": G.list_tickets(graph), "stages": G.TICKET_STAGES}


@app.post("/api/tickets/{ticket_id}/advance")
def advance_ticket(ticket_id: str):
    graph = _need_graph()
    res = G.advance_ticket(graph, ticket_id)
    if res is None:
        return JSONResponse({"ok": False, "error": "ticket not found"}, status_code=404)
    return {"ok": True, **res}


# ---------------------------------------------------------------------------
# Neighborhood graph (vis.js) — advisor feature #1
# ---------------------------------------------------------------------------

@app.get("/api/graph/neighborhood")
def graph_neighborhood(phone: str):
    graph = _need_graph()
    return JSONResponse(G.neighborhood(graph, phone.strip()))


# ---------------------------------------------------------------------------
# Smart Match + FollowUp agent — advisor feature #4
# ---------------------------------------------------------------------------

class VehicleIn(BaseModel):
    stock_no: str
    make: str = ""
    model: str = ""
    year: int = 2024
    price: float = 0
    colour: str = ""
    body_type: str = ""
    mileage: int = 0
    title_status: str = "clean"


class SmartMatchIn(BaseModel):
    stock_no: str


@app.get("/api/vehicles")
def get_vehicles():
    graph = _need_graph()
    return {"vehicles": G.list_vehicles(graph)}


@app.post("/api/vehicles")
def add_vehicle(body: VehicleIn):
    graph = _need_graph()
    stock_no = body.stock_no.strip()
    if not stock_no:
        return JSONResponse({"ok": False, "error": "stock_no required"}, status_code=400)
    G.add_vehicle(graph, stock_no, body.make.strip(), body.model.strip(),
                  body.year, body.price, body.colour.strip(),
                  body.body_type.strip() or "sedan",
                  mileage=body.mileage,
                  title_status=body.title_status.strip() or "clean")
    return {"ok": True, "stock_no": stock_no}


# Shared LLM time budget for smart-match drafting: all follow-up drafts
# together must fit in this window; drafts that would exceed it fall back
# to the instant template so the endpoint never outlasts serverless limits.
_SMART_MATCH_LLM_BUDGET_S = 8.0


def _draft_followup(name, phone, vehicle, reasons, provider_label_out=None, deadline=None):
    """Draft a personalized WhatsApp-style follow-up. LLM first, template fallback.

    deadline: monotonic timestamp — skip the LLM call entirely when the
    shared budget is already spent.
    """
    v_desc = f"{vehicle.get('year')} {vehicle.get('make')} {vehicle.get('model')}"
    price = vehicle.get("price") or 0
    miles = vehicle.get("mileage") or 0
    brand = _dealer_brand()
    template = (
        f"Hi {name}! A {v_desc} ({vehicle.get('colour')}, {miles:,} miles, "
        f"{vehicle.get('title_status') or 'clean'} title) just arrived at "
        f"${price:,.0f} — it matches your interest and budget. "
        f"Want a free 30-minute test drive this week? — {brand}"
    )
    try:
        from app import free_llm
        if (deadline is None or time.monotonic() < deadline) and \
                free_llm.available_provider() is not None:
            system = ("You are a car dealership sales assistant. Write a short, warm, "
                      "personalized WhatsApp follow-up message (max 3 sentences) for a "
                      "customer about a newly arrived vehicle. Use ONLY the given facts. "
                      f"No invented prices. Sign off as '— {brand}'.")
            user = (f"Customer: {name} ({phone}). Reasons this car fits: "
                    f"{'; '.join(reasons)}. Vehicle: {v_desc}, colour {vehicle.get('colour')}, "
                    f"body {vehicle.get('body_type')}, price ${price:,.0f}, "
                    f"mileage {miles:,} miles, title {vehicle.get('title_status') or 'clean'}.")
            text, label = free_llm.chat(system, user, max_tokens=200, temperature=0.5)
            if text and text.strip():
                return text.strip(), label
    except Exception:
        pass
    return template, "template"


@app.post("/api/smart-match")
def smart_match(body: SmartMatchIn):
    graph = _need_graph()
    res = G.smart_match(graph, body.stock_no.strip())
    if res.get("error"):
        return JSONResponse({"ok": False, "error": res["error"]}, status_code=404)
    vehicle = res["vehicle"]
    out_matches = []
    deadline = time.monotonic() + _SMART_MATCH_LLM_BUDGET_S
    for m in res["matches"]:
        msg, provider = _draft_followup(m["name"], m["phone"], vehicle, m["reasons"], deadline=deadline)
        out_matches.append({**m, "draft_message": msg, "draft_provider": provider})
    return {"ok": True, "vehicle": vehicle, "matches": out_matches}


# ---------------------------------------------------------------------------
# Staff leaderboard — advisor extra feature
# ---------------------------------------------------------------------------

@app.get("/api/staff/leaderboard")
def staff_leaderboard():
    graph = _need_graph()
    return JSONResponse(G.staff_leaderboard(graph))


# ---------------------------------------------------------------------------
# Trade-in valuation — "what will you give me for my old car?"
# ---------------------------------------------------------------------------

class TradeInIn(BaseModel):
    make: str = ""
    model: str = ""
    year: int = 2020
    mileage_miles: int = 0
    mileage_km: int = 0  # legacy alias, read as miles when mileage_miles is 0
    condition: str = "good"  # excellent | good | fair | poor


@app.post("/api/tradein/valuate")
def tradein_valuate(body: TradeInIn):
    miles = body.mileage_miles or body.mileage_km
    res = G.valuate_tradein(body.make, body.model, body.year,
                            miles, body.condition)
    if res.get("error"):
        return JSONResponse(res, status_code=422)
    return JSONResponse(res)


# ---------------------------------------------------------------------------
# Test-drive booking
# ---------------------------------------------------------------------------

class TestDriveIn(BaseModel):
    customer_phone: str
    customer_name: str = ""
    stock_no: str = ""
    date: str = ""        # YYYY-MM-DD
    time_slot: str = ""   # one of G.TESTDRIVE_SLOTS


@app.get("/api/testdrive/slots")
def testdrive_slots():
    return {"slots": G.TESTDRIVE_SLOTS}


@app.post("/api/testdrive/book")
def testdrive_book(body: TestDriveIn):
    graph = _need_graph()
    res = G.book_testdrive(graph, body.customer_phone.strip(),
                           body.customer_name.strip() or body.customer_phone.strip(),
                           body.stock_no.strip(), body.date.strip(),
                           body.time_slot.strip())
    if not res.get("ok"):
        return JSONResponse(res, status_code=409)
    return JSONResponse(res)


@app.get("/api/testdrive/list")
def testdrive_list():
    graph = _need_graph()
    return {"bookings": G.list_testdrives(graph)}


# ---------------------------------------------------------------------------
# Financing pre-check (EMI)
# ---------------------------------------------------------------------------

class FinanceIn(BaseModel):
    price: float = 28000
    down_payment: float = 5600
    months: int = 60
    annual_rate_pct: float = 8.9


@app.post("/api/finance/quote")
def finance_quote(body: FinanceIn):
    return JSONResponse(G.finance_quote(body.price, body.down_payment,
                                        body.months, body.annual_rate_pct))


# ---------------------------------------------------------------------------
# Service reminders — "when is my car's service due?"
# ---------------------------------------------------------------------------

@app.get("/api/service/due")
def service_due():
    graph = _need_graph()
    return JSONResponse(G.service_due(graph))


# ---------------------------------------------------------------------------
# "Brain remembers" — full customer memory card
# ---------------------------------------------------------------------------

@app.get("/api/memory/{phone}")
def customer_memory(phone: str):
    graph = _need_graph()
    res = G.customer_memory(graph, phone.strip())
    if res.get("error"):
        return JSONResponse(res, status_code=404)
    return JSONResponse(res)


# ---------------------------------------------------------------------------
# n8n webhook alerts for broken promises / missed callbacks
# ---------------------------------------------------------------------------

@app.post("/api/promises/{pr_id}/alert")
def promise_alert(pr_id: str):
    graph = _need_graph()
    res = G.send_promise_alert(graph, pr_id, tz=_ws_tz())
    if not res.get("ok"):
        return JSONResponse(res, status_code=404 if "not found" in str(res.get("error", "")) else 502)
    return JSONResponse(res)


@app.post("/api/callbacks/{cb_id}/alert")
def callback_alert(cb_id: str):
    graph = _need_graph()
    res = G.send_callback_alert(graph, cb_id, tz=_ws_tz())
    if not res.get("ok"):
        return JSONResponse(res, status_code=404 if "not found" in str(res.get("error", "")) else 502)
    return JSONResponse(res)


# ---------------------------------------------------------------------------
# Alert Log — audit trail of every escalation attempt (newest first)
# ---------------------------------------------------------------------------

@app.get("/api/alerts")
def get_alerts(limit: int = 50):
    graph = _need_graph()
    pending = G.pending_drafts(graph)
    return {"alerts": G.list_alerts(graph, max(1, min(int(limit), 200))),
            # The manager seeing the pending draft matters more than the
            # approval itself: count + list ride in every response.
            "pending_drafts": {
                "count": len(pending),
                "items": [{"id": a["id"],
                           "customer_name": a.get("customer_name"),
                           "approver": a.get("approver") or "Manager",
                           "backup_approver": a.get("backup_approver") or "",
                           "approval_window_min":
                               a.get("approval_window_min") or 0,
                           "approval_due_at": a.get("approval_due_at") or 0,
                           "escalated_to_backup_at":
                               a.get("escalated_to_backup_at") or 0,
                           "claimed_by": a.get("claimed_by") or "",
                           "after_hours_held":
                               a.get("after_hours_held") or 0}
                          for a in pending]},
            "settings": G.get_workspace_settings(graph),
            "email_channel": mailer.channel_name(),
            "workspace": _current_slug()}


@app.post("/api/alerts/approval-sweep")
def approval_sweep():
    """Move recovery drafts whose manager approval window expired to the
    named backup approver (15 min same-day promise, 30 next-day), or
    hold them after hours per the workspace rule. Idempotent; every
    move is written to the Alert Log."""
    graph = _need_graph()
    return {"ok": True, **G.approval_sweep(graph, tz=_ws_tz())}


class ClaimIn(BaseModel):
    claimed_by: str = ""


@app.post("/api/alerts/{al_id}/claim")
def claim_alert(al_id: str, body: ClaimIn):
    """Ownership claim: whoever touches the draft owns it, by name, so
    the customer is never double-texted."""
    graph = _need_graph()
    updated, err = G.claim_alert(graph, al_id, body.claimed_by)
    if err:
        code = 404 if err == "alert not found" else 409
        return JSONResponse({"ok": False, "error": err}, status_code=code)
    return {"ok": True, "alert": updated}


# ---------------------------------------------------------------------------
# Staff promise quick-capture — "I'll call Ahmed back at 3"
# ---------------------------------------------------------------------------

class StaffCaptureIn(BaseModel):
    text: str
    staff: str = ""            # who is typing (the owner unless named in text)
    confirm: bool = False      # False = parse preview only, nothing saved
    # Editable preview fields, sent back on confirm:
    customer_name: str = ""
    customer_phone: str = ""
    promise_text: str = ""
    deadline_local: str = ""   # 'YYYY-MM-DDTHH:MM' in the workspace timezone
    kind: str = ""             # 'callback' | 'promise' (from the preview)
    force: bool = False        # explicit "log anyway" past the duplicate guard


@app.get("/api/staff/context")
def staff_context():
    """Team members + customers for the quick-capture pickers."""
    graph = _need_graph()
    return {"staff": G.list_staff(graph), "customers": G.list_customers(graph),
            "timezone": str(_ws_tz())}


@app.post("/api/staff/promise-capture")
def staff_promise_capture(body: StaffCaptureIn):
    """Capture a promise from one plain staff sentence.

    confirm=False returns an editable preview (customer, owner, deadline,
    promise wording, and anything still missing) and saves nothing.
    confirm=True creates the promise — plus a linked callback when the
    sentence is a callback commitment — through the same machinery as
    the forms, escalating immediately if the deadline already passed."""
    import time as _t
    graph = _need_graph()
    tz = _ws_tz()
    staff_rows = G.list_staff(graph)
    staff_names = [s["name"] for s in staff_rows if s.get("name")]
    default_staff = body.staff.strip() or (staff_names[0] if staff_names else "")
    parsed = agents.parse_staff_promise(body.text, tz, G.list_customers(graph),
                                        staff_names, default_staff)
    preview = {
        "kind": parsed["kind"],
        "customer_name": parsed["customer_name"],
        "customer_phone": parsed["customer_phone"],
        "customer_known": parsed["customer_known"],
        "owner": parsed["owner"],
        "promise_text": parsed["promise_text"],
        "topic": parsed["topic"],
        "deadline_local": (timeutil.fmt_ms(timeutil.to_ms(parsed["deadline"]), tz)
                           if parsed["deadline"] else ""),
        "deadline_input": (parsed["deadline"].strftime("%Y-%m-%dT%H:%M")
                           if parsed["deadline"] else ""),
        "deadline_label": parsed["deadline_label"],
        "rolled_from_local": (timeutil.fmt_ms(
            timeutil.to_ms(parsed["rolled_from"]), tz)
            if parsed["rolled_from"] else ""),
        "missing": parsed["missing"],
        "timezone": str(tz),
    }
    if not body.confirm:
        return {"ok": True, "preview": preview}

    # Confirm: the (possibly edited) preview fields are the truth.
    customer_name = body.customer_name.strip() or parsed["customer_name"]
    customer_phone = body.customer_phone.strip() or parsed["customer_phone"]
    promise_text = body.promise_text.strip() or parsed["promise_text"]
    owner = body.staff.strip() or parsed["owner"] or default_staff
    kind = body.kind.strip() or parsed["kind"]
    local_dt = timeutil.parse_local(body.deadline_local, tz)
    if local_dt is not None:
        deadline_ms = timeutil.to_ms(local_dt)
    elif parsed["deadline"] is not None:
        deadline_ms = timeutil.to_ms(parsed["deadline"])
    else:
        return JSONResponse(
            {"ok": False, "error": "a deadline is required — pick a date and time",
             "preview": preview}, status_code=400)
    if not customer_name:
        return JSONResponse(
            {"ok": False, "error": "a customer name is required",
             "preview": preview}, status_code=400)

    resp = {"ok": True, "kind": kind, "customer_name": customer_name,
            "customer_phone": customer_phone, "owner": owner,
            "promise_text": promise_text,
            "deadline_at_local": timeutil.fmt_ms(deadline_ms, tz),
            "timezone": str(tz)}
    if kind == "callback":
        cb_id, cb_created = G.add_callback_ex(
            graph, customer_phone, customer_name, owner,
            parsed["topic"] or "Callback promised by staff", deadline_ms,
            force=body.force)
        pr_id, pr_created = G.add_promise_ex(
            graph, customer_phone, customer_name, owner,
            promise_text, deadline_ms, source="staff-chat", callback_id=cb_id,
            force=body.force)
        resp["callback_id"] = cb_id
        resp["id"] = pr_id
        resp["duplicate"] = not (cb_created or pr_created)
        if deadline_ms <= int(_t.time() * 1000):
            try:
                resp["alert"] = G.send_callback_alert(graph, cb_id, tz=tz)
                resp["escalated"] = True
            except Exception:
                resp["escalated"] = False
    else:
        pr_id, pr_created = G.add_promise_ex(
            graph, customer_phone, customer_name, owner,
            promise_text, deadline_ms, source="staff-chat", force=body.force)
        resp["id"] = pr_id
        resp["duplicate"] = not pr_created
        if deadline_ms <= int(_t.time() * 1000):
            try:
                resp["alert"] = G.send_promise_alert(graph, pr_id, tz=tz)
                resp["escalated"] = True
            except Exception:
                resp["escalated"] = False
    return resp


# ---------------------------------------------------------------------------
# Pilot report — the one page that shows what the pilot saved
# ---------------------------------------------------------------------------

@app.get("/api/report/pilot")
def pilot_report():
    graph = _need_graph()
    rep = G.pilot_report(graph, tz=_ws_tz())
    rep["workspace_name"] = _dealer_brand()
    rep["workspace"] = _current_slug()
    return JSONResponse(rep)


# ---------------------------------------------------------------------------
# Workspace timezone setting
# ---------------------------------------------------------------------------

class TimezoneIn(BaseModel):
    timezone: str


@app.post("/api/workspace/timezone")
def set_timezone(body: TimezoneIn):
    """Change the workspace timezone. Real workspaces persist it (the
    request's session selects the workspace); the public demo keeps the
    change until the next reseed, and says so."""
    slug = _current_slug()
    tz_name, err = accounts.set_workspace_timezone(slug, body.timezone)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    return {"ok": True, "timezone": tz_name, "workspace": slug,
            "note": ("Demo timezone changed — it resets when the demo "
                     "data is reset." if slug == "demo" else
                     "Workspace timezone saved.")}


# ---------------------------------------------------------------------------
# Approval settings — named manager, named backup, after-hours rule
# ---------------------------------------------------------------------------

class ApprovalSettingsIn(BaseModel):
    manager_name: str = ""
    backup_approver: str = ""
    after_hours_rule: str = "morning_owner"  # | "backup_approves"
    after_hours_start: int = 20
    morning_owner: str = ""
    service_rings_from: str = "07:30"
    list_ready_by: str = "08:30"
    doors_open: str = "09:00"
    sweep_time: str = "10:00"


@app.get("/api/workspace/settings")
def get_settings():
    graph = _need_graph()
    return {"ok": True, "settings": G.get_workspace_settings(graph),
            "staff": G.list_staff(graph), "workspace": _current_slug(),
            "timezone": str(_ws_tz())}


@app.post("/api/workspace/settings")
def save_settings(body: ApprovalSettingsIn):
    """Name the manager and the backup approver (the desk person not in
    the deal, named at shift start) and pick the after-hours rule:
    hold for the morning's first owner, or the backup approves that
    night."""
    graph = _need_graph()
    settings = G.set_workspace_settings(
        graph, body.dict(exclude_unset=True))
    return {"ok": True, "settings": settings,
            "note": ("Demo workspace: settings apply right away and "
                     "reset with the demo data."
                     if _current_slug() == "demo" else
                     "Approval settings saved.")}


# ---------------------------------------------------------------------------
# Morning Board — the whiteboard the whole floor can see (TroyD/Alex)
# ---------------------------------------------------------------------------

@app.get("/api/morning-board")
def get_morning_board(at: str = ""):
    """Morning list ready before doors: first three calls on top, a
    column per person, every card carrying a name and a promised
    time. `at=HH:MM` previews the board at that local time today
    (labelled preview) so the 08:30 list and the 10:00 untouched
    strip can be seen without waiting for the clock."""
    graph = _need_graph()
    return G.morning_board(graph, _ws_tz(), at_hhmm=at or None)


class MorningReassignIn(BaseModel):
    kind: str = ""
    id: str = ""
    to_name: str = ""
    by_name: str = ""


@app.post("/api/morning-board/reassign")
def morning_reassign(body: MorningReassignIn):
    """The morning owner moves a card to a named person. Recorded in
    the Alert Log; an empty name is refused."""
    graph = _need_graph()
    updated, err = G.morning_reassign(graph, body.kind, body.id,
                                      body.to_name, body.by_name)
    if err:
        code = 404 if err == "card not found" else 400
        return JSONResponse({"ok": False, "error": err}, status_code=code)
    return {"ok": True, "card": updated}


# ---------------------------------------------------------------------------
# Recovery draft approval + sending
# ---------------------------------------------------------------------------

class ApproveIn(BaseModel):
    approved_by: str = "Manager"


class SendIn(BaseModel):
    to_email: str = ""
    sent_by: str = "Manager"


@app.post("/api/alerts/{al_id}/approve")
def approve_alert(al_id: str, body: ApproveIn):
    import time as _t
    graph = _need_graph()
    alert = G.get_alert(graph, al_id)
    if not alert:
        return JSONResponse({"ok": False, "error": "alert not found"},
                            status_code=404)
    if not alert.get("recovery_draft"):
        return JSONResponse({"ok": False,
                             "error": "this alert has no recovery draft"},
                            status_code=400)
    approver_name = body.approved_by.strip() or "Manager"
    claimed_by = (alert.get("claimed_by") or "").strip()
    if claimed_by and claimed_by.lower() != approver_name.lower():
        return JSONResponse(
            {"ok": False,
             "error": f"claimed by {claimed_by} — only {claimed_by} can "
                      f"approve or send this draft"},
            status_code=409)
    fields = {
        "approval_status": "approved",
        "approved_at": int(_t.time() * 1000),
        "approved_by": approver_name}
    if not claimed_by:
        # Whoever touches it owns it: approving claims the draft.
        fields["claimed_by"] = approver_name
        fields["claimed_at"] = int(_t.time() * 1000)
    updated = G.update_alert(graph, al_id, fields)
    return {"ok": True, "alert": updated,
            "email_channel": mailer.channel_name(),
            "workspace": _current_slug()}


@app.post("/api/alerts/{al_id}/send")
def send_alert(al_id: str, body: SendIn):
    """Send an APPROVED recovery draft by email.

    Demo workspace: never emails anyone — records the honest
    'demo_would_send' state. Real workspace: sends only when an SMTP
    channel is configured and a valid customer email is given; the
    alert is marked sent only when the SMTP server accepted it."""
    import time as _t
    graph = _need_graph()
    alert = G.get_alert(graph, al_id)
    if not alert:
        return JSONResponse({"ok": False, "error": "alert not found"},
                            status_code=404)
    if alert.get("approval_status") != "approved":
        return JSONResponse(
            {"ok": False, "error": "approve the draft before sending"},
            status_code=400)
    if alert.get("send_status") == "sent":
        return {"ok": True, "alert": alert, "already_sent": True}
    claimed_by = (alert.get("claimed_by") or "").strip()
    sender_name = body.sent_by.strip() or "Manager"
    if claimed_by and claimed_by.lower() != sender_name.lower():
        return JSONResponse(
            {"ok": False,
             "error": f"claimed by {claimed_by} — only {claimed_by} can "
                      f"approve or send this draft"},
            status_code=409)
    slug = _current_slug()
    if slug == "demo":
        updated = G.update_alert(graph, al_id, {
            "send_status": "demo_would_send",
            "send_channel": "demo",
            "send_note": ("Demo workspace — no real email was sent. In a "
                          "real workspace this sends by email once an "
                          "email channel is connected.")})
        return {"ok": True, "alert": updated, "sent": False, "demo": True}
    to_email = body.to_email.strip() or alert.get("customer_email") or ""
    if not mailer.valid_email(to_email):
        return JSONResponse(
            {"ok": False,
             "error": "a valid customer email address is required to send"},
            status_code=400)
    brand = _dealer_brand()
    subject = f"An update from {brand}"
    sent, note = mailer.send_email(to_email, subject,
                                   alert.get("recovery_draft") or "")
    if sent:
        updated = G.update_alert(graph, al_id, {
            "send_status": "sent", "sent_at": int(_t.time() * 1000),
            "send_channel": "email", "send_note": "",
            "customer_email": to_email})
        return {"ok": True, "alert": updated, "sent": True}
    updated = G.update_alert(graph, al_id, {
        "send_status": "send_failed", "send_channel": "email",
        "send_note": note, "customer_email": to_email})
    return JSONResponse(
        {"ok": False, "error": note, "alert": updated,
         "email_channel": mailer.channel_name()},
        status_code=502 if mailer.smtp_configured() else 409)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8125")))
