"""In-memory graph fallback for serverless (Vercel).

When redislite/FalkorDB cannot run (e.g. Vercel serverless blocks the
redis-server binary), the app falls back to this pure-Python store so the
demo still works. Same data model, same helper-function interface.

All data is FICTIONAL demo data (mirrors app/seed.py).
"""
import time
import uuid


def normalize_phone(phone):
    """Canonical phone identity: 0300... and +92300... are one customer.
    Pakistan mobile (03xxxxxxxxx / 92xxxxxxxxxx) -> +92..., US 10-digit
    or 1+10-digit -> +1..., 00 international prefix -> +, any other
    +-prefixed number keeps its country code. Short/test strings are
    returned trimmed unchanged so genuinely different numbers never merge."""
    raw = str(phone or "").strip()
    if not raw:
        return ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.startswith("+"):
        return "+" + digits if digits else raw
    if digits.startswith("00") and len(digits) > 4:
        return "+" + digits[2:]
    if len(digits) == 11 and digits.startswith("03"):
        return "+92" + digits[1:]
    if len(digits) == 12 and digits.startswith("92"):
        return "+" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if len(digits) == 10 and digits[0] in "23456789":
        return "+1" + digits
    return raw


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


def _veh_dict(n):
    """Flatten a Vehicle node to the public vehicle dict shape."""
    p = n["props"]
    return {"stock_no": p.get("stock_no"), "make": p.get("make"),
            "model": p.get("model"), "year": p.get("year"),
            "price": p.get("price"), "colour": p.get("colour"),
            "body_type": p.get("body_type"), "status": p.get("status"),
            "mileage": p.get("mileage"), "title_status": p.get("title_status")}


class MemoryGraph:
    """Pure-Python property graph. Nodes are dicts: {id, labels, props}.
    Relationships are dicts: {from_id, to_id, type}."""

    def __init__(self, seed_demo=True):
        self._nodes = {}  # id -> {labels: [...], props: {...}}
        self._rels = []   # [{from, to, type}]
        self._next_id = 1
        if seed_demo:
            self._seed()

    def _add_node(self, labels, props):
        props = dict(props)
        for _k in ("phone", "customer_phone"):
            if props.get(_k):
                props[_k] = normalize_phone(props[_k])
        nid = self._next_id
        self._next_id += 1
        self._nodes[nid] = {"labels": labels if isinstance(labels, list) else [labels],
                            "props": dict(props)}
        return nid

    def _add_rel(self, from_id, to_id, rel_type):
        self._rels.append({"from": from_id, "to": to_id, "type": rel_type})

    def _find(self, label=None, **props):
        out = []
        for nid, n in self._nodes.items():
            if label and label not in n["labels"]:
                continue
            if all((normalize_phone(n["props"].get(k)) == normalize_phone(v)
                    if k in ("phone", "customer_phone")
                    else n["props"].get(k) == v)
                   for k, v in props.items()):
                out.append((nid, n))
        return out

    def _related(self, nid, rel_type, direction="out", label=None):
        out = []
        for r in self._rels:
            if direction == "out" and r["from"] != nid:
                continue
            if direction == "in" and r["to"] != nid:
                continue
            if r["type"] != rel_type:
                continue
            other = r["to"] if direction == "out" else r["from"]
            n = self._nodes.get(other)
            if n and (not label or label in n["labels"]):
                out.append((other, n))
        return out

    # -- public API used by graph.py helpers ---------------------------------

    def find_customer_by_phone(self, phone):
        phone = normalize_phone(phone)
        found = self._find("Customer", phone=phone)
        if not found:
            return None
        _, n = found[0]
        p = n["props"]
        return {"name": p.get("name"), "budget": p.get("budget"),
                "segment": p.get("segment"), "phone": phone,
                "pref_colour": p.get("pref_colour"),
                "pref_body_type": p.get("pref_body_type"),
                "pref_transmission": p.get("pref_transmission")}

    def update_customer_preferences(self, phone, name, budget=None,
                                    colour=None, body_type=None,
                                    transmission=None):
        phone = normalize_phone(phone)
        """Persist stated budget/preferences on the customer record so
        Customer Notes and the next turn agree (review 2026-12-30:
        Budget $0 / Preferences empty after the customer stated both)."""
        found = self._find("Customer", phone=phone)
        if found:
            _, n = found[0]
        else:
            nid = self._add_node("Customer", {"phone": phone, "name": name,
                                              "segment": "new"})
            n = self._nodes[nid]
        props = n["props"]
        if name and not props.get("name"):
            props["name"] = name
        if budget:
            props["budget"] = int(budget)
        if colour:
            props["pref_colour"] = colour
        if body_type:
            props["pref_body_type"] = body_type
        if transmission:
            props["pref_transmission"] = transmission
        return self.find_customer_by_phone(phone)

    def customer_history(self, phone, limit=5):
        phone = normalize_phone(phone)
        found = self._find("Customer", phone=phone)
        if not found:
            return {"conversations": [], "tickets": []}
        nid, _ = found[0]
        convs = []
        for _, n in self._related(nid, "HAD", "out", "Conversation"):
            p = n["props"]
            convs.append({"timestamp": p.get("timestamp"), "summary": p.get("summary"),
                          "intent": p.get("intent")})
        convs.sort(key=lambda c: c["timestamp"] or 0, reverse=True)
        tickets = []
        for _, n in self._related(nid, "REPORTED", "out", "Ticket"):
            p = n["props"]
            tickets.append({"id": p.get("id"), "issue": p.get("issue"),
                            "status": p.get("status"), "priority": p.get("priority")})
        return {"conversations": convs[:limit], "tickets": tickets[:limit]}

    def vehicles_in_budget(self, budget, limit=5, body_type=None, colour=None,
                           max_mileage=None, title_status=None):
        out = []
        for _, n in self._find("Vehicle"):
            p = n["props"]
            if p.get("status") != "available":
                continue
            if (p.get("price") or 0) > budget:
                continue
            if body_type and (p.get("body_type") or "").lower() != body_type.lower():
                continue
            if colour and (p.get("colour") or "").lower() != colour.lower():
                continue
            if max_mileage and (p.get("mileage") or 0) > int(max_mileage):
                continue
            if title_status and (p.get("title_status") or "").lower() != title_status.lower():
                continue
            out.append(_veh_dict(n))
        out.sort(key=lambda v: v["price"] or 0, reverse=True)
        return out[:limit]

    # -- callbacks / promises / ticket stages (new features) ------------------

    def _open_duplicate(self, label, phone, name, text, deadline):
        """Existing OPEN record identical to the one about to be added
        (same customer, same wording, same deadline) — mirrors the
        duplicate guard in app/graph.py so direct calls dedupe too."""
        import re as _re

        def norm(t):
            t = _re.sub(r"\(\s*(cb|pr)-[0-9a-z\-]+\s*\)", " ", str(t or "").lower())
            return " ".join(_re.sub(r"[^a-z0-9]+", " ", t).split())

        def ckey(p, n):
            p = str(p or "").strip()
            return ("p:" + normalize_phone(p)) if p \
                else "n:" + norm(n)

        text_key = "topic" if label == "Callback" else "promise"
        due_key = "promised_at" if label == "Callback" else "deadline_at"
        generic_topics = {"", "callback requested in chat",
                          "callback promised by staff", "callback",
                          "callback request", "call back", "follow up call",
                          "followup call"}
        now = int(time.time() * 1000)
        for _, n in self._find(label):
            p = n["props"]
            if p.get("status") == "done":
                continue
            if ckey(p.get("customer_phone"), p.get("customer_name")) != ckey(phone, name):
                continue
            if label == "Callback":
                # A generic topic ("call me back at 3") matches a
                # specific one ("…about the SUV") for the same
                # customer + deadline; two specific topics never do.
                if not (norm(p.get(text_key)) == norm(text)
                        or norm(p.get(text_key)) in generic_topics
                        or norm(text) in generic_topics):
                    continue
            elif norm(p.get(text_key)) != norm(text):
                continue
            due = int(p.get(due_key) or 0)
            if abs(due - int(deadline or 0)) < 3600 * 1000 or (due <= now and int(deadline or 0) <= now):
                return p.get("id")
        return None

    def add_callback(self, customer_phone, customer_name, staff, topic, promised_at,
                     force=False):
        customer_phone = normalize_phone(customer_phone)
        # force = the user's explicit "log anyway" past the guard.
        dup = None if force else self._open_duplicate(
            "Callback", customer_phone, customer_name,
                                   topic, promised_at)
        if dup:
            return dup
        cb_id = f"CB-{time.time_ns() // 1000}"
        self._add_node("Callback", {"id": cb_id, "customer_phone": customer_phone,
                                    "customer_name": customer_name, "staff": staff,
                                    "topic": topic, "promised_at": promised_at,
                                    "created_at": int(time.time() * 1000),
                                    "status": "pending"})
        return cb_id

    def list_callbacks(self):
        now = int(time.time() * 1000)
        out = []
        for _, n in self._find("Callback"):
            p = dict(n["props"])
            if p.get("status") == "pending" and (p.get("promised_at") or 0) < now:
                p["overdue"] = True
                p["overdue_ms"] = now - p["promised_at"]
            else:
                p["overdue"] = False
                p["due_in_ms"] = max(0, (p.get("promised_at") or 0) - now)
            out.append(p)
        out.sort(key=lambda c: (c["status"] != "pending", c.get("promised_at") or 0))
        return out

    def complete_callback(self, cb_id):
        found = self._find("Callback", id=cb_id)
        if not found:
            return None
        _, n = found[0]
        now = int(time.time() * 1000)
        n["props"]["status"] = "done"
        n["props"]["done_at"] = now
        n["props"]["done_on_time"] = now <= (n["props"].get("promised_at") or 0)
        return dict(n["props"])

    def callback_stats(self):
        cbs = self.list_callbacks()
        total = len(cbs)
        done = [c for c in cbs if c["status"] == "done"]
        on_time = [c for c in done if c.get("done_on_time")]
        overdue_now = [c for c in cbs if c.get("overdue")]
        # Denominator = done + overdue pending (mirrors app/graph.py).
        denom = len(done) + len(overdue_now)
        return {"total": total, "done": len(done),
                "on_time": len(on_time),
                "compliance_pct": round(100 * len(on_time) / denom, 1) if denom else 100.0,
                "overdue_now": len(overdue_now)}

    def add_promise(self, customer_phone, customer_name, staff, promise, deadline_at,
                    source=None, callback_id=None, force=False):
        customer_phone = normalize_phone(customer_phone)
        if callback_id:
            # One tracked promise per callback, even if a repeat ask
            # reworded it ("…about the SUV").
            for _, n in self._find("Promise", callback_id=callback_id):
                if n["props"].get("status") != "done":
                    return n["props"].get("id")
        # force = the user's explicit "log anyway" past the guard.
        dup = None if force else self._open_duplicate(
            "Promise", customer_phone, customer_name, promise, deadline_at)
        if dup:
            return dup
        pr_id = f"PR-{time.time_ns() // 1000}"
        self._add_node("Promise", {"id": pr_id, "customer_phone": customer_phone,
                                   "customer_name": customer_name, "staff": staff,
                                   "promise": promise, "deadline_at": deadline_at,
                                   "created_at": int(time.time() * 1000),
                                   "status": "pending",
                                   "source": source or "",
                                   "callback_id": callback_id or ""})
        return pr_id

    def list_promises(self):
        now = int(time.time() * 1000)
        out = []
        for _, n in self._find("Promise"):
            p = dict(n["props"])
            p["done_on_time"] = bool(p.get("status") == "done"
                                     and p.get("done_at")
                                     and p["done_at"] <= (p.get("deadline_at") or 0))
            if p.get("status") == "pending" and (p.get("deadline_at") or 0) < now:
                p["overdue"] = True
                p["overdue_ms"] = now - p["deadline_at"]
            else:
                p["overdue"] = False
                p["due_in_ms"] = max(0, (p.get("deadline_at") or 0) - now)
            out.append(p)
        out.sort(key=lambda c: (c["status"] != "pending", c.get("deadline_at") or 0))
        return out

    def complete_promise(self, pr_id):
        found = self._find("Promise", id=pr_id)
        if not found:
            return None
        _, n = found[0]
        n["props"]["status"] = "done"
        n["props"]["done_at"] = int(time.time() * 1000)
        return dict(n["props"])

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

    def list_tickets(self):
        out = []
        for nid, n in self._nodes.items():
            if "Ticket" not in n["labels"]:
                continue
            p = dict(n["props"])
            # find owning customer
            owner = {"name": "", "phone": ""}
            for r in self._rels:
                if r["type"] == "REPORTED" and r["to"] == nid:
                    cn = self._nodes.get(r["from"])
                    if cn:
                        owner = {"name": cn["props"].get("name", ""),
                                 "phone": cn["props"].get("phone", "")}
                        break
            p["customer_name"] = owner["name"]
            p["customer_phone"] = owner["phone"]
            p.setdefault("stage", "received")
            out.append(p)
        return out

    def advance_ticket(self, ticket_id):
        found = self._find("Ticket", id=ticket_id)
        if not found:
            return None
        nid, n = found[0]
        stages = self.TICKET_STAGES
        cur = n["props"].get("stage") or "received"
        try:
            idx = stages.index(cur)
        except ValueError:
            idx = 0
        nxt = stages[min(idx + 1, len(stages) - 1)]
        n["props"]["stage"] = nxt
        if nxt == "ready":
            n["props"]["status"] = "resolved"
        # customer name for the message
        name = "there"
        for r in self._rels:
            if r["type"] == "REPORTED" and r["to"] == nid:
                cn = self._nodes.get(r["from"])
                if cn:
                    name = cn["props"].get("name", "there")
                break
        msg = self.STAGE_MESSAGES[nxt].format(
            name=name, issue=n["props"].get("issue", ""), id=ticket_id)
        return {"id": ticket_id, "stage": nxt, "stages": stages,
                "customer_message": msg}

    def find_policy(self, keyword):
        kw = (keyword or "").lower()
        out = []
        for _, n in self._find("Policy"):
            p = n["props"]
            topic = str(p.get("topic", "")).lower()
            content = str(p.get("content", "")).lower()
            if kw in topic or kw in content:
                out.append({"topic": p.get("topic"), "content": p.get("content")})
        return out[:3]

    def churn_risk_customers(self, limit=5):
        out = []
        for nid, n in self._find("Customer"):
            p = n["props"]
            open_high = 0
            for _, t in self._related(nid, "REPORTED", "out", "Ticket"):
                tp = t["props"]
                if tp.get("status") != "resolved" and tp.get("priority") == "high":
                    open_high += 1
            if open_high > 0:
                out.append({"name": p.get("name"), "phone": p.get("phone"),
                            "segment": p.get("segment"), "open_tickets": open_high})
        out.sort(key=lambda c: c["open_tickets"], reverse=True)
        return out[:limit]

    # -- neighborhood graph / smart match / leaderboard (new features) --------

    def list_vehicles(self):
        out = []
        for _, n in self._find("Vehicle"):
            p = dict(n["props"])
            out.append(p)
        out.sort(key=lambda v: v.get("stock_no", ""))
        return out

    def add_vehicle(self, stock_no, make, model, year, price, colour, body_type,
                    status="available", mileage=None, title_status=None):
        self._add_node("Vehicle", {"stock_no": stock_no, "make": make, "model": model,
                                   "year": year, "price": price, "colour": colour,
                                   "body_type": body_type, "status": status,
                                   "mileage": int(mileage or 0),
                                   "title_status": (title_status or "clean").lower()})
        return stock_no

    def neighborhood(self, phone):
        phone = normalize_phone(phone)
        """Customer-centered subgraph for vis.js: nodes + edges."""
        found = self._find("Customer", phone=phone)
        if not found:
            return {"nodes": [], "edges": [], "error": "customer not found"}
        c_nid, c_node = found[0]
        cp = c_node["props"]
        nodes, edges = [], []
        seen = set()

        def add_node(key, ntype, label, detail):
            if key in seen:
                return
            seen.add(key)
            nodes.append({"id": key, "group": ntype, "label": label, "title": detail})

        def add_edge(frm, to, label):
            edges.append({"from": frm, "to": to, "label": label})

        c_key = f"c:{phone}"
        add_node(c_key, "customer", cp.get("name") or phone,
                 f"Customer: {cp.get('name')}<br>Phone: {phone}<br>"
                 f"Budget: ${(cp.get('budget') or 0):,}<br>Customer type: {_segment_label(cp.get('segment'))}")
        # Only include nodes directly related to this customer
        related_nids = set()
        for r in self._rels:
            if r["from"] == c_nid:
                related_nids.add(r["to"])
            elif r["to"] == c_nid:
                related_nids.add(r["from"])
        for nid in related_nids:
            n = self._nodes.get(nid)
            if not n:
                continue
            p = n["props"]
            labels = n["labels"]
            key = None
            if "Vehicle" in labels:
                key = f"v:{p.get('stock_no')}"
                add_node(key, "vehicle",
                         f"{p.get('make')} {p.get('model')}",
                         f"{p.get('year')} {p.get('make')} {p.get('model')}<br>"
                         f"${(p.get('price') or 0):,} · {(p.get('mileage') or 0):,} miles · "
                         f"{p.get('title_status') or ''} title · {p.get('colour')} · {p.get('body_type')}<br>"
                         f"Status: {_plain_words(p.get('status'))}")
            elif "Ticket" in labels:
                key = f"t:{p.get('id')}"
                add_node(key, "ticket", f"🎫 {p.get('id')}",
                         f"Service ticket {p.get('id')}: {p.get('issue')}<br>"
                         f"Status: {_plain_words(p.get('status'))} · Priority: {_priority_label(p.get('priority'))} · Stage: {_stage_label(p.get('stage'))}")
            elif "Conversation" in labels:
                key = f"cv:{nid}"
                add_node(key, "conversation",
                         f"💬 {(p.get('summary') or '')[:28]}",
                         f"Chat: {p.get('summary')}<br>Topic: {_convo_topic(p.get('intent'))}")
            elif "Callback" in labels:
                key = f"cb:{p.get('id')}"
                add_node(key, "callback", f"📞 {p.get('topic', '')[:24]}",
                         f"Callback: {p.get('topic')}<br>Staff: {p.get('staff')} · Status: {_plain_words(p.get('status'))}")
            elif "Promise" in labels:
                key = f"pr:{p.get('id')}"
                add_node(key, "promise", f"🤝 {(p.get('promise') or '')[:24]}",
                         f"Promise: {p.get('promise')}<br>Staff: {p.get('staff')} · Status: {_plain_words(p.get('status'))}")
        # edges: only rels touching the customer
        for r in self._rels:
            if r["from"] != c_nid and r["to"] != c_nid:
                continue
            frm_n = self._nodes.get(r["from"])
            to_n = self._nodes.get(r["to"])
            if not frm_n or not to_n:
                continue
            f_key = self._node_key(r["from"], frm_n)
            t_key = self._node_key(r["to"], to_n)
            if f_key and t_key and f_key in seen and t_key in seen:
                add_edge(f_key, t_key, r["type"])
        # link callbacks/promises to customer by phone (they have no graph rel)
        for nid, n in self._nodes.items():
            labels = n["labels"]
            if "Callback" not in labels and "Promise" not in labels:
                continue
            p = n["props"]
            if normalize_phone(p.get("customer_phone")) != phone:
                continue
            if "Callback" in labels:
                key = f"cb:{p.get('id')}"
                add_node(key, "callback", f"📞 {p.get('topic', '')[:24]}",
                         f"Callback: {p.get('topic')}<br>Staff: {p.get('staff')} · Status: {_plain_words(p.get('status'))}")
                add_edge(c_key, key, "OWES")
            else:
                key = f"pr:{p.get('id')}"
                add_node(key, "promise", f"🤝 {(p.get('promise') or '')[:24]}",
                         f"Promise: {p.get('promise')}<br>Staff: {p.get('staff')} · Status: {_plain_words(p.get('status'))}")
                add_edge(c_key, key, "PROMISED")
        return {"nodes": nodes, "edges": edges,
                "customer": {"name": cp.get("name"), "phone": phone}}

    def _node_key(self, nid, n):
        p = n["props"]
        labels = n["labels"]
        if "Customer" in labels:
            return f"c:{p.get('phone')}"
        if "Vehicle" in labels:
            return f"v:{p.get('stock_no')}"
        if "Ticket" in labels:
            return f"t:{p.get('id')}"
        if "Conversation" in labels:
            return f"cv:{nid}"
        if "Callback" in labels:
            return f"cb:{p.get('id')}"
        if "Promise" in labels:
            return f"pr:{p.get('id')}"
        return None

    def _key_to_nid(self, key):
        for nid, n in self._nodes.items():
            if self._node_key(nid, n) == key:
                return nid
        return None

    def smart_match(self, stock_no):
        """Rank customers for a vehicle: budget fit + past interest + engagement."""
        veh = None
        for _, n in self._find("Vehicle", stock_no=stock_no):
            veh = dict(n["props"])
            break
        if not veh:
            return {"vehicle": None, "matches": [], "error": "vehicle not found"}
        price = veh.get("price") or 0
        v_body = (veh.get("body_type") or "").lower()
        v_make = (veh.get("make") or "").lower()
        matches = []
        for nid, n in self._find("Customer"):
            p = n["props"]
            phone = p.get("phone")
            budget = p.get("budget") or 0
            # budget score (0-40)
            if not budget:
                b_score = 0
                b_reason = "budget not stated yet"
            elif price <= budget:
                b_score = 40
                b_reason = f"within budget (${budget:,})"
            elif price <= budget * 1.15:
                b_score = 20
                b_reason = f"slightly over budget (${budget:,})"
            else:
                b_score = 0
                b_reason = f"over budget (${budget:,})"
            # interest score (0-40): past views/interest in same body_type/make
            i_score, i_reasons = 0, []
            for _, vn in self._related(nid, "INTERESTED_IN", "out", "Vehicle"):
                vp = vn["props"]
                if (vp.get("body_type") or "").lower() == v_body and v_body:
                    i_score = max(i_score, 25)
                    i_reasons.append(f"interested in {vp.get('make')} {vp.get('model')} ({v_body})")
                if (vp.get("make") or "").lower() == v_make and v_make:
                    i_score = max(i_score, 15)
                    i_reasons.append(f"likes {veh.get('make')}")
            for _, vn in self._related(nid, "VIEWED", "out", "Vehicle"):
                vp = vn["props"]
                if (vp.get("body_type") or "").lower() == v_body and v_body:
                    i_score = max(i_score, 20)
                    i_reasons.append(f"viewed a {v_body} before")
                if (vp.get("make") or "").lower() == v_make and v_make:
                    i_score = max(i_score, 12)
                    i_reasons.append(f"viewed {veh.get('make')} before")
            # skip customers who already own this vehicle
            owns = any((vn["props"].get("stock_no") == stock_no)
                       for _, vn in self._related(nid, "OWNS", "out", "Vehicle"))
            if owns:
                continue
            # engagement score (0-20)
            convs = self._related(nid, "HAD", "out", "Conversation")
            e_score = 20 if convs else 0
            e_reason = f"{len(convs)} past conversation(s)" if convs else "no prior conversations"
            total = b_score + i_score + e_score
            if total <= 0:
                continue
            matches.append({
                "name": p.get("name"), "phone": phone,
                "budget": budget, "segment": p.get("segment"),
                "score": total,
                "reasons": list(dict.fromkeys([b_reason] + i_reasons + [e_reason])),
            })
        matches.sort(key=lambda m: m["score"], reverse=True)
        return {"vehicle": veh, "matches": matches[:8]}

    def staff_leaderboard(self):
        """Rank staff by on-time callbacks + kept promises."""
        now = int(time.time() * 1000)
        staff = {}

        def ensure(name, role=""):
            if name and name not in staff:
                staff[name] = {"name": name, "role": role,
                               "cb_total": 0, "cb_done": 0, "cb_on_time": 0,
                               "cb_overdue": 0,
                               "pr_total": 0, "pr_kept": 0, "pr_overdue": 0}
            return staff.get(name)

        for _, n in self._find("Staff"):
            ensure(n["props"].get("name"), n["props"].get("role"))
        for _, n in self._find("Callback"):
            p = n["props"]
            s = ensure(p.get("staff"))
            if not s:
                continue
            s["cb_total"] += 1
            if p.get("status") == "done":
                s["cb_done"] += 1
                if p.get("done_on_time"):
                    s["cb_on_time"] += 1
            elif (p.get("promised_at") or 0) < now:
                s["cb_overdue"] += 1
        for _, n in self._find("Promise"):
            p = n["props"]
            s = ensure(p.get("staff"))
            if not s:
                continue
            s["pr_total"] += 1
            if p.get("status") == "done":
                s["pr_kept"] += 1
            elif (p.get("deadline_at") or 0) < now:
                s["pr_overdue"] += 1
        board = []
        for s in staff.values():
            s["score"] = s["cb_on_time"] * 10 + s["pr_kept"] * 10 + s["cb_done"] * 2
            _den = s["cb_done"] + s.get("cb_overdue", 0)
            s["cb_due"] = _den  # callbacks that came due: done + still-overdue
            s["cb_compliance"] = round(100 * s["cb_on_time"] / _den, 1) if _den else None
            board.append(s)
        board.sort(key=lambda s: s["score"], reverse=True)
        return {"leaderboard": board}

    def record_conversation(self, phone, name, summary, intent):
        phone = normalize_phone(phone)
        found = self._find("Customer", phone=phone)
        if found:
            nid, _ = found[0]
        else:
            nid = self._add_node("Customer", {"phone": phone, "name": name, "segment": "new"})
        cid = self._add_node("Conversation", {"timestamp": int(time.time() * 1000),
                                              "summary": summary, "intent": intent})
        self._add_rel(nid, cid, "HAD")

    # -- alert log (audit trail for SLA escalations) --------------------------

    def record_alert(self, event, ref_id, customer_name, customer_phone, staff,
                     reason, outcome, http_status=0, message="", recovery_draft="",
                     approval=None):
        """Persist one escalation attempt. event: 'promise_overdue' |
        'callback_overdue'. outcome: 'webhook_sent' | 'webhook_preview' |
        'webhook_failed'. recovery_draft: customer-facing draft the manager
        approves before sending. approval: routing stamp (approver, named
        backup, window) — mirrors app/graph.py."""
        approval = approval or {}
        al_id = f"AL-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
        self._add_node("Alert", {"id": al_id, "event": event, "ref_id": ref_id,
                                 "customer_name": customer_name,
                                 "customer_phone": customer_phone,
                                 "staff": staff, "reason": reason,
                                 "outcome": outcome, "http_status": http_status,
                                 "message": message,
                                 "recovery_draft": recovery_draft or "",
                                 "approval_status": "pending" if recovery_draft else "",
                                 "approved_at": 0, "approved_by": "",
                                 "send_status": "not_sent", "sent_at": 0,
                                 "send_channel": "", "send_note": "",
                                 "customer_email": "",
                                 "approver": approval.get("approver") or "",
                                 "backup_approver": approval.get("backup_approver") or "",
                                 "approval_window_min": approval.get("approval_window_min") or 0,
                                 "approval_due_at": approval.get("approval_due_at") or 0,
                                 "escalated_to_backup_at": 0,
                                 "claimed_by": "", "claimed_at": 0,
                                 "after_hours_held": approval.get("after_hours_held") or 0,
                                 "created_at": int(time.time() * 1000)})
        return al_id

    def update_alert(self, al_id, fields):
        found = self._find("Alert", id=al_id)
        if not found:
            return None
        _, n = found[0]
        for k, v in (fields or {}).items():
            n["props"][k] = v
        return dict(n["props"])

    def list_customers(self):
        out = [{"name": n["props"].get("name") or "",
                "phone": n["props"].get("phone") or ""}
               for _, n in self._find("Customer")]
        out.sort(key=lambda c: c["name"])
        return out

    def list_staff(self):
        out = [{"name": n["props"].get("name") or "",
                "role": n["props"].get("role") or ""}
               for _, n in self._find("Staff")]
        out.sort(key=lambda s: s["name"])
        return out

    def list_alerts(self, limit=50):
        out = []
        for _, n in self._find("Alert"):
            a = dict(n["props"])
            a.setdefault("approval_status",
                         "pending" if a.get("recovery_draft") else "")
            a.setdefault("approved_at", 0)
            a.setdefault("approved_by", "")
            a.setdefault("send_status", "not_sent")
            a.setdefault("sent_at", 0)
            a.setdefault("send_channel", "")
            a.setdefault("send_note", "")
            a.setdefault("customer_email", "")
            a.setdefault("approver", "")
            a.setdefault("backup_approver", "")
            a.setdefault("approval_window_min", 0)
            a.setdefault("approval_due_at", 0)
            a.setdefault("escalated_to_backup_at", 0)
            a.setdefault("claimed_by", "")
            a.setdefault("claimed_at", 0)
            a.setdefault("after_hours_held", 0)
            out.append(a)
        out.sort(key=lambda a: a.get("created_at") or 0, reverse=True)
        return out[:limit]

    # -- test drives / service reminders / memory card (new features) ---------

    def book_testdrive(self, customer_phone, customer_name, stock_no, date, time_slot):
        customer_phone = normalize_phone(customer_phone)
        from app.graph import TESTDRIVE_SLOTS
        if time_slot not in TESTDRIVE_SLOTS:
            return {"ok": False,
                    "error": f"invalid slot (choose from {TESTDRIVE_SLOTS})"}
        if not self._find("Vehicle", stock_no=stock_no):
            return {"ok": False, "error": "vehicle not found"}
        for _, n in self._find("TestDrive"):
            p = n["props"]
            if (p.get("stock_no") == stock_no and p.get("date") == date
                    and p.get("time_slot") == time_slot
                    and p.get("status") == "booked"):
                return {"ok": False,
                        "error": "slot already booked for this vehicle"}
        td_id = f"TD-{int(time.time() * 1000)}"
        found = self._find("Customer", phone=customer_phone)
        c_nid = found[0][0] if found else self._add_node(
            "Customer", {"phone": customer_phone, "name": customer_name,
                         "segment": "new"})
        t_nid = self._add_node("TestDrive", {
            "id": td_id, "customer_phone": customer_phone,
            "customer_name": customer_name, "stock_no": stock_no,
            "date": date, "time_slot": time_slot, "status": "booked",
            "created_at": int(time.time() * 1000)})
        self._add_rel(c_nid, t_nid, "BOOKED")
        return {"ok": True, "id": td_id}

    def list_testdrives(self):
        out = []
        for _, n in self._find("TestDrive"):
            p = dict(n["props"])
            veh = self._find("Vehicle", stock_no=p.get("stock_no"))
            if veh:
                vp = veh[0][1]["props"]
                p["make"], p["model"], p["year"] = (
                    vp.get("make"), vp.get("model"), vp.get("year"))
            out.append(p)
        out.sort(key=lambda t: (t.get("date", ""), t.get("time_slot", "")))
        return out

    def service_due(self):
        from app.graph import SERVICE_INTERVAL_DAYS
        now_ms = int(time.time() * 1000)
        day = 24 * 3600 * 1000
        out = []
        for v_nid, n in self._find("Vehicle"):
            p = n["props"]
            last = p.get("last_service_date") or 0
            due_at = last + SERVICE_INTERVAL_DAYS * day if last else 0
            days_left = (due_at - now_ms) / day if due_at else 0
            # owner, if any
            owner_name, owner_phone = "", ""
            for r in self._rels:
                if r["type"] == "OWNS" and r["to"] == v_nid:
                    cn = self._nodes.get(r["from"])
                    if cn:
                        owner_name = cn["props"].get("name", "")
                        owner_phone = cn["props"].get("phone", "")
                    break
            out.append({
                "stock_no": p.get("stock_no"), "make": p.get("make"),
                "model": p.get("model"), "year": p.get("year"),
                "status": p.get("status"),
                "last_service_date": last,
                "service_interval_miles": p.get("service_interval_miles") or 5000,
                "owner_name": owner_name, "owner_phone": owner_phone,
                "days_overdue": round(-days_left) if days_left < 0 else 0,
                "due_in_days": round(days_left) if days_left >= 0 else 0,
                "urgency": "overdue" if days_left < 0 else
                           "due_soon" if days_left <= 30 else "ok",
            })
        out.sort(key=lambda v: (0 if v["urgency"] == "overdue" else
                                1 if v["urgency"] == "due_soon" else 2,
                                -v["days_overdue"]))
        return {"reminders": out, "interval_days": SERVICE_INTERVAL_DAYS}

    def customer_vehicles(self, phone):
        phone = normalize_phone(phone)
        """Buckets of vehicles linked to a customer (for the memory card)."""
        found = self._find("Customer", phone=phone)
        if not found:
            return {"interested_in": [], "viewed": [], "owns": []}
        nid, _ = found[0]
        buckets = {"interested_in": [], "viewed": [], "owns": []}
        for _, n in self._related(nid, "INTERESTED_IN", "out", "Vehicle"):
            buckets["interested_in"].append(_veh_dict(n))
        for _, n in self._related(nid, "VIEWED", "out", "Vehicle"):
            buckets["viewed"].append(_veh_dict(n))
        for _, n in self._related(nid, "OWNS", "out", "Vehicle"):
            buckets["owns"].append(_veh_dict(n))
        return buckets

    def create_ticket(self, phone, issue, priority="normal"):
        phone = normalize_phone(phone)
        found = self._find("Customer", phone=phone)
        if not found:
            return None
        nid, _ = found[0]
        tid = f"T-{int(time.time() * 1000)}"
        t = self._add_node("Ticket", {"id": tid, "issue": issue, "status": "open",
                                     "priority": priority, "stage": "received",
                                     "created": int(time.time() * 1000)})
        self._add_rel(nid, t, "REPORTED")
        return tid

    # -- snapshot / restore (SaaS tenant persistence) --------------------------

    def snapshot(self):
        """Whole graph state as a JSON-safe dict (node ids become str keys)."""
        return {"nodes": self._nodes, "rels": self._rels,
                "next_id": self._next_id}

    def restore(self, data):
        """Load a snapshot() dict back (node id keys return to int)."""
        if not data:
            return
        try:
            self._nodes = {int(k): {"labels": list(v.get("labels") or []),
                                    "props": dict(v.get("props") or {})}
                           for k, v in (data.get("nodes") or {}).items()}
            self._rels = [{"from": r["from"], "to": r["to"], "type": r["type"]}
                          for r in (data.get("rels") or [])]
            self._next_id = int(data.get("next_id") or
                                (max(self._nodes) + 1 if self._nodes else 1))
            # Phone-format duplicates from older snapshots (0300... vs
            # +92300...) merge into one customer on load.
            for _n in self._nodes.values():
                for _k in ("phone", "customer_phone"):
                    if _n["props"].get(_k):
                        _n["props"][_k] = normalize_phone(_n["props"][_k])
            _keep, _remap = {}, {}
            for _nid in sorted(self._nodes):
                _n = self._nodes[_nid]
                if "Customer" not in _n["labels"] or not _n["props"].get("phone"):
                    continue
                _ph = _n["props"]["phone"]
                if _ph in _keep:
                    _remap[_nid] = _keep[_ph]
                    _kp = self._nodes[_keep[_ph]]["props"]
                    for _k, _v in _n["props"].items():
                        if _v not in (None, "", 0) and _kp.get(_k) in (None, "", 0):
                            _kp[_k] = _v
                else:
                    _keep[_ph] = _nid
            if _remap:
                for _nid in _remap:
                    del self._nodes[_nid]
                _seen = set()
                _rels = []
                for _r in self._rels:
                    _r = {"from": _remap.get(_r["from"], _r["from"]),
                          "to": _remap.get(_r["to"], _r["to"]),
                          "type": _r["type"]}
                    _key = (_r["from"], _r["to"], _r["type"])
                    if _key not in _seen and _r["from"] != _r["to"]:
                        _seen.add(_key); _rels.append(_r)
                self._rels = _rels
        except Exception:
            pass  # a corrupt snapshot must never break the tenant

    def stats(self):
        counts = {}
        for _, n in self._nodes.items():
            label = n["labels"][0] if n["labels"] else "?"
            counts[label] = counts.get(label, 0) + 1
        return counts

    def count(self):
        return len(self._nodes)

    # -- seed (FICTIONAL demo data, mirrors app/seed.py) -----------------------

    def _seed(self):
        # Velocity Motors — fictional US demo dealership (Eastern time).
        # All seeded deadlines are sane business times in America/New_York.
        from app import timeutil
        ET = timeutil.tz_for("America/New_York")
        biz = lambda d, h, m=0: timeutil.biz_ms(ET, d, h, m)  # noqa: E731

        self._add_node("Staff", {"name": "Sarah Mitchell", "role": "sales_manager"})
        self._add_node("Staff", {"name": "Jake Turner", "role": "sales_agent"})
        self._add_node("Staff", {"name": "Ryan Brooks", "role": "service_advisor"})
        # Backup approver: the desk person who is not in the deal,
        # named at the start of the shift (operator rule).
        self._add_node("Staff", {"name": "Mike Torres", "role": "used_car_manager"})
        # Morning owner: the internet-side opener who owns the morning
        # list before doors — deliberately not the desk manager.
        self._add_node("Staff", {"name": "Dana Cole", "role": "internet_manager"})
        self._add_node("WorkspaceSettings",
                       {"id": "settings", "manager_name": "Sarah Mitchell",
                        "backup_approver": "Mike Torres",
                        "after_hours_rule": "morning_owner",
                        "after_hours_start": 20,
                        "morning_owner": "Dana Cole",
                        "service_rings_from": "07:30",
                        "list_ready_by": "08:30",
                        "doors_open": "09:00",
                        "sweep_time": "10:00"})

        for topic, content in [
            ("warranty", "All vehicles include a 3-year / 36,000-mile powertrain warranty. Extended warranty available up to 5 years."),
            ("return", "7-day exchange policy on certified pre-owned vehicles, no questions asked."),
            ("financing", "In-house financing available: 20% down payment, up to 72-month terms, approval within 2 hours."),
            ("test_drive", "Test drives are free and take 30 minutes. Bring your driver's license."),
        ]:
            self._add_node("Policy", {"topic": topic, "content": content})

        # (stock, make, model, year, price USD, status, colour, body, mileage mi, title)
        vehicles = [
            ("VM-101", "Toyota", "RAV4", 2021, 26500, "available", "black", "suv", 58200, "clean"),
            ("VM-102", "Honda", "Civic", 2022, 21900, "available", "red", "sedan", 34100, "clean"),
            ("VM-103", "Kia", "Sportage", 2021, 24900, "available", "black", "suv", 62400, "clean"),
            ("VM-104", "Hyundai", "Tucson", 2020, 22700, "available", "white", "suv", 71900, "clean"),
            ("VM-105", "Ford", "F-150", 2022, 41900, "available", "silver", "pickup", 48300, "clean"),
            ("VM-106", "Honda", "Accord", 2019, 18900, "sold", "grey", "sedan", 88400, "clean"),
            ("VM-107", "Honda", "CR-V", 2022, 29800, "available", "blue", "suv", 41300, "clean"),
            ("VM-108", "Toyota", "Corolla", 2023, 20500, "available", "white", "sedan", 21900, "clean"),
            ("VM-109", "Jeep", "Wrangler", 2020, 27900, "available", "green", "suv", 95600, "rebuilt"),
            ("VM-110", "Nissan", "Rogue", 2023, 31500, "available", "silver", "suv", 28700, "clean"),
        ]
        # Service history (FICTIONAL): days since last service per vehicle.
        # VM-106 overdue (sold to Emily — churn-risk demo), VM-101 due soon.
        _now = int(time.time() * 1000)
        _D = 24 * 3600 * 1000
        _svc_days_ago = {"VM-101": 165, "VM-102": 40, "VM-103": 90, "VM-104": 20,
                         "VM-105": 60, "VM-106": 210, "VM-107": 120, "VM-108": 10,
                         "VM-109": 75, "VM-110": 30}
        vids = {}
        for stock_no, make, model, year, price, status, colour, body_type, mileage, title in vehicles:
            vids[stock_no] = self._add_node("Vehicle", {
                "stock_no": stock_no, "make": make, "model": model,
                "year": year, "price": price, "status": status,
                "colour": colour, "body_type": body_type,
                "mileage": mileage, "title_status": title,
                "last_service_date": _now - _svc_days_ago[stock_no] * _D,
                "service_interval_miles": 5000})

        customers = [
            ("John Miller", "+16145550111", 30000, "mid"),
            ("Sarah Johnson", "+12125550143", 45000, "premium"),
            ("Mike Davis", "+13125550176", 22000, "budget"),
            ("Emily Carter", "+14155550198", 65000, "premium"),
            ("David Thompson", "+12145550120", 28000, "mid"),
        ]
        cids = {}
        for name, phone, budget, segment in customers:
            cids[phone] = self._add_node("Customer", {"name": name, "phone": phone,
                                                     "budget": budget, "segment": segment})

        self._add_rel(cids["+16145550111"], vids["VM-101"], "INTERESTED_IN")
        self._add_rel(cids["+12125550143"], vids["VM-103"], "VIEWED")
        self._add_rel(cids["+12125550143"], vids["VM-107"], "VIEWED")
        self._add_rel(cids["+14155550198"], vids["VM-106"], "OWNS")

        c1 = self._add_node("Conversation", {"timestamp": biz(-3, 10, 15),
                                             "summary": "Asked about RAV4 financing options",
                                             "intent": "sales"})
        self._add_rel(cids["+16145550111"], c1, "HAD")
        c2 = self._add_node("Conversation", {"timestamp": biz(-2, 15, 45),
                                             "summary": "Complained about delayed service appointment",
                                             "intent": "service"})
        self._add_rel(cids["+14155550198"], c2, "HAD")

        t1 = self._add_node("Ticket", {"id": "T-9001", "issue": "Service appointment delayed twice",
                                       "status": "open", "priority": "high",
                                       "stage": "diagnosing",
                                       "created": biz(-2, 16, 0)})
        self._add_rel(cids["+14155550198"], t1, "REPORTED")
        t2 = self._add_node("Ticket", {"id": "T-9002", "issue": "Scratch on delivered Corolla bumper",
                                       "status": "open", "priority": "normal",
                                       "stage": "received",
                                       "created": biz(-1, 11, 30)})
        self._add_rel(cids["+13125550176"], t2, "REPORTED")

        # --- Callback promises (FICTIONAL): "nobody returns my calls" ----------
        now_et = timeutil.now_in(ET)
        cb2_due = biz(0, 16, 30) if now_et.hour < 16 else biz(1, 10, 0)
        self._add_node("Callback", {"id": "CB-1", "customer_phone": "+16145550111",
                                    "customer_name": "John Miller", "staff": "Ryan Brooks",
                                    "topic": "Service appointment confirmation",
                                    "promised_at": biz(-1, 16, 0), "created_at": biz(-1, 9, 30),
                                    "status": "pending"})
        self._add_node("Callback", {"id": "CB-2", "customer_phone": "+12125550143",
                                    "customer_name": "Sarah Johnson", "staff": "Jake Turner",
                                    "topic": "Test drive follow-up (Sportage)",
                                    "promised_at": cb2_due, "created_at": _now - 3600 * 1000,
                                    "status": "pending"})
        self._add_node("Callback", {"id": "CB-3", "customer_phone": "+13125550176",
                                    "customer_name": "Mike Davis", "staff": "Ryan Brooks",
                                    "topic": "Warranty claim update",
                                    "promised_at": biz(-2, 14, 0), "created_at": biz(-3, 10, 0),
                                    "status": "done", "done_at": biz(-2, 13, 40),
                                    "done_on_time": True})
        # Completed callback history (FICTIONAL): a healthy track record so
        # the compliance rate reads like a working dealership, not a broken
        # one — one late completion keeps it honest.
        _done_cbs = [
            ("CB-4", "+12145550120", "David Thompson", "Jake Turner",
             "Financing options walkthrough", biz(-4, 11, 0), biz(-4, 10, 35), True),
            ("CB-5", "+12125550143", "Sarah Johnson", "Ryan Brooks",
             "Sportage price quote", biz(-5, 15, 0), biz(-5, 14, 20), True),
            ("CB-6", "+16145550111", "John Miller", "Jake Turner",
             "Trade-in valuation follow-up", biz(-6, 12, 30), biz(-6, 12, 5), True),
            ("CB-7", "+14155550198", "Emily Carter", "Ryan Brooks",
             "Delivery day confirmation", biz(-8, 10, 0), biz(-8, 9, 45), True),
            ("CB-8", "+13125550176", "Mike Davis", "Jake Turner",
             "Bumper repair estimate", biz(-9, 16, 0), biz(-9, 15, 30), True),
            ("CB-9", "+12145550120", "David Thompson", "Ryan Brooks",
             "Warranty paperwork check", biz(-11, 13, 0), biz(-11, 12, 40), True),
            ("CB-10", "+12125550143", "Sarah Johnson", "Jake Turner",
             "Lease-end options", biz(-12, 14, 0), biz(-12, 15, 10), False),
            ("CB-11", "+16145550111", "John Miller", "Ryan Brooks",
             "Service loaner arrangement", biz(-13, 11, 30), biz(-13, 11, 0), True),
        ]
        for _cid, _ph, _nm, _st, _tp, _due, _done, _ot in _done_cbs:
            self._add_node("Callback", {"id": _cid, "customer_phone": _ph,
                                        "customer_name": _nm, "staff": _st,
                                        "topic": _tp, "promised_at": _due,
                                        "created_at": _due - 3 * 3600 * 1000,
                                        "status": "done", "done_at": _done,
                                        "done_on_time": _ot})

        # --- Staff promises (FICTIONAL): one deliberately overdue example
        # (Emily's spare key, due yesterday) so the escalation flow has
        # something real to show; kept promises balance the picture. ---
        self._add_node("Promise", {"id": "PR-1", "customer_phone": "+14155550198",
                                   "customer_name": "Emily Carter", "staff": "Jake Turner",
                                   "promise": "Ship the spare key to Emily Carter",
                                   "deadline_at": biz(-1, 17, 0), "created_at": biz(-3, 10, 0),
                                   "status": "pending", "source": "staff", "callback_id": ""})
        self._add_node("Promise", {"id": "PR-2", "customer_phone": "+13125550176",
                                   "customer_name": "Mike Davis", "staff": "Ryan Brooks",
                                   "promise": "Bumper scratch repair completed by Friday",
                                   "deadline_at": biz(2, 17, 0), "created_at": biz(-1, 11, 0),
                                   "status": "pending", "source": "staff", "callback_id": ""})
        self._add_node("Promise", {"id": "PR-3", "customer_phone": "+12125550143",
                                   "customer_name": "Sarah Johnson", "staff": "Jake Turner",
                                   "promise": "Send the Sportage window sticker and price breakdown",
                                   "deadline_at": biz(-4, 12, 0), "created_at": biz(-5, 9, 0),
                                   "status": "done", "done_at": biz(-4, 11, 15),
                                   "source": "staff", "callback_id": ""})
        self._add_node("Promise", {"id": "PR-4", "customer_phone": "+16145550111",
                                   "customer_name": "John Miller", "staff": "Ryan Brooks",
                                   "promise": "Confirm the RAV4 service loaner for Monday",
                                   "deadline_at": biz(-6, 15, 0), "created_at": biz(-7, 10, 30),
                                   "status": "done", "done_at": biz(-6, 14, 5),
                                   "source": "staff", "callback_id": ""})
        # Due this morning (9:30) so the Morning Board's first-three
        # calls and the untouched-at-10 strip have something real.
        self._add_node("Promise", {"id": "PR-5", "customer_phone": "+12145550120",
                                   "customer_name": "David Thompson", "staff": "Jake Turner",
                                   "promise": "Call David Thompson with the trade-in number",
                                   "deadline_at": biz(0, 9, 30), "created_at": biz(-1, 16, 45),
                                   "status": "pending", "source": "staff",
                                   "callback_id": ""})
