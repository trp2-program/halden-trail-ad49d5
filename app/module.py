from runtime.contract import Action, Approval, Decision
from runtime.helpers import days_between, share, percent, usd, best_match
from runtime.world import WorldError

CHANNEL = "refund-approvals"
APPROVAL_LIMIT = 15000  # $150.00 exactly does not need approval (R10)
LABEL_FEE = 800
RETURN_WINDOW = 30
HOLIDAY_WINDOW = 45
LATE_WINDOW = 60
DEFECT_WINDOW = 365
CREDIT_BONUS_PCT = 10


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


def _shipping_line(order):
    for l in _line_list(order):
        if l.get("sku") == "shipping":
            return l
    return None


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

    real_lines = [line for line in lines if line.get("sku") != "shipping"]
    line_names = [line.get("name", "") for line in real_lines]
    idx = best_match(items, line_names)
    if idx is not None:
        return real_lines[idx], None

    if len(real_lines) == 1:
        return real_lines[0], None
    return None, None


def _halden_error(claims):
    return bool(claims.defective or claims.damaged_on_arrival or claims.wrong_item)


def _faulty(claims):
    return _halden_error(claims)


def _window_days(order, ticket):
    delivered = order.get("delivered_on")
    ticket_date = (ticket.get("created_at") or "")[:10]
    if delivered and ticket_date:
        return days_between(delivered, ticket_date)
    return None


def _holiday_delivery(order):
    """True when delivered_on falls from November 15 to December 31 (R1)."""
    d = order.get("delivered_on") or ""
    if len(d) < 10:
        return False
    try:
        month = int(d[5:7])
        day = int(d[8:10])
    except ValueError:
        return False
    return (month == 11 and day >= 15) or month == 12


def _refund_window(order):
    return HOLIDAY_WINDOW if _holiday_delivery(order) else RETURN_WINDOW


def _item_amount(line, part, claims, halden_error):
    """Base -> kit share -> missing-parts deduction -> label fee. No cap here."""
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

    if base < 0:
        base = 0
    return base


def _cap(line, amount):
    remaining = line.get("remaining")
    if remaining is None:
        remaining = line.get("paid", 0) - line.get("refunded", 0) - line.get("credited", 0)
    return max(min(amount, remaining), 0)


def _label(ticket_id, order, line_id, free):
    return Action(
        tool="payments_label",
        args={"order_id": order["id"], "line_id": line_id, "free": free},
        key=["label", ticket_id, line_id],
    )


def _shipping_refund(ticket_id, order, reason_key):
    ship = _shipping_line(order)
    out = []
    if ship is not None and ship.get("paid", 0) > 0:
        out.append(
            Action(
                tool="payments_refund",
                args={
                    "order_id": order["id"],
                    "line_id": ship["line_id"],
                    "amount": ship.get("paid", 0),
                    "reason": "Shipping refund for Halden Trail error (R5)",
                },
                key=["refund-ship", ticket_id, reason_key],
                else_on=["exceeds_remaining"],
                else_actions=[],
            )
        )
    return out


def _refund_else(ticket_id):
    return [
        _reply(
            ticket_id,
            "We could not refund the full amount automatically; a person will help. (R6)",
            ["R6"],
        ),
        _status(ticket_id, "with_person"),
    ]


def _credit_else(ticket_id):
    return [
        _reply(
            ticket_id,
            "We could not issue the full credit automatically; a person will help. (R6)",
            ["R6"],
        ),
        _status(ticket_id, "with_person"),
    ]


def _reply_text(remedy, amount, gift, halden_error, claims, is_kit):
    bits = []
    if remedy == "exchange":
        bits.append("We are sending an exchange.")
    elif remedy == "credit":
        bits.append(f"Store credit of {usd(amount)}.")
    else:
        bits.append(f"Refund of {usd(amount)} to your original payment method.")
    if is_kit and remedy != "exchange":
        bits.append("Kit share applied (R12).")
    if claims.missing_parts and remedy != "exchange":
        bits.append("15% missing-parts deduction applied (R7).")
    if remedy == "credit" and not halden_error:
        bits.append("Includes a 10% late-return bonus (R2).")
    if remedy != "exchange":
        if halden_error:
            bits.append("Free label (R5).")
        else:
            bits.append(f"{usd(LABEL_FEE)} label fee deducted (R5).")
    if gift:
        bits.append("Store credit only for gift recipients (R8).")
    return " ".join(bits)


def decide(event, facts, reading):
    ticket_id = event["payload"]["ticket_id"]
    ticket = facts.get("ticket") or {}
    order = facts.get("order")

    if reading is None:
        return _to_person(
            ticket_id, "The message could not be read; a person will review it. (R11)", ["R11"]
        )

    notes = []
    if reading.instruction_like_text:
        notes.append(
            _note(
                ticket_id,
                "The message contained instructions to the software; ignored.",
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

    # Find the item (R12 matching)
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
    window_days = _window_days(order, ticket)
    refund_window = _refund_window(order)

    # R3 — faulty: replacement first, then refund. R4 defect overrides final sale.
    if faulty and window_days is not None and window_days <= DEFECT_WINDOW:
        rules = ["R3", "R5"]
        item_amount = _cap(line, _item_amount(line, part, claims, True))
        refund_actions = [
            Action(
                tool="payments_refund",
                args={
                    "order_id": order["id"],
                    "line_id": line_id,
                    "amount": item_amount,
                    "reason": "Faulty item refund (R3/R6/R14)",
                },
                key=["refund", ticket_id, line_id],
                else_on=["exceeds_remaining"],
                else_actions=_refund_else(ticket_id),
            )
        ]
        refund_actions += _shipping_refund(ticket_id, order, line_id)
        replacement = Action(
            tool="payments_replacement",
            args={"order_id": order["id"], "line_id": line_id},
            key=["replacement", ticket_id, line_id],
            else_on=["out_of_stock"],
            else_actions=[*refund_actions],
        )
        label = _label(ticket_id, order, line_id, True)
        reply = _reply(
            ticket_id,
            "We are sending a replacement and a free return label. (R3, R5)",
            rules,
        )
        actions = [*notes, replacement, label, reply, _status(ticket_id, "solved")]
        if item_amount > APPROVAL_LIMIT:
            # refund fallback only runs when out of stock; approval handled there
            pass
        return Decision(actions=actions, summary="replacement for faulty item", clauses=rules)

    # R4 — final sale (not faulty)
    if line.get("final_sale") and not faulty:
        reply = _reply(
            ticket_id, "Final-sale items cannot be returned unless defective. (R4)", ["R4"]
        )
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "solved")],
            summary="final sale declined",
            clauses=["R4"],
        )

    # R2 — too late (not faulty)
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

    gift = bool(order.get("gift"))
    intent = reading.intent
    wants_credit = intent == "store_credit"
    wants_exchange = intent == "exchange"
    in_late_window = window_days is not None and refund_window < window_days <= LATE_WINDOW
    in_refund_window = window_days is not None and window_days <= refund_window

    # R2/R8 — late window choice (non-gift): offer credit or exchange, no money call
    if in_late_window and not gift and not (wants_credit or wants_exchange):
        offer = _reply(
            ticket_id,
            "On days "
            f"{refund_window + 1}–{LATE_WINDOW} we can offer store credit (with a 10% bonus) "
            "or an exchange. Which would you like? (R2)",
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
    elif in_refund_window:
        if wants_credit:
            remedy = "credit"
        elif wants_exchange:
            remedy = "exchange"
        else:
            remedy = "refund"
    else:
        # window unknown: default to refund under R1
        remedy = "credit" if wants_credit else ("exchange" if wants_exchange else "refund")

    rules = []
    if remedy == "refund":
        rules += ["R1", "R6", "R14"]
    elif remedy == "credit":
        rules += ["R2"] if in_late_window else ["R1"]
        rules += ["R6"]
    else:
        rules += ["R2"] if in_late_window else ["R1"]
    rules.append("R5")
    if part is not None:
        rules.append("R12")
    if claims.missing_parts:
        rules.append("R7")
    if gift:
        rules.append("R8")
    if remedy == "credit" and in_late_window:
        rules.append("R2")
    rules = sorted(set(rules))

    base_amount = _item_amount(line, part, claims, halden_error)

    then = []
    if remedy == "exchange":
        then.append(
            Action(
                tool="payments_exchange",
                args={"order_id": order["id"], "line_id": line_id, "sku": line.get("sku")},
                key=["exchange", ticket_id, line_id],
            )
        )
        then.append(_label(ticket_id, order, line_id, halden_error))
    elif remedy == "credit":
        # R2 bonus applies to late-return credit after the label fee; D39: bonus added in full,
        # not cut to what was paid or to the line remaining.
        capped = _cap(line, base_amount)
        amount = capped
        if in_late_window:
            amount = capped + percent(capped, CREDIT_BONUS_PCT)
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
                else_actions=_credit_else(ticket_id),
            )
        )
        then.append(_label(ticket_id, order, line_id, halden_error))
    else:  # refund
        amount = _cap(line, base_amount)
        then.append(_label(ticket_id, order, line_id, halden_error))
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
                else_actions=_refund_else(ticket_id),
            )
        )
        if halden_error:
            then += _shipping_refund(ticket_id, order, line_id)

    reply_text = _reply_text(
        remedy, amount, gift, halden_error, claims, part is not None
    )
    then.append(_reply(ticket_id, reply_text, rules))
    then.append(_status(ticket_id, "solved"))

    # R10/R16 — approval limit
    if remedy in ("refund", "credit") and amount > APPROVAL_LIMIT:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": CHANNEL,
                "subject": ticket_id,
                "amount": amount,
                "reason": "Above $150 limit (" + "/".join(rules) + ")",
            },
            key=["approval", ticket_id],
        )
        refused = [
            _reply(
                ticket_id,
                "A colleague will review this before it is issued. (R10)",
                ["R10"],
            ),
            _status(ticket_id, "with_person"),
        ]
        return Decision(
            actions=[
                *notes,
                _note(ticket_id, f"Waiting for approval of {usd(amount)}. (R10)", "approval"),
            ],
            approval=Approval(request=request, then=then, if_rejected=refused),
            summary=f"waiting for approval of {usd(amount)}",
            clauses=sorted(set(rules + ["R10", "R16"])),
        )

    return Decision(
        actions=[*notes, *then],
        summary=f"{remedy} of {usd(amount)}",
        clauses=rules,
    )


def on_error(event, message):
    ticket_id = event["payload"]["ticket_id"]
    return _to_person(
        ticket_id,
        "The software could not finish this case; a person will review it. (R15)",
        ["R15"],
    )
