"""The fixed frame of every product the harness builds for a NEW client (Friday).

Construction picture: the coding agent designs the rooms (logic.py: what to read, what to decide);
this frame is the structure and the safety systems that every building gets, written and tested by
hand, never by the agent:
  * it reads the world only through READ tools and changes it only through the actions decide()
    returns, after checking each one (guard): the tool exists, it is a write tool, money is within
    the policy limit or waits for approval;
  * every write carries an idempotency key built from the delivery's subject ("TK-7:refund:0"),
    so a repeat or a retry can never act twice; a re-delivered subject returns its first answer;
  * temporary failures (503, timeout) are retried, then the delivery is deferred (retry_later);
  * a refusal it did not expect hands the case to a person with a note, and moves no money;
  * whatever needs approval (policy "approval_rules": money above or at a limit, or any change for
    some customers) is held, asked for in the right team chat channel(s), and carried out once, after
    EVERY approver said yes. The frame decides this; decide() returns its real actions as if allowed.

logic.py (generated) must define:
  async def gather(kind, payload, read, policy) -> dict      # facts, using read(tool, args) only
  def decide(kind, payload, facts, policy, now) -> dict       # the plan, no I/O
Customer words: every dict in a read answer that has words (text, body, message, description, content,
subject) also carries them all joined under "_text". Read the customer's words from "_text".
Amounts written as text ("price": "12.50") also get the integer cents beside them ("price_cents": 1250).
A read with an unknown id answers {}.
The plan: {"rules": ["R1"], "status": "handled" | "deferred", "summary": str,
           "actions": [{"tool": str, "args": dict, "money_cents": int (optional), "key": str (optional)}],
           "handoff": bool, "handoff_reason": str,
           "needs_approval": "<approval rule id>" (optional: only for a condition the frame cannot see)}
"""

import asyncio
import copy
import json
import logging
import os
import re
import time

log = logging.getLogger("desk")

RETRY_DELAYS = (0.5, 1, 2, 4)
READ_VERBS = {"get", "list", "find", "search", "read", "view", "query", "lookup", "fetch", "check", "count", "customer"}
TEMPORARY = ("503", "unavailable", "timeout", "temporar", "try again", "rate_limit", "429")


class Refused(Exception):
    pass


class ServiceDown(Exception):
    pass


def is_read_tool(name: str) -> bool:
    """service_verb_rest: payments_get_order -> "get" (read); helpdesk_set_status -> "set" (write)."""
    short = name.split(".")[-1].split("__")[-1]
    parts = short.split("_")
    verb = parts[1] if len(parts) > 1 else parts[0]
    return verb in READ_VERBS


MONEY_VERBS = ("refund", "credit", "charge", "payout", "compensat", "reimburs", "transfer", "pay")
AMOUNT_FIELDS = ("amount_cents", "amount", "cents", "value_cents", "total_cents")


def is_money_tool(name: str) -> bool:
    """payments_refund_line, billing_issue_credit, ... (the verb part, never the service name)."""
    short = name.split(".")[-1].split("__")[-1]
    rest = "_".join(short.split("_")[1:]) or short
    return not is_read_tool(name) and any(v in rest for v in MONEY_VERBS)


def money_of(tool: str, args: dict, declared=None) -> int:
    """The cents an action moves. Declared money_cents wins; otherwise, for a money tool, the amount
    argument counts (17 Dec rehearsal: generated code called payments_refund_line without money_cents,
    so the old frame counted $0 and skipped the approval check). A non-whole amount is refused."""
    if declared is not None:
        return declared
    if not is_money_tool(tool):
        return 0
    for field in AMOUNT_FIELDS:
        if field in args:
            value = args[field]
            if isinstance(value, float) and value.is_integer():
                value = int(value)   # 9500.0 is whole cents; 95.5 is not
                args[field] = value
            if isinstance(value, bool) or not isinstance(value, int):
                raise Refused(f"{tool}: amount {value!r} is not whole cents")
            return value
    return 0


# Writes that only talk or tidy up. Every other write changes something for the customer.
HOUSEKEEPING = {"reply", "note", "post", "message", "comment", "status", "tag", "merge", "report", "notify",
                "email", "log", "escalate", "approval"}


def is_change(tool: str) -> bool:
    """orders_update_address, subscription_skip, payments_refund ... but not helpdesk_reply."""
    if is_read_tool(tool):
        return False
    short = tool.split(".")[-1].split("__")[-1]
    return is_money_tool(tool) or not (set(short.split("_")) & HOUSEKEEPING)


def has_value_starting(value, prefix: str, key: str = "") -> bool:
    """Is there a field anywhere whose value starts with prefix (customer "office-acme")? The field's name
    differs per world, so only the value counts. Customer words are skipped: they are never evidence."""
    if isinstance(value, dict):
        return any(has_value_starting(v, prefix, str(k)) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_value_starting(v, prefix, key) for v in value)
    return isinstance(value, str) and key not in TEXT_FIELDS and key != "_text" and value.startswith(prefix)


def unwrap(result):
    """{"ok", "data": {"status", "response"}} -> response; anything else as it is."""
    if isinstance(result, dict) and isinstance(result.get("data"), dict):
        d = result["data"]
        return d.get("response", d)
    return result


TEXT_FIELDS = ("subject", "text", "body", "message", "description", "content")
TEXT_ALIASES = ("text", "body", "message")


def with_words(answer, depth: int = 0):
    """18 Dec rehearsal 5: the world put the customer's words in "text"; the builder read "subject" and
    "body" (the inspector's guess), found nothing and sent every ticket to a person. Every read answer
    now carries the words under "_text", and "text"/"body"/"message" are filled in when missing, so a
    guessed field name still finds them. Only adds keys; never changes or removes the world's own."""
    if depth > 3:
        return answer
    if isinstance(answer, list):
        return [with_words(x, depth + 1) for x in answer]
    if not isinstance(answer, dict):
        return answer
    out = {k: with_words(v, depth + 1) if isinstance(v, (dict, list)) else v for k, v in answer.items()}
    for k, v in answer.items():   # Larkspur run 2: "price": "12.50" next to totals in whole cents
        if k not in TEXT_FIELDS and isinstance(v, str) and re.fullmatch(r"\d{1,9}\.\d\d", v):
            out.setdefault(f"{k}_cents", int(v.replace(".", "")))
    words = list(dict.fromkeys(v.strip() for k in TEXT_FIELDS
                               if isinstance(v := answer.get(k), str) and v.strip()))
    if words:
        joined = "\n".join(words)
        out.setdefault("_text", joined)
        for k in TEXT_ALIASES:
            if not (isinstance(out.get(k), str) and out[k].strip()):
                out[k] = joined
    return out


def error_text(result) -> str:
    if not isinstance(result, dict):
        return ""
    if result.get("error") not in (None, "", {}):
        return json.dumps(result["error"])[:300].lower()
    if result.get("ok") is False:
        return json.dumps(result)[:300].lower()
    d = result.get("data")
    if isinstance(d, dict):
        if d.get("status") not in (None, "ok"):
            return json.dumps({"status": d.get("status"), "response": d.get("response")})[:300].lower()
        inner = d.get("response")
        if isinstance(inner, dict) and inner.get("error") not in (None, "", {}):
            return json.dumps(inner)[:300].lower()
    return ""


def subject_of(kind: str, payload: dict, request_id: str) -> str:
    for k in ("ticket_id", "order_id", "subscription_id", "job_id", "case_id", "id"):
        if payload.get(k):
            extra = payload.get("week") or payload.get("date") or ""
            return f"{payload[k]}{':' + str(extra) if extra else ''}"
    if payload.get("job"):
        return f"{payload['job']}:{payload.get('week') or payload.get('date') or request_id}"
    return request_id


class Desk:
    def __init__(self, call, tools: dict, logic, policy: dict, data_dir: str):
        """call(tool, args) -> world answer; tools {name: properties}; logic = the generated module."""
        self._call, self.tools, self.logic, self.policy = call, tools or {}, logic, policy
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)

    # ---------------------------------------------------------------- memory files
    def _load(self, name: str) -> dict:
        try:
            with open(os.path.join(self.data_dir, name)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self, name: str, value: dict) -> None:
        path = os.path.join(self.data_dir, name)
        with open(path + ".tmp", "w") as f:
            json.dump(value, f, indent=2, default=str)
        os.replace(path + ".tmp", path)

    def _record(self, entry: dict) -> None:
        entry["at"] = time.time()
        with open(os.path.join(self.data_dir, "decisions.jsonl"), "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    # ---------------------------------------------------------------- calls
    async def call(self, tool: str, args: dict, retry: bool = True):
        if self.tools and tool not in self.tools:
            raise Refused(f"{tool}: this world has no such tool")
        allowed = self.tools.get(tool)
        if allowed:
            args = {k: v for k, v in args.items() if k in allowed}
        last = ""
        for delay in ((0, *RETRY_DELAYS) if retry else (0,)):
            if delay:
                await asyncio.sleep(delay)
            try:
                result = await self._call(tool, args)
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
                continue
            err = error_text(result)
            if not err:
                return unwrap(result)
            last = err
            if any(w in err for w in TEMPORARY):
                continue
            raise Refused(f"{tool}: {err}")
        raise ServiceDown(f"{tool}: {last}")

    async def read(self, tool: str, args: dict):
        if not is_read_tool(tool):
            raise Refused(f"{tool} is not a read tool; gather() may only read")
        try:
            return with_words(await self.call(tool, args))
        except Refused as exc:
            if (not self.tools or tool in self.tools) and re.search(r"not[_ ]found|unknown[_ ](id|order|ticket|customer|subscription)", str(exc)):
                return {}   # an unknown id is an answer, not a fault: the logic decides what it means
            raise

    # ---------------------------------------------------------------- entry point
    async def handle(self, kind: str, payload: dict, now: str, request_id: str) -> dict:
        if kind == "approval.decided":
            return await self.on_approval(payload)
        if kind == "approvals.sweep":
            return await self.sweep_approvals()
        if kind.endswith(".settled") or kind.startswith("webhook."):
            self._record({"kind": kind, "payload": payload})
            return {"status": "handled", "summary": f"{kind} noted"}
        subject = subject_of(kind, payload, request_id)
        done = self._load("finished.json")
        if subject in done:
            return {**done[subject], "summary": f"already answered: {done[subject]['summary']}"[:500]}
        seen = [copy.deepcopy(payload)]   # what the world said, kept apart from the generated code

        async def read(tool: str, args: dict):
            answer = await self.read(tool, args)
            seen.append(copy.deepcopy(answer))
            return answer
        try:
            facts = await self.logic.gather(kind, payload, read, self.policy)
            plan = self.logic.decide(kind, payload, facts, self.policy, now) or {}
            self._record({"subject": subject, "kind": kind, "payload": payload, "facts": facts, "plan": plan})
            answer = await self.carry_out(subject, plan, seen=seen, payload=payload)
        except ServiceDown as exc:
            return {"status": "deferred", "retry_later": True, "summary": f"service unavailable: {str(exc)[:150]}"}
        except Refused as exc:
            answer = await self.to_person(subject, payload, f"automatic handling stopped: {exc}")
        except Exception as exc:  # a bug in generated logic must never move money: hand it over
            log.exception("logic failed for %s", subject)
            answer = await self.to_person(subject, payload, f"logic error {type(exc).__name__}: {str(exc)[:150]}")
        if answer.get("status") != "deferred" or not answer.get("retry_later"):
            done[subject] = {"status": answer["status"], "summary": answer["summary"]}
            self._save("finished.json", done)
        return answer

    # ---------------------------------------------------------------- guard + execute
    def guard(self, plan: dict) -> list[dict]:
        actions = []
        for a in plan.get("actions") or []:
            tool = str(a.get("tool") or "")
            if not tool or (self.tools and tool not in self.tools):
                raise Refused(f"plan uses unknown tool {tool!r}")
            if is_read_tool(tool):
                continue  # reads belong in gather(); nothing to execute
            money = a.get("money_cents")
            if money is not None and (isinstance(money, bool) or not isinstance(money, int) or money < 0):
                raise Refused(f"bad money amount {money!r} for {tool}")
            if tool.endswith("request_approval"):
                continue  # approvals are the frame's job (carry_out); the plan's own request is ignored
            args = dict(a.get("args") or {})
            money = money_of(tool, args, money)
            if money < 0:
                raise Refused(f"bad money amount {money!r} for {tool}")
            actions.append({"tool": tool, "args": args, "money_cents": money or None, "key": a.get("key"),
                            "when": a.get("when") or "after"})
        return actions

    def approval_rules(self) -> list[dict]:
        """policy["approval_rules"]: [{"id", "applies_to": "money" | "changes", "limit": <name of a policy
        number, or cents> (optional), "at_limit": "needs_approval" | "allowed", "channel", "approver",
        "customer_starts_with": "office-" (optional), "tools": [...] (optional)}].
        The older single limit (approval_limit_cents + approval_channel) still works: ABOVE the limit,
        or at the limit too when approval_limit_inclusive is true."""
        rules = [r for r in self.policy.get("approval_rules") or [] if isinstance(r, dict)]
        if self.policy.get("approval_limit_cents") is not None and not any(r.get("limit") is not None for r in rules):
            rules.append({"id": "limit", "applies_to": "money", "limit": "approval_limit_cents",
                          "at_limit": "needs_approval" if self.policy.get("approval_limit_inclusive") else "allowed",
                          "channel": self.policy.get("approval_channel", "")})
        for i, r in enumerate(rules):
            r.setdefault("id", f"approval{i + 1}")
        return rules

    def _limit(self, rule: dict) -> int:
        """A number in cents, or the name of one. Not readable = 0: then every amount needs approval."""
        limit = rule.get("limit")
        if isinstance(limit, str):
            limit = self.policy.get(limit)
        return int(limit) if isinstance(limit, (int, float)) and not isinstance(limit, bool) else 0

    def approvals_needed(self, plan: dict, actions: list[dict], seen=()) -> list[dict]:
        """Which approval rules this plan falls under. When a rule is unclear, the answer is yes."""
        rules, needed = self.approval_rules(), []
        for r in rules:
            prefix = r.get("customer_starts_with")
            if prefix and not has_value_starting([list(seen), [a["args"] for a in actions]], str(prefix)):
                continue
            mine = [a for a in actions if not r.get("tools") or a["tool"] in r["tools"]]
            money = sum(a["money_cents"] or 0 for a in mine)
            if r.get("limit") is not None:
                limit = self._limit(r)
                hit = money > limit or (money == limit and money > 0 and r.get("at_limit") != "allowed")
            elif r.get("applies_to") == "money":
                hit = money > 0
            else:
                hit = any(a["money_cents"] or is_change(a["tool"]) for a in mine)
            if hit:
                needed.append(r)
        wants = plan.get("needs_approval") or any(str(a.get("tool", "")).endswith("request_approval")
                                                  for a in plan.get("actions") or [])
        if wants and not any(a["money_cents"] or is_change(a["tool"]) for a in actions):
            raise Refused("the plan asks for approval but holds no money or change action to approve: return "
                          "the real actions, the frame holds them and asks")
        if wants:
            named = [r for r in rules if r["id"] == wants]
            if named and named[0] not in needed:
                needed.append(named[0])
            elif not needed:
                needed.append(rules[0] if rules else {"id": "approval", "channel": self.policy.get("approval_channel", "")})
        return needed

    async def carry_out(self, subject: str, plan: dict, approved: bool = False, seen=(), payload=None) -> dict:
        # "approved" comes only from on_approval(), never from the generated plan.
        actions = self.guard(plan)
        needed = [] if approved else self.approvals_needed(plan, actions, seen)
        if needed:
            answer = await self.ask_approval(subject, plan, sum(a["money_cents"] or 0 for a in actions), needed, payload)
            waiting = [a for a in actions if a["when"] == "waiting" and not a["money_cents"] and not is_change(a["tool"])]
            if waiting:   # e.g. note + "your refund is being reviewed"; never money or a change
                done = await self.execute(subject + ":waiting", waiting)
                answer["summary"] = f"{answer['summary']}; meanwhile: {'; '.join(done)}"[:500]
            return answer
        done = await self.execute(subject, [a for a in actions if a["when"] != "waiting"])
        status = plan.get("status") or "handled"
        return {"status": status, "summary": f"{plan.get('summary', '')} ({', '.join(plan.get('rules') or [])}) "
                                             f"done: {'; '.join(done) or 'nothing'}"[:500]}

    async def execute(self, subject: str, actions: list[dict]) -> list[str]:
        done = []
        # money first, messages last: a refused message never stops a payment that is due
        order = sorted(range(len(actions)), key=lambda i: 0 if actions[i]["money_cents"] else 1)
        for i in order:
            a = actions[i]
            args = dict(a["args"])
            key = f"{subject}:{a['tool']}:{a['key'] or i}"
            if not self.tools or "idempotency_key" in (self.tools.get(a["tool"]) or {}):
                args.setdefault("idempotency_key", key)
            claim = os.path.join(self.data_dir, "sent", re.sub(r"[^A-Za-z0-9_.:-]", "_", key))
            os.makedirs(os.path.dirname(claim), exist_ok=True)
            if os.path.exists(claim):   # this exact write already went out (tools without keys too)
                done.append(f"{a['tool']} (already done)")
                continue
            try:
                await self.call(a["tool"], args)
            except Refused as exc:
                if a["money_cents"]:
                    raise
                log.warning("message step refused: %s", exc)
                done.append(f"{a['tool']} refused")
                continue
            open(claim, "w").close()
            done.append(a["tool"] + (f" {a['money_cents']}c" if a["money_cents"] else ""))
        return done

    async def to_person(self, subject: str, payload: dict, reason: str) -> dict:
        hook = getattr(self.logic, "handoff_actions", None)
        if hook:
            try:
                await self.execute(subject, self.guard({"actions": hook(payload, reason, self.policy)}))
            except Exception as exc:
                log.warning("hand-off actions failed for %s: %s", subject, exc)
        return {"status": "handled", "summary": f"passed to a person, no money moved ({reason[:200]})"}

    # ---------------------------------------------------------------- approvals
    async def ask_approval(self, subject: str, plan: dict, amount: int, needed: list[dict], payload=None) -> dict:
        """One request per approver. Each note on disk lists ALL approvals this plan needs, so a quick first
        "yes" can never release it while another request is still on its way."""
        tool = next((t for t in self.tools if t.endswith("request_approval")), "teamchat_request_approval")
        ids, names = [], [r["id"] for r in needed]
        for r in needed:
            many = len(needed) > 1
            args = {"amount": amount, "subject": subject, "reason": f"{', '.join(plan.get('rules') or [])}: "
                    f"{plan.get('summary', '')}"[:300],
                    "channel": str(r.get("channel") or self.policy.get("approval_channel", "")).lstrip("#"),
                    "idempotency_key": f"{subject}:approval" + (f":{r['id']}" if many else "")}
            answer = await self.call(tool, args)
            approval_id = str((answer or {}).get("approval_id") or (f"{subject}:{r['id']}" if many else subject))
            pending = self._load("pending-approvals.json")
            if approval_id not in pending:   # a retry must not wipe a decision that already came in
                pending[approval_id] = {"subject": subject, "plan": plan, "payload": payload or {}, "rule": r["id"],
                                        "needs": names, "decision": "", "done": False}
                self._save("pending-approvals.json", pending)
            ids.append(approval_id)
        return {"status": "deferred", "summary": f"{amount}c waits for approval {', '.join(ids)}"}

    def _take_claim(self, claim: str) -> bool:
        try:
            os.close(os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            if time.time() - os.path.getmtime(claim) < 120:
                return False
            os.utime(claim)   # left by a crash, or waiting for a second approver: safe to look again
            return True

    async def on_approval(self, data: dict) -> dict:
        data = data.get("data", data)
        approval_id = str(data.get("approval_id") or "")
        entry = self._load("pending-approvals.json").get(approval_id)
        if not entry or entry.get("done"):
            return {"status": "handled", "summary": f"approval {approval_id}: nothing to do"}
        claim = os.path.join(self.data_dir, f"approval-{re.sub(r'[^A-Za-z0-9_.-]', '_', approval_id)}.claim")
        if not self._take_claim(claim):
            return {"status": "handled", "summary": f"approval {approval_id} is being carried out already"}
        word = str(data.get("decision") or data.get("status") or "").lower()
        yes = word.startswith("approv")
        subject = entry["subject"]
        # Write the decision down and look at the others in one go (no await in between).
        pending = self._load("pending-approvals.json")
        pending[approval_id]["decision"] = "approved" if yes else (word or "not approved")
        self._save("pending-approvals.json", pending)
        yeses = {e.get("rule") for e in pending.values() if e["subject"] == subject and e.get("decision") == "approved"}
        missing = [n for n in entry.get("needs") or [entry.get("rule")] if n not in yeses]
        if yes and missing:
            return {"status": "deferred", "summary": f"approval {approval_id} approved; still waiting for {', '.join(map(str, missing))}"}
        try:
            if yes:
                answer = await self.carry_out(subject, entry["plan"], approved=True)
            else:
                answer = await self.to_person(subject, entry.get("payload") or {},
                                              f"approval {approval_id} {word or 'not approved'}")
        except ServiceDown as exc:
            # Give the claim back, or an outage here would lose an approved payment for good. Trying
            # again cannot pay twice: every write has a fixed key and finished writes are remembered.
            os.remove(claim)
            return {"status": "deferred", "retry_later": True, "summary": f"service unavailable: {str(exc)[:150]}"}
        pending = self._load("pending-approvals.json")
        for e in pending.values():   # the whole delivery is settled, also its other approvals
            if e["subject"] == subject:
                e["done"] = True
        self._save("pending-approvals.json", pending)
        return answer

    async def sweep_approvals(self) -> dict:
        tool = next((t for t in self.tools if t.endswith("get_approval")), None)
        if not tool:
            return {"status": "handled", "summary": "no approval lookup tool"}
        out = []
        for approval_id, entry in self._load("pending-approvals.json").items():
            if entry.get("done"):
                continue
            answer = await self.call(tool, {"approval_id": approval_id})
            word = str((answer or {}).get("decision") or (answer or {}).get("status") or "").lower()
            if word.startswith(("approv", "reject", "declin", "denied", "expir", "cancel")):
                out.append((await self.on_approval({"approval_id": approval_id, "decision": word}))["summary"])
        return {"status": "handled", "summary": "; ".join(out) or "nothing decided yet"}
