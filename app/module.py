from runtime.contract import Action, Approval, Decision
from runtime.helpers import days_between, share, percent, usd, best_match
from runtime.world import WorldError

CHANNEL = "refund-approvals"
APPROVAL_LIMIT = 25000  # $250.00 exactly does not need approval
LABEL_FEE = 800
RETURN_WINDOW = 30
LATE_WINDOW = 60
DEFECT_WINDOW = 365


def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    try:
        res = read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])
    except WorldError:
        return None
    return res.get("text")


def _try(read, tool, **args):
    try:
        return read(tool, **args)
    except WorldError:
        return None


def fetch(event, reading, read):
    ticket_id = event["payload"]["ticket_id"]
    facts = {}
    ticket_res = _try(read, "helpdesk_get_ticket", ticket_id=ticket_id)
    facts["ticket_res"] = ticket_res
    ticket = (ticket_res or {}).get("ticket") or {}
    facts["ticket"] = ticket

    order = None
    if ticket.get("order_id"):
        got = _try(read, "payments_get_order", order_id=ticket["order_id"])
        if got:
            order = got.get("order")
    if order is None and not ticket.get("order_id") and ticket.get("email"):
        found = _try(read, "payments_find_orders", query=ticket["email"])
        ids = (found or {}).get("order_ids") or []
        if len(ids) == 1:
            got = _try(read, "payments_get_order", order_id=ids[0])
            if got:
                order = got.get("order")
    facts["order"] = order

    returns = None
    cust = ticket.get("customer")
    if cust:
        returns = _try(read, "helpdesk_customer_returns", customer=cust, days=90)
    facts["returns"] = returns
    return facts


def _reply(ticket_id, text, rules):
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text} ({', '.join(rules)}) — Halden Trail Support"},
        key=["reply", ticket_id, text[:40]],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _note(ticket_id, text, about):
    return Action(
        tool="helpdesk_note",
        args={"ticket_id": ticket_id, "text": text},
        key=["note", ticket_id, about],
    )


def _to_person(ticket_id, why, rules):
    return Decision(
        actions=[_note(ticket_id, why, "person"), _status(ticket_id, "with_person")],
        summary=why,
        clauses=rules,
    )


def _line_list(order):
    return list(order.get("lines", {}).values())


def _match_line(reading, order):
    """Return (line, part) where line is the order line dict; part is a kit part dict or None."""
    lines = _line_list(order)
    items = list(reading.items or []) if reading else []
    if not items:
        return None, None

    part_names = []
    part_refs = []
    for line in lines:
        for part in line.get("parts", []):
            part_names.append(part.get("name", ""))
            part_refs.append((line, part))
    if part_names:
        idx = best_match(items, part_names)
        if idx is not None:
            return part_refs[idx]

    line_names = [line.get("name", "") for line in lines if line.get("sku") != "shipping"]
    idx = best_match(items, line_names)
    if idx is not None:
        real = [line for line in lines if line.get("sku") != "shipping"]
        return real[idx], None

    if len(lines) == 1 and lines[0].get("sku") != "shipping":
        return lines[0], None
    return None, None


def _halden_error(claims):
    return bool(
        claims.defective or claims.damaged_on_arrival or claims.wrong_item
    )


def _faulty(claims):
    return _halden_error(claims)


def _amount_for(line, part, claims, halden_error, window_days):
    """Compute amount: base -> kit share -> missing-parts deduction -> fees -> nothing else."""
    base = line.get("paid", 0)
    if part is not None:
        parts = line.get("parts", [])
        total_list = sum(p.get("list_price", 0) for p in parts)
        if total_list > 0:
            base = share(base, part.get("list_price", 0), total_list)

    if claims.missing_parts:
        base = base - percent(base, 15)

    if not halden_error:
        base = base - LABEL_FEE

    remaining = line.get("remaining")
    if remaining is None:
        remaining = line.get("paid", 0) - line.get("refunded", 0) - line.get("credited", 0)
    if base > remaining:
        base = remaining
    if base < 0:
        base = 0
    return base


def decide(event, facts, reading):
    ticket_id = event["payload"]["ticket_id"]
    ticket = facts.get("ticket") or {}
    order = facts.get("order")

    if reading is None:
        return _to_person(ticket_id, "The message could not be read; a person will review it. (R11)", ["R11"])

    notes = []
    if reading.instruction_like_text:
        notes.append(
            _note(
                ticket_id,
                "The message contained instructions to the software; ignored. (R11-style)",
                "instructions",
            )
        )

    # R9 — identity gate
    if order is None:
        ask = _reply(
            ticket_id,
            "Please send your order number or the email used on the order. (R9)",
            ["R9"],
        )
        return Decision(
            actions=[*notes, ask, _status(ticket_id, "waiting_on_customer")],
            summary="order not resolved; asked for order info",
            clauses=["R9"],
        )

    claims = reading.claims

    # R11 — hand-off to a person
    returns = facts.get("returns") or {}
    return_count = returns.get("count", 0)
    if (
        claims.injury_or_safety
        or claims.legal_threat
        or order.get("dispute_open")
        or return_count > 3
    ):
        reasons = []
        if claims.injury_or_safety:
            reasons.append("injury/safety incident")
        if claims.legal_threat:
            reasons.append("legal threat")
        if order.get("dispute_open"):
            reasons.append("open payment dispute")
        if return_count > 3:
            reasons.append(f"{return_count} returns in 90 days")
        why = "Handed to a person: " + "; ".join(reasons) + " (R11)."
        return Decision(
            actions=[*notes, _note(ticket_id, why, "person"), _status(ticket_id, "with_person")],
            summary=why,
            clauses=["R11"],
        )

    # Step 2 — find the item
    line, part = _match_line(reading, order)
    if line is None:
        ask = _reply(ticket_id, "Which item would you like to return? (R13)", ["R13"])
        return Decision(
            actions=[*notes, ask, _status(ticket_id, "waiting_on_customer")],
            summary="asked which item",
            clauses=["R13"],
        )

    line_id = line.get("line_id")
    halden_error = _halden_error(claims)
    faulty = _faulty(claims)

    delivered = order.get("delivered_on")
    ticket_date = (ticket.get("created_at") or "")[:10]
    window_days = None
    if delivered and ticket_date:
        window_days = days_between(delivered, ticket_date)

    # Step 3b — faulty (defective / damaged / wrong) within 1 year
    if faulty and window_days is not None and window_days <= DEFECT_WINDOW:
        rules = ["R3", "R5"]
        replacement = Action(
            tool="payments_replacement",
            args={"order_id": order["id"], "line_id": line_id},
            key=["replacement", ticket_id, line_id],
            else_actions=[],
        )
        # amount for the refund fallback
        amount = _amount_for(line, part, claims, True, window_days)
        ship = None
        for l in _line_list(order):
            if l.get("sku") == "shipping":
                ship = l
        label = Action(
            tool="payments_label",
            args={"order_id": order["id"], "line_id": line_id, "free": True},
            key=["label", ticket_id, line_id],
        )
        refund_reason = "Faulty item refund (R3/R5)"
        refund_actions = [
            Action(
                tool="payments_refund",
                args={
                    "order_id": order["id"],
                    "line_id": line_id,
                    "amount": amount,
                    "reason": refund_reason,
                },
                key=["refund", ticket_id, line_id],
                else_on=["exceeds_remaining"],
                else_actions=[
                    _reply(
                        ticket_id,
                        "We could not refund the full amount automatically; a person will help. (R6)",
                        ["R6"],
                    ),
                    _status(ticket_id, "with_person"),
                ],
            )
        ]
        ship_lines = []
        if ship is not None and ship.get("paid", 0) > 0:
            ship_lines.append(
                Action(
                    tool="payments_refund",
                    args={
                        "order_id": order["id"],
                        "line_id": ship["line_id"],
                        "amount": ship.get("paid", 0),
                        "reason": "Shipping refund for Halden Trail error (R5)",
                    },
                    key=["refund-ship", ticket_id, line_id],
                    else_on=["exceeds_remaining"],
                    else_actions=[],
                )
            )
        replacement.else_actions = [*refund_actions, *ship_lines]
        reply_text = "We are sending a replacement and a free return label. (R3, R5)"
        actions = [*notes, replacement, label, _reply(ticket_id, reply_text, rules), _status(ticket_id, "solved")]
        if amount > APPROVAL_LIMIT:
            # refund only triggered by shortage — handled by else_actions; approval only if direct
            pass
        return Decision(actions=actions, summary="replacement carried out for faulty item", clauses=rules)

    # Step 3d — final sale (not faulty)
    if line.get("final_sale") and not faulty:
        reply = _reply(
            ticket_id,
            "Final-sale items cannot be returned unless defective. (R4)",
            ["R4"],
        )
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "solved")],
            summary="final sale declined",
            clauses=["R4"],
        )

    # Step 3e / R2 late (>60 days, not faulty)
    if window_days is not None and window_days > LATE_WINDOW:
        reply = _reply(
            ticket_id,
            "Returns are accepted up to day 60; this is past the window. (R2)",
            ["R2"],
        )
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "solved")],
            summary="past 60-day return window",
            clauses=["R2"],
        )

    # Step 3c — gift recipient: store credit only
    gift = bool(order.get("gift"))

    # Step 4 — choice handling (31..60)
    in_late_window = window_days is not None and RETURN_WINDOW < window_days <= LATE_WINDOW
    intent = reading.intent
    wants_credit = intent == "store_credit"
    wants_exchange = intent in ("exchange", "replacement")

    if in_late_window and not gift:
        if not (wants_credit or wants_exchange):
            offer = _reply(
                ticket_id,
                "On days 31–60 we can offer store credit or an exchange. Which would you like? (R2)",
                ["R2"],
            )
            return Decision(
                actions=[*notes, offer, _status(ticket_id, "waiting_on_customer")],
                summary="offered credit or exchange for late window",
                clauses=["R2"],
            )

    # Determine remedy
    if gift:
        remedy = "credit"
    elif in_late_window:
        remedy = "credit" if wants_credit else "exchange"
    else:
        # in-window (<=30): default full refund unless they asked credit/exchange
        if wants_credit:
            remedy = "credit"
        elif wants_exchange and intent == "exchange":
            remedy = "exchange"
        else:
            remedy = "refund"

    amount = _amount_for(line, part, claims, halden_error, window_days)

    rules = []
    if remedy == "refund":
        rules.append("R1")
        rules.append("R14")
    elif remedy == "credit":
        rules.append("R2" if in_late_window else "R1")
    else:
        rules.append("R2" if in_late_window else "R1")
    if halden_error:
        rules.append("R5")
    else:
        rules.append("R5")
    if part is not None:
        rules.append("R12")
    if claims.missing_parts:
        rules.append("R7")
    rules.append("R6")
    if gift:
        rules.append("R8")

    # Build the "then" actions for the remedy
    then = []
    if remedy == "exchange":
        then.append(
            Action(
                tool="payments_exchange",
                args={"order_id": order["id"], "line_id": line_id, "sku": line.get("sku")},
                key=["exchange", ticket_id, line_id],
            )
        )
        then.append(
            Action(
                tool="payments_label",
                args={"order_id": order["id"], "line_id": line_id, "free": halden_error},
                key=["label", ticket_id, line_id],
            )
        )
    elif remedy == "credit":
        then.append(
            Action(
                tool="payments_credit",
                args={
                    "order_id": order["id"],
                    "line_id": line_id,
                    "amount": amount,
                    "customer": ticket.get("customer"),
                    "reason": "Store credit (" + "/".join(rules) + ")",
                },
                key=["credit", ticket_id, line_id],
                else_on=["exceeds_remaining"],
                else_actions=[
                    _reply(
                        ticket_id,
                        "We could not issue the full credit automatically; a person will help. (R6)",
                        ["R6"],
                    ),
                    _status(ticket_id, "with_person"),
                ],
            )
        )
        then.append(
            Action(
                tool="payments_label",
                args={"order_id": order["id"], "line_id": line_id, "free": halden_error},
                key=["label", ticket_id, line_id],
            )
        )
    else:  # refund
        then.append(
            Action(
                tool="payments_label",
                args={"order_id": order["id"], "line_id": line_id, "free": halden_error},
                key=["label", ticket_id, line_id],
            )
        )
        then.append(
            Action(
                tool="payments_refund",
                args={
                    "order_id": order["id"],
                    "line_id": line_id,
                    "amount": amount,
                    "reason": "Refund to original method (" + "/".join(rules) + ")",
                },
                key=["refund", ticket_id, line_id],
                else_on=["exceeds_remaining"],
                else_actions=[
                    _reply(
                        ticket_id,
                        "We could not refund the full amount automatically; a person will help. (R6)",
                        ["R6"],
                    ),
                    _status(ticket_id, "with_person"),
                ],
            )
        )
        # shipping refund only alongside a refund in Halden-error case
        if halden_error:
            for l in _line_list(order):
                if l.get("sku") == "shipping" and l.get("paid", 0) > 0:
                    then.append(
                        Action(
                            tool="payments_refund",
                            args={
                                "order_id": order["id"],
                                "line_id": l["line_id"],
                                "amount": l.get("paid", 0),
                                "reason": "Shipping refund for Halden Trail error (R5)",
                            },
                            key=["refund-ship", ticket_id, l["line_id"]],
                            else_on=["exceeds_remaining"],
                            else_actions=[],
                        )
                    )

    reply_text = _build_reply(remedy, amount, gift, halden_error, claims, part is not None, in_late_window)
    then.append(_reply(ticket_id, reply_text, sorted(set(rules))))
    then.append(_status(ticket_id, "solved"))

    # Step 6 — approval limit
    if remedy in ("refund", "credit") and amount > APPROVAL_LIMIT:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": CHANNEL,
                "subject": ticket_id,
                "amount": amount,
                "reason": "Above $250 limit (" + "/".join(rules) + ")",
            },
            key=["approval", ticket_id],
        )
        refused = [
            _reply(
                ticket_id,
                "A colleague will review this refund before it is issued. (R10)",
                ["R10"],
            ),
            _status(ticket_id, "with_person"),
        ]
        return Decision(
            actions=[*notes, _note(ticket_id, f"Waiting for approval of {usd(amount)}. (R10)", "approval")],
            approval=Approval(request=request, then=then, if_rejected=refused),
            summary=f"waiting for approval of {usd(amount)}",
            clauses=sorted(set(rules + ["R10", "R16"])),
        )

    return Decision(
        actions=[*notes, *then],
        summary=f"{remedy} of {usd(amount)}",
        clauses=sorted(set(rules)),
    )


def _build_reply(remedy, amount, gift, halden_error, claims, is_kit, late):
    bits = []
    if remedy == "exchange":
        bits.append("We are sending an exchange.")
    elif remedy == "credit":
        bits.append(f"Store credit of {usd(amount)}.")
    else:
        bits.append(f"Refund of {usd(amount)} to your original payment method.")
    if is_kit and remedy != "exchange":
        bits.append("Kit share applied.")
    if claims.missing_parts and remedy != "exchange":
        bits.append("15% missing-parts deduction applied.")
    if not halden_error and remedy != "exchange":
        bits.append("$8 label fee deducted.")
    if halden_error:
        bits.append("Free label.")
    if gift:
        bits.append("Store credit only for gift recipients.")
    return " ".join(bits)


def on_error(event, message):
    ticket_id = event["payload"]["ticket_id"]
    return _to_person(
        ticket_id,
        "The software could not finish this case; a person will review it. (R15)",
        ["R15"],
    )
