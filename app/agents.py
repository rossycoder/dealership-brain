"""Multi-agent orchestrator: Triage -> Sales / Service specialists.

All agents share state through FalkorDB (Track 2: memory + coordination).
The graph is CENTRAL: every decision reads from it, every turn writes to it.
Agents ACT on connected data (Track 1): churn-risk escalation, ticket creation.
Together they form the dealership's Company Brain (Track 3).
"""
from app import graph as G
from app import llm
from app import timeutil


USD_TO_PKR = 280  # legacy rate, only for reading old 'lakh' budget hints


def _strip_phone_like(text: str) -> str:
    """Remove phone-number-like digit runs so they can never be read as
    money (review 2026-12-30: a phone number became a $1,234,567 budget).
    Covers +92 340 8276792, 0340-8276792, 1,234,567 and bare 7+ digit runs."""
    import re
    t = text.lower()
    # Explicit phone context: "phone/number/contact/whatsapp ... <digits>"
    t = re.sub(r"\b(?:phone|number|contact|whatsapp|mobile|cell)\b[^0-9+]{0,12}\+?[0-9][0-9\s\-()]{5,}[0-9]", " ", t)
    # International / grouped phone shapes: +<digits>, 0<10 digits>, ddd-ddd-dddd
    t = re.sub(r"\+\d[\d\s\-()]{6,}\d", " ", t)
    t = re.sub(r"\b\d{3,4}[\s\-]\d{3,4}[\s\-]\d{3,4}\b", " ", t)
    t = re.sub(r"\b\d{3}[\s\-]\d{4}\b", " ", t)
    # Comma-grouped 7+ digit runs without a $ sign are phone-like, not budgets
    t = re.sub(r"(?<!\$)\b\d{1,3}(?:,\d{3}){2,}\b", " ", t)
    # Bare 7+ digit runs are never a car budget in this demo
    t = re.sub(r"\b\d{7,}\b", " ", t)
    return t


def _budget_from_text(text: str) -> int | None:
    """Parse USD budget hints like '$30,000', '$30k', '30000', '30k'.

    Budgets are USD. Legacy 'lakh'/'lac' hints are still understood and
    converted at USD_TO_PKR. Explicit money context (lakh, $, budget/under
    <amount>) wins over any bare number, and phone-like digit runs are
    stripped first. Returns None when nothing usable is found.
    """
    import re
    t = _strip_phone_like(text)
    # Strip mileage figures so "80,000 miles" is never read as a budget.
    t = re.sub(r"\d[\d,]*\s*(?:k\s*)?(?:miles?|mi\b|km\b)", " ", t)
    # 1) lakh/lac (PKR) — explicit, wherever it appears
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(lakh|lac)\b", t)
    if m:
        return int(float(m.group(1).replace(",", "")) * 100_000 / USD_TO_PKR)
    # 2) $ amount
    m = re.search(r"\$\s*(\d[\d,]*)\s*(k)?(?![a-z])", t)
    if m:
        val = int(m.group(1).replace(",", ""))
        if m.group(2):
            val *= 1_000
        return val if val <= 500_000 else None
    # 3) money-context amount: "budget 30000", "under 30k", "30000 dollars"
    m = re.search(r"\b(?:under|below|budget|max|up to|less than|within|around|approx|spend|afford|price|range)\b\W{0,12}(\d[\d,]*)\s*(k)?(?![a-z])", t)
    if m:
        val = int(m.group(1).replace(",", ""))
        if m.group(2):
            val *= 1_000
        if 1_000 <= val <= 500_000:
            return val
    m = re.search(r"\b(\d[\d,]*)\s*(?:dollars?|usd)\b", t)
    if m:
        val = int(m.group(1).replace(",", ""))
        if 1_000 <= val <= 500_000:
            return val
    # 4) k / million units
    m = re.search(r"\b(\d[\d,]*)\s*(k|million)\b", t)
    if m:
        val = int(m.group(1).replace(",", ""))
        return val * (1_000 if m.group(2) == "k" else 1_000_000)
    # 5) bare plausible amount (not a model year, not phone-like)
    for m in re.finditer(r"(\d[\d,]*)(?![a-z])", t):
        raw = m.group(1)
        val = int(raw.replace(",", ""))
        if val < 1_000 or val > 200_000:
            continue
        if "," not in raw and len(raw) == 4 and 1990 <= val <= 2035:
            continue  # model year
        return val
    return None


def _lakh_hint(text: str):
    """Original PKR lakh figure the customer stated, for honest echo."""
    import re
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(?:lakh|lac)\b", text.lower())
    return m.group(1) if m else None


def parse_transmission(text: str):
    t = text.lower()
    if "automatic" in t or "auto transmission" in t:
        return "automatic"
    if "manual" in t:
        return "manual"
    return None


_ROMAN_URDU_STRONG = ("mujhe", "chahiye", "batao", "dikhao", "kitna", "kitni",
                      "assalam", "shukriya", "meherbani", "gari", "gaari",
                      "mera budget", "meri", "karna hai", "hoga", "kal ",
                      "aaj ", "dobara", "wala", "wali", " hai?", " kya hai")
_ROMAN_URDU_WEAK = (" hai", " hain", " kya", " aap", " mera", " kal", " aaj",
                    " nahi", " kar ", " do ", " me ")


def detect_roman_urdu(text: str) -> bool:
    """Roman Urdu input gets a Roman Urdu reply even when the UI toggle
    is set to English (review 2026-12-30)."""
    t = " " + text.lower().strip() + " "
    if any(w in t for w in _ROMAN_URDU_STRONG):
        return True
    return sum(1 for w in _ROMAN_URDU_WEAK if w in t) >= 2


_BODY_TYPES = ["suv", "sedan", "hatchback", "coupe", "pickup", "van", "crossover"]
_COLOURS = ["black", "white", "silver", "grey", "gray", "red", "blue",
            "green", "beige", "brown", "gold", "bronze"]


def parse_vehicle_filters(text: str) -> tuple[str | None, str | None]:
    """Extract (body_type, colour) from a customer message. Returns (None, None) if absent."""
    import re
    t = text.lower()
    body_type = None
    for bt in _BODY_TYPES:
        if re.search(rf"\b{bt}s?\b", t):
            body_type = "suv" if bt == "suv" else bt
            break
    colour = None
    for c in _COLOURS:
        if re.search(rf"\b{c}\b", t):
            colour = "grey" if c == "gray" else c
            break
    return body_type, colour


def parse_mileage_cap(text: str) -> int | None:
    """'under 80,000 miles' / 'less than 80k miles' -> 80000. None if absent."""
    import re
    t = text.lower()
    m = re.search(r"(?:under|below|less than|max(?:imum)?|at most|no more than)\s+"
                  r"(\d[\d,]*)\s*(k)?\s*(?:miles?|mi\b)", t)
    if not m:
        m = re.search(r"(\d[\d,]*)\s*(k)?\s*(?:miles?|mi\b)\s*(?:or less|max)", t)
    if not m:
        return None
    val = int(m.group(1).replace(",", ""))
    if m.group(2):
        val *= 1_000
    return val


def parse_title_filter(text: str) -> str | None:
    """'clean title' -> 'clean'. Other title mentions return None (no filter)."""
    return "clean" if "clean title" in text.lower() else None


def _describe_filters(body_type, colour, max_mileage=None, title_status=None) -> str:
    bits = []
    if colour:
        bits.append(colour)
    if body_type:
        bits.append(body_type.upper())
    if title_status:
        bits.append(f"{title_status}-title")
    if max_mileage:
        bits.append(f"under {max_mileage:,} miles")
    return " ".join(bits) if bits else ""


class AgentResult(dict):
    pass


def triage(message: str) -> tuple[str, str]:
    """Route to the right specialist. Returns (intent, provider)."""
    return llm.classify_intent(message)


# Active sales filters persist across turns for each phone (in-memory, demo
# session). Filters must never loosen silently: a follow-up without new
# filters re-uses the last ones, and alternatives are always labeled.
_LAST_FILTERS: dict[str, dict] = {}

# Pending test-drive offers persist per phone so the NEXT message ("1pm",
# "yes, book it") can complete the booking instead of re-listing cars.
# {phone: {"vehicles": [vehicle dicts], "date": "YYYY-MM-DD",
#          "date_label": "Saturday, Dec 20", "slots": ["10:00 AM", ...]}}
_PENDING_TESTDRIVE: dict[str, dict] = {}
_OFFERED_SLOTS = ["10:00 AM", "1:00 PM", "4:00 PM"]


def _slot_key(slot: str) -> tuple[int, int]:
    """'1:00 PM' -> (13, 0)."""
    import re
    m = re.match(r"(\d{1,2}):(\d{2})\s*(AM|PM)", slot.strip(), re.I)
    h, mi, mer = int(m.group(1)), int(m.group(2)), m.group(3).upper()
    if mer == "PM" and h != 12:
        h += 12
    if mer == "AM" and h == 12:
        h = 0
    return h, mi


def _parse_slot_pick(message: str, slots: list[str]) -> str | None:
    """The offered slot the customer named, else None.

    A slot needs slot context: am/pm, 'at 1', '1 baje', first/second, or a
    short message that is only the time. Bare numbers inside a question
    ("2024 Tesla Model 3 hai?") are NEVER a slot pick — that false-booking
    path is closed (review 2026-12-30)."""
    import re
    t = message.lower().strip()
    by_key = {_slot_key(s): s for s in slots}
    patterns = [
        r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b",
        r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
        r"\b(\d{1,2})(?::(\d{2}))?\s*baje\b",
    ]
    if len(t.split()) <= 4 and "?" not in t:
        patterns.append(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$")
    for pat in patterns:
        for m in re.finditer(pat, t):
            h = int(m.group(1)); mi = int(m.group(2) or 0)
            mer = (m.group(3) or "").lower() if m.lastindex and m.lastindex >= 3 else ""
            if mer == "pm" and h != 12:
                h += 12
            elif mer == "am" and h == 12:
                h = 0
            elif not mer and m.group(2) is None and 1 <= h <= 6:
                h += 12
            if (h, mi) in by_key:
                return by_key[(h, mi)]
    if re.search(r"\b(first|earliest|pehla)\b", t):
        return slots[0]
    if re.search(r"\b(second|doosra|dusra)\b", t) and len(slots) > 1:
        return slots[1]
    if re.search(r"\b(third|latest|last|teesra|tisra)\b", t):
        return slots[-1]
    return None


_AFFIRM_RE = None  # compiled lazily below


def _is_affirmation(message: str) -> bool:
    import re
    t = message.lower().strip()
    if "?" in t or len(t.split()) > 6:
        return False
    return bool(re.search(
        r"\b(yes|yeah|yep|sure|ok|okay|book|confirm|go ahead|han|haan|"
        r"theek hai|kar do|book kar do|sounds good|that works)\b", t))


_KNOWN_MAKES = ("tesla", "toyota", "honda", "kia", "hyundai", "ford", "jeep",
                "nissan", "bmw", "mercedes", "audi", "volkswagen", "mazda",
                "subaru", "chevrolet", "dodge", "gmc", "lexus", "acura",
                "volvo", "porsche", "sportage", "rav4", "civic", "corolla",
                "cr-v", "tucson", "rogue", "wrangler", "accord", "f-150")


def _looks_like_new_query(message: str) -> bool:
    """Fresh shopping signals — a message carrying these is a new search,
    not a slot confirmation (unless it also names a slot with context)."""
    import re
    t = message.lower()
    if "?" in t:
        return True
    if any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in _KNOWN_MAKES):
        return True
    return bool(re.search(
        r"(\$|\bunder\b|\bmiles?\b|\bsuv\b|\bsedan\b|\bshow me\b|\bwhat about\b|"
        r"\bprice\b|\bcheaper\b|\banother\b|\bmore options\b|\bbudget\b|"
        r"\bhai\b|\bkya\b|\bchahiye\b|\bdikhao\b|\bblack\b|\bwhite\b|"
        r"\bautomatic\b|\bmanual\b|\bavailable\b)", t))


def _pick_vehicle(message: str, vehicles: list[dict]) -> dict:
    """The candidate vehicle the customer named (make/model), else first."""
    t = message.lower()
    for v in vehicles:
        for word in (v.get("model") or "", v.get("make") or ""):
            if word and word.lower() in t:
                return v
    return vehicles[0]


def _vehicle_label(v: dict) -> str:
    return f"{v.get('year')} {v.get('make')} {v.get('model')}".strip()


def _complete_testdrive_booking(graph, phone, name, pending, slot, vehicle,
                                lang, tz):
    """Book the test drive and build the confirmation. Returns
    (reply_suffix, action, booked). On a taken slot, offers the remaining
    slots and keeps the offer pending."""
    zone = timeutil.now_in(tz).strftime("%Z")
    res = G.book_testdrive(graph, phone, name, vehicle.get("stock_no"),
                           pending["date"], slot)
    label = _vehicle_label(vehicle)
    if res.get("ok"):
        _PENDING_TESTDRIVE.pop(phone, None)
        if lang == "ur":
            suffix = (f"\n\nHo gaya! Aap ki test drive book ho gayi hai: "
                      f"{label}, {pending['date_label']} ko {slot} {zone}. "
                      f"Hum gari tayyar rakhenge — milte hain!")
        else:
            suffix = (f"\n\nBooked! Your test drive is confirmed: {label} on "
                      f"{pending['date_label']} at {slot} {zone}. "
                      f"We'll have it ready for you — see you then!")
        return suffix, (f"booked test drive: {label} on "
                        f"{pending['date']} at {slot}"), True
    remaining = [s for s in pending["slots"] if s != slot]
    pending["slots"] = remaining
    if remaining:
        offer = ", ".join(remaining)
        if lang == "ur":
            suffix = (f"\n\nMaazrat, {slot} wala slot {label} ke liye book ho "
                      f"chuka hai. Ye slots baqi hain: {offer} {zone} — "
                      f"konsa book karun?")
        else:
            suffix = (f"\n\nSorry — the {slot} slot for the {label} is "
                      f"already taken. Still open: {offer} {zone}. "
                      f"Want me to book one of those?")
        return suffix, f"test-drive slot {slot} taken; offered {offer}", False
    _PENDING_TESTDRIVE.pop(phone, None)
    suffix = ("\n\nMaazrat, is Saturday ke tamam slots book ho chuke hain — "
              "agla Saturday try karen?" if lang == "ur" else
              "\n\nSorry — every slot this Saturday is taken for that "
              "vehicle. Want me to check next Saturday?")
    return suffix, "all offered test-drive slots taken", False


def _detect_testdrive_booking(message: str, phone: str):
    """(slot, vehicle) when this message confirms a pending test-drive
    offer: it names an offered slot, or affirms ('yes, book it') without
    starting a new search. A bare affirmation books the first slot.
    Returns None otherwise."""
    pending = _PENDING_TESTDRIVE.get(phone)
    if not pending or not pending.get("vehicles"):
        return None
    slot = _parse_slot_pick(message, pending["slots"])
    t = message.lower()
    explicit_book = any(w in t for w in ("book", "test drive", "confirm", "kar do"))
    if slot and "?" not in t and (explicit_book or not _looks_like_new_query(message)):
        return slot, _pick_vehicle(message, pending["vehicles"])
    if _looks_like_new_query(message):
        # A fresh question ("2024 Tesla Model 3 hai?") is not a booking.
        # The stale offer is dropped so a later "yes" cannot book it.
        _PENDING_TESTDRIVE.pop(phone, None)
        return None
    if _is_affirmation(message):
        return pending["slots"][0], _pick_vehicle(message, pending["vehicles"])
    return None


def _testdrive_date(message: str, tz):
    """Date the customer asked for: kal/tomorrow, aaj/today, a named
    weekday, else next Saturday. 'Kal' is tomorrow — never Saturday
    (review 2026-12-30)."""
    from datetime import timedelta
    t = message.lower()
    today = timeutil.now_in(tz).date()
    if "kal" in t.split() or "tomorrow" in t:
        d = today + timedelta(days=1)
    elif "aaj" in t.split() or "today" in t:
        d = today
    else:
        d = None
        for wname, widx in _WEEKDAY_IDX.items():
            if wname in t:
                d = today + timedelta(days=(widx - today.weekday()) % 7 or 7)
                break
        if d is None:
            d = timeutil.next_saturday(tz)
    return d, f"{d.strftime('%A')}, {d.strftime('%b')} {d.day}"


def _specific_vehicle_query(graph, message: str):
    """(matched_vehicles, query_label) when the customer named a specific
    make/model. Tesla/BMW/etc. not in stock -> ([], 'Tesla') so the reply
    answers honestly instead of booking a different car."""
    t = message.lower()
    inventory = G.vehicles_in_budget(graph, 10_000_000, limit=50)
    matched = []
    label = None
    import re
    for v in inventory:
        make = (v.get("make") or "").lower()
        model = (v.get("model") or "").lower()
        if model and re.search(r"\b" + re.escape(model) + r"\b", t):
            matched.append(v); label = f"{v.get('make')} {v.get('model')}"
        elif make and len(make) > 2 and re.search(r"\b" + re.escape(make) + r"\b", t):
            matched.append(v); label = v.get("make")
    if matched:
        return matched, label
    for make in _KNOWN_MAKES:
        if re.search(r"\b" + re.escape(make) + r"\b", t):
            return [], make.title()
    return None, None


def sales_agent(graph, phone: str, name: str, message: str, customer: dict | None,
                returning: bool = False, lang: str = "en", tz=None) -> AgentResult:
    tz = tz or timeutil.tz_for(None)
    budget = _budget_from_text(message)
    budget_from_text = budget is not None
    if budget is None:
        budget = (customer or {}).get("budget") or 35_000
    body_type, colour = parse_vehicle_filters(message)
    transmission = parse_transmission(message)
    stated = {"budget": budget if budget_from_text else None,
              "colour": colour, "body_type": body_type,
              "transmission": transmission}
    max_mileage = parse_mileage_cap(message)
    title_status = parse_title_filter(message)
    # Carry forward stated filters: customer record first (survives
    # serverless instances), then this instance's session memory.
    last = _LAST_FILTERS.get(phone) or {}
    cust = customer or {}
    carried = {}
    if not body_type:
        body_type = cust.get("pref_body_type") or last.get("body_type")
        if body_type: carried["body_type"] = body_type
    if not colour:
        colour = cust.get("pref_colour") or last.get("colour")
        if colour: carried["colour"] = colour
    if not transmission:
        transmission = cust.get("pref_transmission") or last.get("transmission")
        if transmission: carried["transmission"] = transmission
    if max_mileage is None:
        max_mileage = last.get("max_mileage")
    if not title_status:
        title_status = last.get("title_status")
    _LAST_FILTERS[phone] = {"body_type": body_type, "colour": colour,
                            "transmission": transmission,
                            "max_mileage": max_mileage, "title_status": title_status}
    # Persist what the customer stated so Customer Notes + next turn agree.
    if any(stated.values()):
        try:
            G.update_customer_preferences(graph, phone, name, **stated)
        except Exception:
            pass
    specific, specific_label = _specific_vehicle_query(graph, message)
    if specific is not None:
        vehicles = specific
    else:
        vehicles = G.vehicles_in_budget(graph, budget, body_type=body_type, colour=colour,
                                        max_mileage=max_mileage, title_status=title_status)
    history = G.customer_history(graph, phone)
    desc = _describe_filters(body_type, colour, max_mileage, title_status)
    if specific is not None and not vehicles:
        desc = specific_label or desc
    no_match = bool((desc or specific is not None) and not vehicles)
    alternatives = []
    if no_match:
        # Alternatives keep the stated colour + budget; other colours are
        # never silently substituted for a black request.
        alternatives = G.vehicles_in_budget(graph, budget, colour=colour)[:3]
        alternatives = [v for v in alternatives if v not in vehicles]
    wants_test_drive = "test drive" in message.lower() or "test-drive" in message.lower()
    context = {
        "message": message,
        "customer": customer or {"name": name, "phone": phone},
        "vehicles": vehicles,
        "history": history,
        "returning": returning,
        "filters": {"body_type": body_type, "colour": colour, "budget": budget,
                    "transmission": transmission,
                    "max_mileage": max_mileage, "title_status": title_status},
        "alternatives": alternatives,
        "no_match": {"desc": desc, "budget": budget} if no_match else None,
    }
    # Deterministic sales reply: prices, availability and booking claims
    # come only from inventory/actions, never from an LLM (review
    # 2026-12-30: invented $23,800 Sportage, invented booking, phone
    # number read as budget). Money/booking facts are not LLM territory.
    if lang == "ur":
        reply, provider = llm.heuristic_reply_ur("sales", context), "heuristic-ur"
    else:
        reply, provider = llm.heuristic_reply("sales", context), "heuristic"
    # Honest preference echo: budget (with PKR lakh if stated), colour,
    # transmission. Inventory does not list transmission, so say so —
    # never confirm "automatic" for a car whose record does not say it.
    notes = []
    lakh = _lakh_hint(message)
    if budget_from_text or carried or cust.get("budget"):
        if lang == "ur":
            btxt = (f"PKR {lakh} lakh (takreeban ${budget:,})" if lakh
                    else f"${budget:,}")
            bits = [f"budget {btxt}"]
            if colour: bits.append(f"colour {colour}")
            if transmission: bits.append(f"transmission {transmission}")
            notes.append("Me ne note kar liya hai: " + ", ".join(bits) + ".")
        else:
            btxt = (f"PKR {lakh} lakh (about ${budget:,})" if lakh
                    else f"${budget:,}")
            bits = [f"budget {btxt}"]
            if colour: bits.append(f"colour {colour}")
            if transmission: bits.append(f"transmission {transmission}")
            notes.append("Noted: " + ", ".join(bits) + ".")
    if transmission:
        notes.append(
            "Ek sach baat: hamari inventory listing me transmission darj nahi hai, "
            f"is liye me kisi gari ko {transmission} confirm nahi kar sakta — "
            "aap ki pasand note kar li hai, team confirm karke batayegi."
            if lang == "ur" else
            "One honest note: our inventory listing does not record transmission, "
            f"so I cannot confirm any listed car is {transmission} — your "
            "preference is noted and the team will confirm.")
    if notes:
        reply += "\n\n" + "\n".join(notes)
    td_actions = []
    if wants_test_drive and vehicles:
        td_date, date_label = _testdrive_date(message, tz)
        zone = timeutil.now_in(tz).strftime("%Z")
        pending = {"vehicles": vehicles,
                   "date": td_date.isoformat(), "date_label": date_label,
                   "slots": list(_OFFERED_SLOTS)}
        _PENDING_TESTDRIVE[phone] = pending
        chosen = _pick_vehicle(message, pending["vehicles"])
        label = _vehicle_label(chosen)
        picked = _parse_slot_pick(message, pending["slots"])
        if picked:
            suffix, action, _booked = _complete_testdrive_booking(
                graph, phone, name, pending, picked, chosen, lang, tz)
            reply = (f"Bilkul — {label} ki test drive book kar raha hun."
                     if lang == "ur"
                     else f"Of course — booking the {label} for you now.") + suffix
            td_actions.append(action)
        elif lang == "ur":
            reply = (f"Bohat acha intekhab — {label} test drive ke liye "
                     f"available hai. {date_label} ko 10:00 AM, 1:00 PM aur "
                     f"4:00 PM {zone} ke slots hain — konsa book karun?")
            td_actions.append("offered test-drive slots")
        else:
            reply = (f"Great choice — the {label} is available for a test "
                     f"drive. We have slots on {date_label} at 10:00 AM, "
                     f"1:00 PM and 4:00 PM {zone} — want me to book one?")
            td_actions.append("offered test-drive slots")
    if no_match:
        actions = [f"no {desc} vehicles found within budget ${budget:,} (honest no-match)"]
        if alternatives:
            actions.append(f"showed {len(alternatives)} labeled alternatives (colour+budget kept)")
    else:
        actions = [f"recommended {len(vehicles)} vehicles within budget ${budget:,}" +
                   (f" matching {desc}" if desc else "")]
    if td_actions:
        actions.extend(td_actions)
    return AgentResult(agent="sales", reply=reply, provider=provider,
                       context_used={"vehicles": len(vehicles),
                                     "past_conversations": len(history["conversations"]),
                                     "filters": desc or "none",
                                     "budget": budget, "colour": colour,
                                     "transmission": transmission,
                                     "filters_carried": carried},
                       actions=actions)


def service_agent(graph, phone: str, name: str, message: str, customer: dict | None,
                   returning: bool = False, lang: str = "en") -> AgentResult:
    history = G.customer_history(graph, phone)
    policies = G.find_policy(graph, "warranty")
    # ACT on connected data: high-priority open ticket -> escalate
    open_high = [t for t in history["tickets"]
                 if t["status"] == "open" and t["priority"] == "high"]
    context = {"message": message,
               "customer": customer or {"name": name, "phone": phone},
               "history": history, "policies": policies, "returning": returning}
    reply, provider = llm.draft_reply("service", context, lang)
    actions = []
    if open_high:
        actions.append("ESCALATED the open service ticket to the service manager (high-priority open)")
        if lang == "ur":
            reply += "\n\nMene aapki open service ticket ko service manager ke paas urgent mark kar diya hai."
        else:
            reply += "\n\nI've also flagged your open service ticket as urgent with our service manager."
    elif "book" in message.lower() or "appointment" in message.lower():
        tid = G.create_ticket(graph, phone, message[:120], priority="normal")
        actions.append("created a service ticket")
        if lang == "ur":
            reply += "\n\nMene aapke liye service ticket bana di hai — hamari team jald rabta karegi."
        else:
            reply += "\n\nI've created a service ticket for you — our team will follow up shortly."
    return AgentResult(agent="service", reply=reply, provider=provider,
                       context_used={"past_tickets": len(history["tickets"])},
                       actions=actions)


def policy_agent(graph, phone: str, name: str, message: str, customer: dict | None,
                  returning: bool = False, lang: str = "en") -> AgentResult:
    import re
    kw = "warranty"
    for w in ("return", "exchange", "financ", "test drive", "warranty"):
        if w in message.lower():
            kw = w
            break
    policies = G.find_policy(graph, kw)
    context = {"message": message,
               "customer": customer or {"name": name, "phone": phone},
               "policies": policies, "returning": returning}
    reply, provider = llm.draft_reply("policy", context, lang)
    return AgentResult(agent="policy", reply=reply, provider=provider,
                       context_used={"policies": len(policies)}, actions=[])


def _finance_amounts(message: str, customer: dict | None):
    """(price, down_payment, months, rate, down_was_stated).

    A stated down payment is used exactly — never replaced by 20%
    (review 2026-12-30: $5,000 stated, chat used $5,300)."""
    import re
    t = _strip_phone_like(message)
    down = None
    for pat in (r"\$\s*(\d[\d,]*)\s*(?:k)?\s*(?:down\s?payment|down|advance)\b",
                r"\b(?:down\s?payment|down|advance)\b\W{0,12}\$?\s*(\d[\d,]*)\s*(k)?\b"):
        m = re.search(pat, t)
        if m:
            down = int(m.group(1).replace(",", ""))
            if m.lastindex and m.lastindex >= 2 and m.group(2):
                down *= 1_000
            t = t[:m.start()] + " " + t[m.end():]
            break
    price = _budget_from_text(t)
    if price is None:
        price = (customer or {}).get("budget") or 35_000
    months = 60
    m = re.search(r"\b(\d{1,2})\s*(?:months?|mahine|mahinay)\b", t)
    if m and 6 <= int(m.group(1)) <= 96:
        months = int(m.group(1))
    rate = 8.9
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*%\s*(?:apr|interest)?", t)
    if m and 0 < float(m.group(1)) <= 30:
        rate = float(m.group(1))
    down_stated = down is not None
    if down is None:
        down = round(float(price) * 0.20)
    return float(price), float(down), months, rate, down_stated


def finance_agent(graph, phone: str, name: str, message: str, customer: dict | None,
                   returning: bool = False, lang: str = "en") -> AgentResult:
    """Financing answers with the same quote logic as the calculator.
    Deterministic — money math never goes through the LLM, and a stated
    down payment/price is used exactly as stated."""
    price, down_payment, months, rate, down_stated = _finance_amounts(message, customer)
    q = G.finance_quote(price, down_payment, months, rate)
    pct = round(100 * q["down_payment"] / q["price"]) if q["price"] else 0
    if lang == "ur":
        down_line = (f"- Down payment (aap ne bataya): ${q['down_payment']:,}"
                     if down_stated else
                     f"- Down payment (20%): ${q['down_payment']:,}")
        reply = (
            f"Assalam-o-Alaikum {name}! ${q['price']:,} ki gari ke liye financing estimate:\n\n"
            f"{down_line}\n"
            f"- Finance honay wali raqam: ${q['financed']:,}\n"
            f"- Muddat: {q['months']} mahine @ {q['annual_rate_pct']}% APR (reducing balance)\n"
            f"- **Monthly payment: ${q['emi']:,}**\n"
            f"- Kul adaigi: ${q['total_payable']:,} (kul sood ${q['total_interest']:,})\n\n"
            f"{q['note']}")
    else:
        down_line = (f"- Down payment (as you stated): ${q['down_payment']:,}"
                     if down_stated else
                     f"- Down payment (20%): ${q['down_payment']:,}")
        reply = (
            f"Here is a financing estimate for a car at ${q['price']:,}:\n\n"
            f"{down_line}\n"
            f"- Amount financed: ${q['financed']:,}\n"
            f"- Term: {q['months']} months @ {q['annual_rate_pct']}% APR, reducing balance\n"
            f"- **Monthly payment: ${q['emi']:,}**\n"
            f"- Total payable: ${q['total_payable']:,} (total interest ${q['total_interest']:,})\n\n"
            f"{q['note']}")
    return AgentResult(
        agent="finance", reply=reply, provider="heuristic",
        context_used={"budget": q["price"], "down_payment": q["down_payment"],
                      "down_stated": down_stated,
                      "quote": f"payment ${q['emi']:,}/mo x {q['months']} mo"},
        actions=[f"quoted finance: payment ${q['emi']:,} x {q['months']} months on ${q['price']:,}"])


def general_agent(graph, phone: str, name: str, message: str, customer: dict | None,
                   returning: bool = False, lang: str = "en") -> AgentResult:
    history = G.customer_history(graph, phone)
    context = {"message": message,
               "customer": customer or {"name": name, "phone": phone},
               "history": history, "returning": returning}
    reply, provider = llm.draft_reply("general", context, lang)
    return AgentResult(agent="general", reply=reply, provider=provider,
                       context_used={"past_conversations": len(history["conversations"])},
                       actions=[])


# ---------------------------------------------------------------------------
# Chat callback capture — "call me back tomorrow at 3pm"
#
# Deterministic (regex) on purpose: the drafting path (LLM + heuristic) has
# no callback capability and honestly REFUSES such requests (diagnosis
# 2026-12-09, Findings 1+2). A clear callback request is therefore detected
# BEFORE triage, booked through the same G.add_callback the manual form
# (POST /api/callbacks) uses, and confirmed in plain words.
# ---------------------------------------------------------------------------

import re as _re
from datetime import datetime as _dt, timedelta as _td

_CALLBACK_STRONG_RE = _re.compile(
    r"\b(call\s+me\s+back|call\s+back|callback|give\s+me\s+a\s+call|ring\s+me\s+back)\b",
    _re.I)
_CALLBACK_WEAK_RE = _re.compile(r"\b(call\s+me|ring\s+me)\b", _re.I)
_CALLBACK_TIME_HINT_RE = _re.compile(
    r"\b(tomorrow|today|kal|aaj|parson|in\s+\d+\s*(?:hours?|hrs?|minutes?|mins?)|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", _re.I)
_CALLBACK_STAFF = "Ryan Brooks"  # same default advisor as CallbackIn (main.py)
_WEEKDAY_IDX = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                "friday": 4, "saturday": 5, "sunday": 6}


def _parse_clock_time(text: str):
    """(hour, minute) from 'at 3pm', 'at 3:30 pm', 'at 15:00', else None.

    Bare-hour defaults (what a dealer means): 7-11 -> AM ("tomorrow
    at 10" is 10 AM), 12 -> noon, 1-6 -> PM ("at 3" stays 3 PM).
    Explicit am/pm always wins; "morning" forces AM, "afternoon" /
    "evening" force PM; hours above 12 read as 24h ("at 15:00").
    Predictable on purpose — the confirmation reply echoes exactly
    what was parsed.
    """
    m = _re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text, _re.I)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        mer = (m.group(3) or "").lower()
        has_minutes = m.group(2) is not None
    else:
        # "by tomorrow 10 AM" / "tomorrow 2:30 pm" — explicit am/pm or
        # H:MM without 'at' still names a clock time.
        m = _re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", text, _re.I)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2))
            mer = (m.group(3) or "").lower()
            has_minutes = True
        else:
            m = _re.search(r"\b(\d{1,2})\s*(am|pm)\b", text, _re.I)
            if not m:
                return None
            hour = int(m.group(1))
            minute = 0
            mer = m.group(2).lower()
            has_minutes = False
    if mer == "am":
        hour = 0 if hour == 12 else hour
    elif mer == "pm":
        hour = 12 if hour == 12 else hour + 12
    elif 1 <= hour <= 12:
        low = text.lower()
        if "morning" in low:
            hour = 0 if hour == 12 else hour  # 'tomorrow morning at 9' -> 9 AM
        elif "afternoon" in low or "evening" in low or "tonight" in low:
            hour = 12 if hour == 12 else hour + 12
        elif 7 <= hour <= 11:
            pass  # bare 'tomorrow at 10' -> 10 AM
        elif hour == 12:
            hour = 12  # bare 'at 12' -> noon
        else:
            hour += 12  # bare 'at 3' -> 3 PM (1-6)
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def _parse_callback_when(message: str, now: _dt):
    """Parse the requested callback time -> (datetime, label | None, rolled_from | None).

    `now` must be timezone-aware in the WORKSPACE timezone; every date and
    clock decision ("today", "tomorrow", "3 PM") is made in that zone, and
    the returned datetime carries it, so epoch-ms storage and rendering
    agree everywhere.

    Supported: 'in 2 hours' / 'in 30 minutes'; 'today|tomorrow [at H[:MM]]';
    'on Friday [at ...]'; 'at 3pm' (today, tomorrow if already past); a day
    with no clock time books 10:00 AM that day; NO time at all -> +2h (the
    manual form's default, CallbackIn.promised_in_hours = 2.0). When the
    label is None the caller builds it from the datetime.

    `rolled_from` is the originally-requested datetime when it had already
    passed and the booking rolled to a later day — the confirmation must
    say so out loud ("3:00 PM EST today has passed, so I've booked
    tomorrow…"), never roll silently.
    """
    t = message.lower()
    m = _re.search(r"\bin\s+(\d+)\s*(hours?|hrs?|minutes?|mins?)\b", t)
    if m:
        n = int(m.group(1))
        is_hours = m.group(2).startswith("h")
        delta = _td(hours=n) if is_hours else _td(minutes=n)
        unit = "hour" if is_hours else "minute"
        return now + delta, f"in {n} {unit}{'s' if n != 1 else ''}", None
    clock = _parse_clock_time(t)
    hour, minute = clock if clock else (10, 0)
    base = None
    weekday_named = False
    words = t.split()
    if "tomorrow" in t or "kal" in words:
        base = (now + _td(days=1)).date()
    elif "parson" in words:
        base = (now + _td(days=2)).date()
    elif "today" in t or "aaj" in words:
        base = now.date()
    else:
        for wname, widx in _WEEKDAY_IDX.items():
            if _re.search(rf"\b{wname}\b", t):
                base = (now + _td(days=(widx - now.weekday()) % 7)).date()
                weekday_named = True
                break
    if base is None:
        if clock is None:
            return now + _td(hours=2), None, None
        base = now.date()
    when = _dt(base.year, base.month, base.day, hour, minute, tzinfo=now.tzinfo)
    rolled_from = None
    if when <= now:
        rolled_from = when
        when += _td(days=7) if weekday_named else _td(days=1)
    return when, None, rolled_from


def _rollover_note(rolled_from, now, lang="en"):
    """Plain-words explanation for a rolled deadline, e.g.
    '3:00 PM EST today has passed'. None when nothing rolled."""
    if rolled_from is None:
        return None
    clock = timeutil.clock_label(rolled_from)
    if rolled_from.date() == now.date():
        day_en, day_ur = "today", "aaj"
    else:
        day_en = f"on {rolled_from.strftime('%A')}"
        day_ur = rolled_from.strftime('%A')
    if lang == "ur":
        return f"{day_ur} {clock} guzar chuka hai"
    return f"{clock} {day_en} has passed"


def _when_label(when: _dt, now: _dt) -> str:
    return timeutil.when_label(when, now)


def _detect_callback(message: str, tz=None):
    """(promised_datetime, when_label, rolled_from) if the message asks
    for a callback.

    Strong phrases ('call me back', 'call back', 'callback', 'give me a
    call', 'ring me back') always count. A bare 'call me' counts only with
    a time expression too — so 'call me Alex' (a name statement) is NOT a
    callback request. Returns None when it is not a callback request.
    Times are read in the workspace timezone `tz`. `rolled_from` is the
    requested time when it had already passed (see _parse_callback_when).
    """
    tz = tz or timeutil.tz_for(None)
    if _CALLBACK_STRONG_RE.search(message):
        now = timeutil.now_in(tz)
        when, label, rolled_from = _parse_callback_when(message, now)
        return when, label or _when_label(when, now), rolled_from
    if _CALLBACK_WEAK_RE.search(message) and (
            _parse_clock_time(message.lower())
            or _CALLBACK_TIME_HINT_RE.search(message)):
        now = timeutil.now_in(tz)
        when, label, rolled_from = _parse_callback_when(message, now)
        return when, label or _when_label(when, now), rolled_from
    return None


# Staff-commitment phrasing: first-person team promises ("I'll call you
# back", "we'll send you", "I'll get back to you"). Deliberately narrow —
# customer buying intent ("I'll take the red one") and customer complaints
# ("you said you'd call me") must NOT match: only team verbs aimed at the
# customer count.
_STAFF_COMMITMENT_RE = _re.compile(
    r"\b(?:i'll|i\s+will|we'll|we\s+will|i'm\s+going\s+to|"
    r"we're\s+going\s+to|i\s+promise\s+to|we\s+promise\s+to)\s+"
    r"(?:call\s+you(?:\s+back)?|send\s+you|email\s+you|text\s+you|"
    r"get\s+back\s+to\s+you|follow\s+up(?:\s+with\s+you)?|"
    r"let\s+you\s+know|have\s+(?:it|that|this)\s+ready|"
    r"check\s+on\s+(?:it|that|this)|bring\s+you|ship\s+you|"
    r"call\s+you\s+tomorrow|ring\s+you)\b",
    _re.I)


def _detect_staff_commitment(message: str) -> bool:
    """True when the message is a team member's promise to the customer."""
    return bool(_STAFF_COMMITMENT_RE.search(message or ""))


def _callback_topic(message: str) -> str | None:
    """Short topic from an 'about …' phrase: '…about the SUV, my name is…'
    -> 'the SUV'. None when the message names no topic."""
    m = _re.search(r"\babout\s+(.+)", message, _re.I)
    if not m:
        return None
    topic = _re.split(r"[,.;]|\bmy name is\b|\bi am\b|\bi'm\b",
                      m.group(1), flags=_re.I)[0].strip().rstrip(".")
    return topic[:60] or None


# ---------------------------------------------------------------------------
# Staff promise quick-capture — "I'll call Ahmed back at 3"
#
# A staff member types one plain sentence; the system captures the promise
# (customer, owner, deadline) instead of making them fill a form. Parsing
# is deterministic and conservative: anything it cannot pin down comes back
# in `missing` so the UI asks for that piece — it never guesses a customer
# or a deadline. The UI shows an editable preview before anything is saved.
# ---------------------------------------------------------------------------

_STAFF_CALLBACK_RE = _re.compile(
    r"\b(call|ring|phone)\b[^.]{0,40}\bback\b|\bcall\s+back\b|"
    r"\b(call|ring|phone)\s+(?:[A-Z][a-z]+\s+)?(?:at|by|tomorrow|today)\b|"
    r"\bcallback\b", _re.I)
_NAME_TOKEN = r"[A-Z][a-z]+(?:\s[A-Z][a-z]+)?"
# Verbs match case-insensitively; the NAME stays case-sensitive so
# "call back at 3" never reads "at" as a customer.
_STAFF_NAME_PATTERNS = [
    _re.compile(rf"\b(?i:call|ring|phone)\s+(?:(?i:back)\s+)?({_NAME_TOKEN})\b"),
    _re.compile(rf"\b(?i:call)\s+({_NAME_TOKEN})\s+(?i:back)\b"),
    _re.compile(rf"\b(?i:promis\w*)\s+({_NAME_TOKEN})\b"),
    _re.compile(rf"\b(?i:tell|told)\s+({_NAME_TOKEN})\b"),
    _re.compile(rf"\b(?i:send|email|text|give|ship|bring)\s+({_NAME_TOKEN})\b"),
    _re.compile(rf"\b(?i:for)\s+({_NAME_TOKEN})\b"),
    _re.compile(rf"\b({_NAME_TOKEN})'s\b"),
]
_STAFF_NON_NAMES = {"I", "We", "The", "A", "An", "It", "He", "She", "They",
                    "Today", "Tomorrow", "Monday", "Tuesday", "Wednesday",
                    "Thursday", "Friday", "Saturday", "Sunday", "SUV",
                    "Call", "Callback", "Price", "Promise"}


def _staff_time_signal(text: str) -> bool:
    """True when the sentence carries any deadline signal at all."""
    t = text.lower()
    return bool(_parse_clock_time(t) or _CALLBACK_TIME_HINT_RE.search(t)
                or _re.search(r"\bby\s+(?:tomorrow|today|tonight|"
                              r"monday|tuesday|wednesday|thursday|friday|kal|aaj|"
                              r"saturday|sunday|end of)\b", t)
                or _re.search(r"\btonight\b", t))


def _match_known_customer(text: str, customers: list[dict]):
    """(name, phone) of the workspace customer named in the sentence.

    Full-name match wins; a first-name match counts only when exactly one
    known customer has that first name. Returns None when no known
    customer is named."""
    t = " " + _re.sub(r"[^a-z ]", " ", text.lower()) + " "
    for c in customers:
        name = (c.get("name") or "").strip()
        if name and f" {name.lower()} " in t:
            return name, c.get("phone") or ""
    first_hits = []
    for c in customers:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        first = name.split()[0].lower()
        if f" {first} " in t:
            first_hits.append((name, c.get("phone") or ""))
    if len(first_hits) == 1:
        return first_hits[0]
    return None


def _extract_customer_name(text: str) -> str | None:
    """Capitalized customer name after call/promised/tell/for, else None."""
    for pat in _STAFF_NAME_PATTERNS:
        m = pat.search(text)
        if m:
            name = m.group(1).strip()
            if name.split()[0] not in _STAFF_NON_NAMES:
                return name
    return None


def _staff_promise_text(text: str, customer_name: str | None,
                        kind: str) -> str:
    """Readable promise wording from the staff sentence."""
    topic = _callback_topic(text)
    if kind == "callback":
        base = f"Call back {customer_name}" if customer_name else "Call the customer back"
        return base + (f" about {topic}" if topic else "")
    # "Promised Sara the SUV price by tomorrow 10 AM" -> "SUV price for Sara"
    # (name group stays case-sensitive: "promised the spare key" must not
    # read "spare" as a customer name)
    m = _re.search(r"\b(?i:promis\w*)\s+(?:[A-Z][a-z]+(?:\s[A-Z][a-z]+)?\s+)?"
                   r"(?:(?i:the|a|an)\s+)?(.+?)(?:\s+(?i:by)\s+|\s+(?i:at)\s+|"
                   r"\s+(?i:tomorrow|today|tonight)\b|$)", text)
    if m and m.group(1).strip():
        thing = m.group(1).strip().rstrip(".")
        thing = thing[0].upper() + thing[1:]
        return f"{thing} for {customer_name}" if customer_name else thing
    cleaned = _re.sub(r"^\s*(?i:i'll|i\s+will|we'll|we\s+will|"
                      r"i\s+)?(?i:promised|promise|told|said|will|'ll)?\b\s*",
                      "", text.strip()).rstrip(".")
    # "Told Emily her bumper repair will be done by tomorrow 9 AM" ->
    # drop the leading name and the trailing time phrase.
    if customer_name:
        first = customer_name.split()[0]
        cleaned = _re.sub(rf"^{_re.escape(first)}\b\s*(?i:that\s+)?", "",
                          cleaned)
        # "send Test Dup the price sheet" -> "send the price sheet":
        # the customer is named on the record itself, not in the wording.
        cleaned = _re.sub(rf"\b{_re.escape(customer_name)}\b\s*", "",
                          cleaned, flags=_re.I)
    cleaned = _re.sub(r"\s+(?i:by|at)\s+.*$", "", cleaned).strip()
    cleaned = _re.sub(r"\s+(?i:tomorrow|today|tonight)\b.*$", "",
                      cleaned).strip()
    cleaned = _re.sub(r"\s{2,}", " ", cleaned)
    return (cleaned[0].upper() + cleaned[1:])[:120] if cleaned else "Follow up with customer"


def parse_staff_promise(text: str, tz, customers: list[dict],
                        staff_names: list[str], default_staff: str) -> dict:
    """Parse one staff sentence into a capturable promise.

    Returns {kind, customer_name, customer_phone, customer_known, owner,
    deadline (aware dt | None), deadline_label, rolled_from, promise_text,
    topic, missing: [..]}. `missing` lists what the UI must ask for —
    'customer' (no name found), 'deadline' (no time signal). A named but
    unknown customer is NOT missing: the preview asks for their phone,
    which staff may leave blank."""
    text = (text or "").strip()
    missing = []
    known = _match_known_customer(text, customers)
    if known:
        customer_name, customer_phone, customer_known = known[0], known[1], True
    else:
        customer_name = _extract_customer_name(text)
        customer_phone, customer_known = "", False
        if not customer_name:
            missing.append("customer")
    owner = default_staff or ""
    m = _re.match(r"\s*([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s+"
                  r"(?:will|promised|is going to|'ll)\b", text)
    if m and m.group(1) in staff_names:
        owner = m.group(1)
    kind = "callback" if _STAFF_CALLBACK_RE.search(text) else "promise"
    deadline = None
    deadline_label = None
    rolled_from = None
    if _staff_time_signal(text):
        now = timeutil.now_in(tz)
        deadline, label, rolled_from = _parse_callback_when(text, now)
        deadline_label = label or _when_label(deadline, now)
    else:
        missing.append("deadline")
    return {
        "kind": kind,
        "customer_name": customer_name or "",
        "customer_phone": customer_phone,
        "customer_known": customer_known,
        "owner": owner,
        "deadline": deadline,
        "deadline_label": deadline_label,
        "rolled_from": rolled_from,
        "promise_text": _staff_promise_text(text, customer_name, kind),
        "topic": _callback_topic(text),
        "missing": missing,
    }


def handle_message(graph, phone: str, name: str, message: str,
                   lang: str = "en", timezone: str | None = None) -> dict:
    """Full loop: triage -> specialist -> write memory back to graph.

    `timezone` is the workspace's IANA timezone name; callback times are
    parsed and confirmed in that zone (demo default America/New_York).
    """
    phone = G.normalize_phone(phone)
    tz = timeutil.tz_for(timezone)
    # Roman Urdu input -> Roman Urdu reply, whatever the UI toggle says.
    if detect_roman_urdu(message):
        lang = "ur"
    customer = G.find_customer_by_phone(graph, phone)

    # Session-name precedence (diagnosis Finding 3): a name stated in THIS
    # chat ("my name is Alex") is how the person wants to be addressed now —
    # it wins over the stored record for this conversation, in display_name
    # AND in the customer dict the agents see. The stored Customer node is
    # NOT modified. No stated name -> previous behaviour (stored name).
    stated_name = llm.extract_name(message)
    if stated_name:
        display_name = stated_name
        if customer:
            customer = {**customer, "name": stated_name}
    else:
        display_name = (customer or {}).get("name") or name or "there"

    # Honest memory: "returning" ONLY when this phone has prior conversations.
    # Never claim to remember a brand-new customer (trust-breaking bug fix).
    prior = G.customer_history(graph, phone)
    returning = bool(prior["conversations"])

    # Callback capture BEFORE triage (diagnosis Findings 1+2): book the
    # callback through the existing machinery and confirm it. This path is
    # deterministic — the drafting agents cannot refuse it.
    detected = _detect_callback(message, tz)
    if detected:
        when_dt, when_label, rolled_from = detected
        topic = _callback_topic(message)
        promised_ms = timeutil.to_ms(when_dt)
        cb_id, cb_created = G.add_callback_ex(
            graph, phone, display_name, _CALLBACK_STAFF,
            topic or "Callback requested in chat", promised_ms)
        # A callback IS a promise: track it in the Promise tracker too, with
        # the same time-of-day deadline, so Promise Watch can guard it.
        # The duplicate guard returns the existing records when the same
        # callback is asked for twice, so the ids below stay the originals.
        # Human wording only — raw record ids never reach the customer
        # chat or the dealer-facing tracker rows.
        promise_text = (f"Call back {display_name}"
                        + (f" about {topic}" if topic else ""))
        pr_id, pr_created = G.add_promise_ex(
            graph, phone, display_name, _CALLBACK_STAFF,
            promise_text, promised_ms, source="chat", callback_id=cb_id)
        duplicate = not (cb_created or pr_created)
        # A requested time that already passed rolls to a later day — say
        # so plainly instead of silently booking a different day.
        roll_note = _rollover_note(rolled_from, timeutil.now_in(tz), lang)
        if lang == "ur":
            when_label = (when_label.replace("tomorrow", "kal")
                          .replace("today", "aaj"))
            reply = (f"Pakka {display_name}, "
                     + (f"{roll_note}, is liye hum aap ko {when_label} call back "
                        f"karenge" if roll_note else
                        f"hum aap ko {when_label} call back karenge")
                     + (f" — {topic} ke baray me" if topic else "")
                     + ". Aap ki callback request note ho gayi hai "
                     + "aur Promise tracker me bhi darj hai.")
        else:
            reply = (f"Confirmed, {display_name}! "
                     + (f"{roll_note}, so I've booked {when_label}"
                        if roll_note else f"We'll call you back {when_label}")
                     + (f" about {topic}" if topic else "")
                     + ". Your callback is logged and tracked as "
                     + f"a promise due {when_label}.")
        G.record_conversation(graph, phone, display_name,
                              summary=message[:140], intent="callback")
        return {
            "intent": "callback",
            "triage_provider": "heuristic",
            "agent": "callback",
            "reply": reply,
            "llm_provider": "heuristic",
            "context_used": {"callback_id": cb_id,
                             "promise_id": pr_id,
                             "duplicate": duplicate,
                             "promised_at": when_dt.isoformat(),
                             "promised_at_local": timeutil.fmt_ms(promised_ms, tz),
                             "rolled_from": (rolled_from.isoformat()
                                             if rolled_from else None),
                             "timezone": str(tz)},
            "actions_taken": (["callback already tracked — no duplicate created"]
                              if duplicate else
                              [f"created callback due {when_label}",
                               "tracked as a promise in the Promise tracker"])
                             + ([f"requested time had passed — explained the "
                                 f"roll to {when_label}"] if roll_note else []),
            "returning_customer": returning,
            "lang": lang,
            "timezone": str(tz),
        }

    # Staff-commitment offer BEFORE triage: a team member's promise typed
    # into the chat ("I'll call you back at 3", "I'll send you the price
    # sheet tomorrow") is the product's core case, but the customer
    # callback detector above does not match staff phrasing — it fell
    # through to a generic reply and nothing was logged (review
    # 2026-12-20). Offer to log it as a tracked promise; a human
    # confirms in the Promise Tracker preview, so nothing is saved
    # from the chat alone.
    if _detect_staff_commitment(message):
        if lang == "ur":
            reply = ("Ye hamari team ka wada lagta hai. Neeche wala button "
                     "dabayein — ye Promise Tracker me darj ho jayega aur "
                     "Promise Watch is ki deadline ki nigrani karega.")
        else:
            reply = ("That sounds like a promise from our team. Tap "
                     "\"Log this promise\" below and I'll put it in the "
                     "Promise Tracker, where Promise Watch guards the "
                     "deadline — you'll confirm the details before "
                     "anything is saved.")
        G.record_conversation(graph, phone, display_name,
                              summary=message[:140],
                              intent="staff_promise_offer")
        return {
            "intent": "staff_promise",
            "triage_provider": "heuristic",
            "agent": "callback",
            "reply": reply,
            "llm_provider": "heuristic",
            "context_used": {"staff_promise_text": message,
                             "customer_name": display_name,
                             "customer_phone": phone,
                             "timezone": str(tz)},
            "actions_taken": ["offered to log the staff promise"],
            "returning_customer": returning,
            "lang": lang,
            "timezone": str(tz),
        }

    # Test-drive confirmation BEFORE triage: "1pm" or "yes, book it" after
    # a slot offer completes the booking instead of re-listing cars.
    td_pick = _detect_testdrive_booking(message, phone)
    if td_pick:
        slot, vehicle = td_pick
        pending = _PENDING_TESTDRIVE[phone]
        suffix, action, booked = _complete_testdrive_booking(
            graph, phone, display_name, pending, slot, vehicle, lang, tz)
        reply = (f"Perfect, {display_name}!" if lang != "ur"
                 else f"Bohat khoob, {display_name}!") + suffix
        G.record_conversation(graph, phone, display_name,
                              summary=message[:140], intent="testdrive")
        return {
            "intent": "testdrive",
            "triage_provider": "heuristic",
            "agent": "sales",
            "reply": reply,
            "llm_provider": "heuristic",
            "context_used": {"testdrive_booked": booked,
                             "vehicle": _vehicle_label(vehicle),
                             "date": pending["date"], "slot": slot,
                             "timezone": str(tz)},
            "actions_taken": [action],
            "returning_customer": returning,
            "lang": lang,
            "timezone": str(tz),
        }

    intent, triage_provider = triage(message)

    if intent == "sales":
        res = sales_agent(graph, phone, display_name, message, customer, returning=returning, lang=lang, tz=tz)
    elif intent == "finance":
        res = finance_agent(graph, phone, display_name, message, customer, returning=returning, lang=lang)
    elif intent == "service":
        res = service_agent(graph, phone, display_name, message, customer, returning=returning, lang=lang)
    elif intent == "policy":
        res = policy_agent(graph, phone, display_name, message, customer, returning=returning, lang=lang)
    else:
        res = general_agent(graph, phone, display_name, message, customer, returning=returning, lang=lang)

    # Write memory back: every turn becomes graph history (Track 2)
    G.record_conversation(graph, phone, display_name,
                          summary=message[:140], intent=intent)

    return {
        "intent": intent,
        "triage_provider": triage_provider,
        "agent": res["agent"],
        "reply": res["reply"],
        "llm_provider": res["provider"],
        "context_used": res["context_used"],
        "actions_taken": res["actions"],
        "returning_customer": returning,
        "lang": lang,
        "timezone": str(tz),
    }


def churn_report(graph) -> dict:
    """Manager view: who might churn? Agent acts on connected data (Track 1)."""
    at_risk = G.churn_risk_customers(graph)
    return {"at_risk": at_risk,
            "count": len(at_risk),
            "note": "customers with unresolved HIGH-priority tickets"}


# ---------------------------------------------------------------------------
# Promise Watch agent — promise -> deadline -> reminder -> escalation -> log
#
# A sweep agent (Graph Hacks Day-1): every run classifies all open promises
# against their deadlines, generates reminders for promises due soon, escalates
# overdue promises exactly like a churn-risk case (staff WhatsApp message +
# n8n webhook when configured), and writes EVERY step into the Alert Log
# delivery trail. Never double-escalates: the log itself is the dedupe source.
# ---------------------------------------------------------------------------

DUE_SOON_MS = 24 * 3600 * 1000  # a promise "due soon" when < 24h remain


def _fmt_dur(ms: int | None) -> str:
    ms = max(0, int(ms or 0))
    total_min = ms // 60000
    if total_min < 1:
        return "<1m"
    d, rem = divmod(total_min, 24 * 60)
    h, m = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def _already_logged(graph, event: str, ref_id: str) -> bool:
    """The Alert Log is the dedupe source: one reminder / escalation per promise."""
    try:
        alerts = G.list_alerts(graph, 200)
    except Exception:
        return False
    return any(a.get("event") == event and a.get("ref_id") == ref_id for a in alerts)


def _reminder_message(p: dict) -> str:
    when = ("overdue by " + _fmt_dur(p.get("overdue_ms")) if p.get("overdue")
            else "due in " + _fmt_dur(p.get("due_in_ms")))
    return (f"Hi {p.get('staff')}, this is Dealership Brain. Your promise to "
            f"{p.get('customer_name')} — “{p.get('promise')}” — is {when}. "
            f"Please update {p.get('customer_phone')} today. — Velocity Motors")


def promise_watch(graph, dry_run: bool = False, tz=None) -> dict:
    """One sweep of the promise-completion workflow.

    dry_run=True  -> classify only, no side effects (read-only tracking view).
    dry_run=False -> also log reminders + fire escalations for newly-flagged items.
    Returns the full plan plus every action taken (or that WOULD be taken).
    """
    promises = G.list_promises(graph)
    plan = {"overdue": [], "due_soon": [], "ok": [], "done": []}
    for p in promises:
        if p.get("status") == "done":
            plan["done"].append(p["id"])
        elif p.get("overdue"):
            plan["overdue"].append(p)
        elif (p.get("due_in_ms") or 0) <= DUE_SOON_MS:
            plan["due_soon"].append(p)
        else:
            plan["ok"].append(p["id"])

    actions = {"reminded": [], "escalated": [], "skipped": []}
    if not dry_run:
        # Reminders: due soon -> log a reminder entry (no webhook; internal).
        for p in plan["due_soon"]:
            if _already_logged(graph, "promise_reminder", p["id"]):
                actions["skipped"].append({"id": p["id"], "reason": "reminder already logged"})
                continue
            msg = _reminder_message(p)
            G.record_alert(graph, "promise_reminder", p["id"],
                           p.get("customer_name"), p.get("customer_phone"),
                           p.get("staff"),
                           f"Promise due in {_fmt_dur(p.get('due_in_ms'))}: “{p.get('promise')}”",
                           "reminder_logged", 0, msg)
            actions["reminded"].append({"id": p["id"], "customer": p.get("customer_name"),
                                       "promise": p.get("promise"), "message": msg})
        # Escalations: overdue -> churn-risk style escalation (webhook when
        # configured, ALWAYS recorded in the delivery log).
        for p in plan["overdue"]:
            if _already_logged(graph, "promise_overdue", p["id"]):
                actions["skipped"].append({"id": p["id"], "reason": "escalation already logged"})
                continue
            res = G.send_promise_alert(graph, p["id"], tz=tz)
            actions["escalated"].append({"id": p["id"], "customer": p.get("customer_name"),
                                        "promise": p.get("promise"),
                                        "sent": bool(res.get("sent")),
                                        "ok": bool(res.get("ok"))})
        # Approval routing: a recovery draft the manager did not approve
        # inside its window (15 min same-day, 30 next-day) moves to the
        # named backup approver; after hours it may be held for the
        # morning's first owner instead (workspace setting).
        sweep = G.approval_sweep(graph, tz=tz)
        actions["approval_moved_to_backup"] = sweep["moved_to_backup"]
        actions["approval_held_after_hours"] = sweep["held_after_hours"]

    return {
        "dry_run": dry_run,
        # Counts from the shared helper over this same list snapshot, so
        # the sweep summary always matches badges/tracker (one source).
        "counts": G.promise_counts_from(promises),
        "overdue": [
            {"id": p["id"], "customer_name": p.get("customer_name"),
             "customer_phone": p.get("customer_phone"), "staff": p.get("staff"),
             "promise": p.get("promise"), "deadline_at": p.get("deadline_at"),
             "overdue_ms": p.get("overdue_ms")}
            for p in plan["overdue"]],
        "due_soon": [
            {"id": p["id"], "customer_name": p.get("customer_name"),
             "customer_phone": p.get("customer_phone"), "staff": p.get("staff"),
             "promise": p.get("promise"), "deadline_at": p.get("deadline_at"),
             "due_in_ms": p.get("due_in_ms")}
            for p in plan["due_soon"]],
        "ok_count": len(plan["ok"]),
        "done_count": len(plan["done"]),
        "actions": actions,
        "note": "Velocity Motors demo data is fictional.",
    }
