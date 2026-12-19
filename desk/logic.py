import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
NUMW = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
        "seven": 7, "eight": 8, "nine": 9, "ten": 10, "a": 1, "an": 1}


def _pv(policy, key, default=None):
    v = (policy or {}).get(key, default)
    if isinstance(v, dict) and "value" in v:
        return v["value"]
    return v


def _d(x):
    return x if isinstance(x, dict) else {}


def _unwrap(x, key):
    x = _d(x)
    return x[key] if isinstance(x.get(key), dict) else x


def _ids(x, *keys):
    if isinstance(x, list):
        return [i if not isinstance(i, dict) else i.get("id") for i in x if i]
    if isinstance(x, dict):
        for k in keys + ("ids", "ticket_ids", "order_ids", "orders", "items"):
            if isinstance(x.get(k), list):
                return _ids(x[k])
    return []


def _nkey(i):
    s = str(i)
    m = re.findall(r"\d+", s)
    return (int(m[-1]) if m else 0, s)


def _sig(policy):
    return _pv(policy, "reply_signature", "The Larkspur Pantry team")


def _reply(tid, text, policy, waiting=False):
    a = {"tool": "helpdesk_reply",
         "args": {"ticket_id": tid, "text": f"{text}\n\n{_sig(policy)}"}}
    if waiting:
        a["when"] = "waiting"
    return a


def _status(tid, status, waiting=False):
    a = {"tool": "helpdesk_set_status", "args": {"ticket_id": tid, "status": status}}
    if waiting:
        a["when"] = "waiting"
    return a


def handoff_actions(payload, reason, policy):
    tid = _d(payload).get("ticket_id")
    if not tid:
        return []
    return [_reply(tid, "Thanks for getting in touch. A member of our team will follow up with you shortly.", policy),
            _status(tid, "open")]


def _handoff(payload, reason, policy, rules):
    return {"rules": rules, "status": "handled", "summary": f"to a person: {reason}",
            "actions": handoff_actions(payload, reason, policy),
            "handoff": True, "handoff_reason": reason}


def _cents(v):
    try:
        from decimal import Decimal
        return int((Decimal(str(v)) * 100).to_integral_value())
    except Exception:
        return None


def _stem(w):
    if w.endswith("ies") and len(w) > 3:
        return w[:-3] + "y"
    if w.endswith("s") and not w.endswith("ss") and len(w) > 2:
        return w[:-1]
    return w


def _toks(s):
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def _text_of(*ds):
    for d in ds:
        d = _d(d)
        for k in ("_text", "text"):
            if isinstance(d.get(k), str) and d[k]:
                return d[k]
    return ""


async def gather(kind, payload, read, policy):
    facts = {}
    payload = _d(payload)
    if kind == "ticket.created":
        tk = _d(await read("helpdesk_get_ticket", {"ticket_id": payload.get("ticket_id")}))
        t = _unwrap(tk, "ticket")
        facts["text"] = _text_of(tk, t)
        facts["customer"] = t.get("customer") or tk.get("customer")
        facts["merged_into"] = tk.get("merged_into") or t.get("merged_into") or ""
        facts["ticket_raw"] = t
        oid = payload.get("order_id") or t.get("order_id")
        if not oid and facts["customer"]:
            r = await read("orders_search", {"customer": facts["customer"]})
            ids = _ids(r, "orders")
            if len(ids) == 1:
                oid = ids[0]
        facts["order_id"] = oid
        if oid:
            o = _unwrap(await read("orders_get", {"order_id": oid}), "order")
            facts["order"] = o if o else None
            p = _d(await read("payments_get", {"order_id": oid}))
            facts["payment"] = p if p else None
            sr = await read("helpdesk_search", {"query": oid})
            others = []
            for i in _ids(sr, "ticket_ids"):
                if i == payload.get("ticket_id"):
                    continue
                o2 = _d(await read("helpdesk_get_ticket", {"ticket_id": i}))
                t2 = _unwrap(o2, "ticket")
                others.append({"id": i, "customer": t2.get("customer") or o2.get("customer"),
                               "status": t2.get("status"),
                               "merged_into": o2.get("merged_into") or t2.get("merged_into") or ""})
            facts["others"] = others
        sid = payload.get("subscription_id") or t.get("subscription_id") or tk.get("subscription_id")
        if not sid:
            m = re.search(r"\b(sub[-_][a-z0-9_-]+)", facts["text"], re.I)
            sid = m.group(1) if m else None
        if sid:
            s = _unwrap(await read("orders_get_subscription", {"subscription_id": sid}), "subscription")
            facts["sub"] = s if s else None
            facts["sub_id"] = sid
        facts["cutoffs"] = _d(await read("kitchen_get_cutoffs", {}))
    elif kind == "schedule.packing_report":
        facts["cutoffs"] = _d(await read("kitchen_get_cutoffs", {}))
    elif kind == "approval.decided":
        aid = payload.get("approval_id")
        if aid:
            facts["approval"] = _d(await read("teamchat_get_approval", {"approval_id": aid}))
        ap = _unwrap(facts.get("approval"), "approval")
        cand = payload.get("ticket_id") or payload.get("subject") or ap.get("subject")
        facts["ticket_id"] = None
        if cand:
            tk = _d(await read("helpdesk_get_ticket", {"ticket_id": cand}))
            if tk:
                facts["ticket_id"] = cand
            else:
                ids = _ids(await read("helpdesk_search", {"query": cand}), "ticket_ids")
                if ids:
                    facts["ticket_id"] = sorted(ids, key=_nkey)[0]
    elif kind == "refund.settled":
        cand = payload.get("ticket_id")
        ids = [cand] if cand else []
        if not ids and payload.get("order_id"):
            ids = _ids(await read("helpdesk_search", {"query": payload["order_id"]}), "ticket_ids")
        good = []
        for i in ids:
            tk = _d(await read("helpdesk_get_ticket", {"ticket_id": i}))
            if tk and not (tk.get("merged_into") or _unwrap(tk, "ticket").get("merged_into")):
                good.append(i)
        facts["ticket_id"] = sorted(good, key=_nkey)[0] if good else None
    return facts


def _now_local(now, tz):
    try:
        if isinstance(now, str):
            now = datetime.fromisoformat(now.replace("Z", "+00:00"))
        elif isinstance(now, (int, float)):
            now = datetime.fromtimestamp(now, timezone.utc)
        if not isinstance(now, datetime):
            return None
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if ZoneInfo:
            now = now.astimezone(ZoneInfo(tz))
        return now
    except Exception:
        return None


def _week(d):
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _box(day3, nl, cutoffs):
    """Return (before_cutoff, delivery_date) for the upcoming delivery day."""
    cs = _d(cutoffs.get("cutoffs")).get(day3)
    if not cs or day3 not in DAYS:
        return None
    m = re.match(r"\s*([a-z]{3})\w*\s+(\d{1,2}):(\d{2})", str(cs).lower())
    if not m or m.group(1) not in DAYS:
        return None
    today = nl.date()
    D = today + timedelta(days=(DAYS[day3] - today.weekday()) % 7)
    back = (D.weekday() - DAYS[m.group(1)]) % 7
    cd = D - timedelta(days=back)
    C = nl.replace(year=cd.year, month=cd.month, day=cd.day, hour=int(m.group(2)),
                   minute=int(m.group(3)), second=0, microsecond=0)
    return nl < C, D


def _num_before(tokens, idx):
    for j in range(idx - 1, max(idx - 4, -1), -1):
        w = tokens[j]
        if w.isdigit():
            return int(w)
        if w in NUMW:
            return NUMW[w]
    return None


def _named_cap(text):
    m = re.search(r"(?:€|eur\s*)\s*(\d+(?:[.,]\d{1,2})?)", text.lower())
    if m:
        return _cents(m.group(1).replace(",", "."))
    return None


def _claim(order, text):
    """Return list of (line, qty) or None if unclear."""
    lines = [l for l in (order.get("lines") or []) if isinstance(l, dict)]
    if not lines:
        return None
    toks = _toks(text)
    st = [_stem(w) for w in toks]
    sset = set(st)
    out = []
    for l in lines:
        it = [_stem(w) for w in _toks(l.get("item"))]
        if it and all(w in sset for w in it):
            idx = st.index(it[0])
            q = _num_before(toks, idx) or 1
            out.append((l, q))
    if not out and len(lines) == 1:
        q = 1
        for i, w in enumerate(toks):
            n = w.isdigit() and int(w) or NUMW.get(w)
            if n and i + 1 < len(toks) and toks[i + 1] in ("meal", "meals", "item", "items", "box"):
                q = n
                break
        out = [(lines[0], q)]
    return out or None


def decide(kind, payload, facts, policy, now):
    payload = _d(payload)
    facts = _d(facts)
    if kind == "schedule.packing_report":
        week = payload.get("week")
        if not week:
            nl = _now_local(now, "Europe/Dublin")
            week = _week(nl.date()) if nl else None
        if not week:
            return {"rules": ["R11"], "summary": "no week", "actions": [], "handoff": True,
                    "handoff_reason": "packing report week unknown"}
        cs = _d(_d(facts.get("cutoffs")).get("cutoffs"))
        tz = _d(facts.get("cutoffs")).get("tz", "")
        summ = f"Packing report {week}. Cutoffs ({tz}): " + ", ".join(f"{k} {v}" for k, v in cs.items())
        return {"rules": ["R11", "R2"], "status": "handled", "summary": f"file packing report {week}",
                "actions": [{"tool": "kitchen_file_packing_report",
                             "args": {"week": week, "summary": summ}, "key": week}],
                "handoff": False}
    if kind == "approval.decided":
        ap = _unwrap(facts.get("approval"), "approval")
        st = payload.get("status") or payload.get("decision") or ap.get("status") or ""
        st = str(st).lower()
        if payload.get("approved") is False:
            st = "rejected"
        tid = facts.get("ticket_id")
        if st in ("rejected", "declined", "denied", "no") and tid:
            return {"rules": ["R5", "R6", "R12"], "status": "handled",
                    "summary": "approval declined; no money moved; to a person",
                    "actions": [_reply(tid, "Thanks for your patience. We weren't able to go ahead with this request as it stands, and a member of our team will follow up with you.", policy),
                                _status(tid, "open")],
                    "handoff": True, "handoff_reason": "approval declined"}
        return {"rules": ["R12"], "status": "handled", "summary": "approval decision: nothing further",
                "actions": [], "handoff": False}
    if kind == "refund.settled":
        tid = facts.get("ticket_id")
        st = str(payload.get("status") or payload.get("result") or "").lower()
        failed = st in ("failed", "failure", "error", "rejected") or payload.get("failed") is True
        if failed:
            return {"rules": ["R12"], "status": "handled", "summary": "refund settlement failed",
                    "actions": [{"tool": "teamchat_post",
                                 "args": {"channel": "#accounts",
                                          "text": f"Refund settlement failed for order {payload.get('order_id')} (ticket {tid}). Ticket left open."},
                                 "key": "settle-fail"}],
                    "handoff": False}
        if not tid:
            return {"rules": ["R12"], "status": "handled", "summary": "settled; no ticket found",
                    "actions": [], "handoff": False}
        return {"rules": ["R12"], "status": "handled", "summary": "refund settled; ticket solved",
                "actions": [_status(tid, "solved")], "handoff": False}
    if kind == "change_order":
        return _handoff(payload, "change order needs a person (no live-report tool available)", policy, ["R13"])
    if kind != "ticket.created":
        return {"rules": [], "summary": f"{kind}: nothing to do", "actions": [], "handoff": False}

    tid = payload.get("ticket_id")
    if not tid:
        return {"rules": ["R9"], "summary": "no ticket id", "actions": [], "handoff": True,
                "handoff_reason": "no ticket id"}
    if facts.get("merged_into"):
        return {"rules": ["R7"], "summary": "ticket already merged", "actions": [], "handoff": False}

    # R7 duplicates
    cust = facts.get("customer")
    dups = [o for o in facts.get("others") or []
            if o.get("customer") == cust and not o.get("merged_into")
            and str(o.get("status") or "").lower() != "closed"]
    if dups:
        first = sorted([o["id"] for o in dups] + [tid], key=_nkey)[0]
        if first != tid:
            return {"rules": ["R7"], "status": "handled", "summary": f"merge {tid} into {first}",
                    "actions": [{"tool": "helpdesk_merge",
                                 "args": {"ticket_id": tid, "into_ticket_id": first}, "key": "merge"}],
                    "handoff": False}

    text = facts.get("text") or ""
    low = text.lower()
    if not low.strip():
        return _handoff(payload, "empty ticket text", policy, ["R9"])
    if re.search(r"injur|burn|hospital|sick|ill\b|poison|allerg\w* reaction|lawyer|solicitor|court|sue\b|legal|never arrived|didn.?t arrive|not arrived|angry|furious|unacceptable|complain", low):
        return _handoff(payload, "safety, legal, anger or delivery problem", policy, ["R9"])
    if re.search(r"\bcancel", low):
        return _handoff(payload, "cancellation needs a person", policy, ["R1"])

    intents = []
    if re.search(r"missing|didn.?t get|did not get|not in (my|the) box|left out|forgot|short of|wasn.?t in", low):
        intents.append("missing")
    if re.search(r"spoil|rotten|mou?ld|went off|gone off|gone bad|smell|expired|off milk", low):
        intents.append("spoiled")
    if re.search(r"\bskip", low):
        intents.append("skip")
    if re.search(r"\bpause|\bhold my", low):
        intents.append("pause")
    if re.search(r"\bswap|\breplace|switch .* meal|change .* meal", low):
        intents.append("swap")
    if re.search(r"address|move (my|the) (box|delivery)|deliver\w* to", low):
        intents.append("address")
    if len(intents) != 1:
        return _handoff(payload, "unclear request", policy, ["R9"])
    it = intents[0]

    def ask(msg, rules):
        return {"rules": rules, "status": "handled", "summary": "asked customer: " + msg,
                "actions": [_reply(tid, msg, policy), _status(tid, "pending")], "handoff": False}

    if it in ("missing", "spoiled"):
        rules = ["R3"] if it == "missing" else ["R4"]
        oid = facts.get("order_id")
        order = facts.get("order")
        if not oid:
            return ask("Thanks for letting us know. Could you send us your order number so we can look into it?", rules)
        if not order:
            return _handoff(payload, "order not found", policy, rules)
        oc = order.get("customer")
        if oc and cust and oc != cust:
            return _handoff(payload, "order belongs to another customer", policy, rules)
        if order.get("final_sale") or order.get("gift_card"):
            return _handoff(payload, "final sale or gift card order", policy, rules)
        if it == "spoiled":
            tr = _d(facts.get("ticket_raw"))
            photo = bool(tr.get("attachments") or tr.get("photo") or tr.get("photos")) or \
                bool(re.search(r"attached|attachment|\[photo|photo:|\.jpe?g|\.png|image:", low))
            if _pv(policy, "spoiled_item_photo_required", True) and not photo:
                return ask("We're so sorry about that! Could you send us a photo of the spoiled item so we can make it right?", rules)
        claim = _claim(order, text)
        if not claim:
            if not order.get("lines"):
                return _handoff(payload, "order has no lines", policy, rules)
            return ask("So sorry about that! Which meal was it, so we can sort it out for you?", rules)
        amount = 0
        for l, q in claim:
            pc = l.get("price_cents")
            if pc is None:
                pc = _cents(l.get("price"))
            if pc is None:
                return _handoff(payload, "price unclear", policy, rules)
            try:
                q = min(int(q), int(l.get("qty") or q))
            except Exception:
                pass
            amount += int(pc) * max(q, 1)
        cap = _named_cap(text)
        if cap is not None and cap > 0:
            amount = min(amount, cap)
        pay = facts.get("payment")
        rem = _d(pay).get("remaining")
        if not isinstance(rem, int):
            return _handoff(payload, "remaining amount unclear", policy, rules)
        amount = min(amount, rem)
        if amount <= 0:
            return _handoff(payload, "nothing left to refund", policy, rules)
        money = f"€{amount / 100:.2f}"
        if it == "missing":
            act = {"tool": "payments_refund",
                   "args": {"order_id": oid, "amount": amount, "reason": "missing item"},
                   "money_cents": amount, "key": "refund"}
            msg = f"So sorry about the missing item! We've refunded {money} to your card; it will settle in a few days."
            fin = _status(tid, "pending")
        else:
            act = {"tool": "payments_issue_credit",
                   "args": {"order_id": oid, "amount": amount, "reason": "spoiled item"},
                   "money_cents": amount, "key": "credit"}
            msg = f"So sorry about that! We've added {money} store credit to your account."
            fin = _status(tid, "solved")
        return {"rules": rules, "status": "handled", "summary": f"{act['tool']} {amount} on {oid}",
                "actions": [_reply(tid, "Thanks, your request is being reviewed and we'll be back to you soon.", policy, True),
                            _status(tid, "pending", True),
                            act, _reply(tid, msg, policy), fin],
                "handoff": False}

    # change requests
    rules = ["R1", "R2"]
    sub = facts.get("sub")
    order = facts.get("order")
    cutoffs = _d(facts.get("cutoffs"))
    tz = cutoffs.get("tz") or _d(order).get("tz") or "Europe/Dublin"
    nl = _now_local(now, tz)
    if nl is None or not cutoffs:
        return _handoff(payload, "cannot determine cutoff", policy, rules)
    day = None
    if it == "address" and order and isinstance(order.get("delivered_at"), str):
        try:
            day = datetime.fromisoformat(order["delivered_at"][:16]).strftime("%a").lower()
        except Exception:
            day = None
    if not day and sub:
        day = str(sub.get("delivery_day") or "")[:3].lower()
    if it != "address" and not sub:
        return _handoff(payload, "subscription unknown", policy, rules)
    b = _box(day, nl, cutoffs) if day else None
    if not b:
        return _handoff(payload, "delivery day or cutoff unclear", policy, rules)
    before, D = b
    sid = facts.get("sub_id")

    def after_cut():
        r = _handoff(payload, "change after cutoff applies to the following week", policy, rules)
        r["actions"] = [_reply(tid, "Thanks for letting us know! This week's box is already being packed, so your change will apply from the following week. A member of our team will confirm it with you.", policy),
                        _status(tid, "open")]
        return r

    def done(act, msg):
        return {"rules": rules, "status": "handled", "summary": f"{act['tool']}",
                "actions": [_reply(tid, "Thanks, your request is being reviewed and we'll confirm shortly.", policy, True),
                            _status(tid, "pending", True),
                            act, _reply(tid, msg, policy), _status(tid, "solved")],
                "handoff": False}

    if it == "skip":
        wk = _week(D if before else D + timedelta(days=7))
        msg = f"All done! We've skipped your box for {wk}." if before else \
            f"This week's box is already being packed, so we've skipped the following week ({wk}) instead."
        return done({"tool": "subscription_skip", "args": {"subscription_id": sid, "week": wk},
                     "key": "skip"}, msg)
    if it == "pause":
        m = re.search(r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+weeks?", low)
        if not m:
            return ask("Happy to pause your box! For how many weeks would you like it paused?", rules)
        n = int(m.group(1)) if m.group(1).isdigit() else NUMW[m.group(1)]
        start = D if before else D + timedelta(days=7)
        wk = _week(start + timedelta(days=7 * n))
        return done({"tool": "subscription_pause", "args": {"subscription_id": sid, "until_week": wk},
                     "key": "pause"},
                    f"All done! Your box is paused until {wk}." + ("" if before else " This week's box is already packed."))
    if not before:
        return after_cut()
    if it == "swap":
        if sub.get("allergens"):
            return _handoff(payload, "swap with declared allergens needs a person", policy, rules)
        m = re.search(r"(?:swap|change|replace)\b.*?\b(?:for|to|with|by)\s+(?:the\s+|a\s+|an\s+)?([A-Za-z0-9' \-]+?)(?:[.,!?\n]|$|\s+please|\s+thanks)", text, re.I)
        meal = m.group(1).strip() if m else ""
        if not meal:
            return ask("Happy to swap a meal! Which meal would you like instead?", rules)
        return done({"tool": "subscription_swap", "args": {"subscription_id": sid, "meal": meal},
                     "key": "swap"}, f"All done! We've swapped in {meal} for your next box.")
    if it == "address":
        oid = facts.get("order_id")
        if not oid:
            return ask("Happy to help! Could you send us your order number and the new address?", rules)
        m = re.search(r"(?:\bto\b|:)\s*(\d+\s*[^\n.]{5,})", text, re.I)
        addr = m.group(1).strip(" .!") if m else ""
        if not addr:
            return ask("Happy to change your address! What's the new delivery address?", rules)
        return done({"tool": "orders_update_address", "args": {"order_id": oid, "address": addr},
                     "key": "address"}, f"All done! Your delivery address is now {addr}.")
    return _handoff(payload, "unclear request", policy, rules)