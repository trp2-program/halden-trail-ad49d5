# Halden Trail Return/Refund Procedure

This is the complete decision procedure a programmer should code. Steps are in mandated order: **first** look-ups and missing-information/choice handling, **then** exceptions that beat general rules, **then** general rules.

---

## STEP 0 — Ingest the event

Facts read: `event["kind"]`, `event["payload"]`.
- Condition: `event["kind"] == "ticket.created"`.
- Action: `helpdesk_get_ticket(payload.ticket_id)`.
- The customer's words are `response.text`. `ticket.customer` is the writer (may differ from the order buyer). `ticket.order_id` is `""` when unknown.

---

## STEP 1 — Resolve the order (identity gate, R9)
Facts read: `helpdesk_get_ticket` → `ticket.order_id`, `ticket.email`.
- Condition: `ticket.order_id == ""` AND no email match.
- Calls: if `ticket.order_id != ""` call `payments_get_order(ticket.order_id)`; else call `payments_find_orders(ticket.email)` (a customer id or email). If no `order_ids` returned → missing info.
- When missing: `helpdesk_reply(ticket_id, "Please send your order number or the email used on the order. (R9) — Halden Trail Support")`; `helpdesk_set_status(ticket_id, "waiting_on_customer")`. **Stop**, take no other action.
- Rule ids: R9.

---

## STEP 2 — Find items from the reading, not the raw message
Facts read: `ticket.text` parsed for items via reading.items; order lines from `payments_get_order`.
- Match the reported item against **part names first**, then line names.
- If the reading names nothing matchable: `helpdesk_reply(ticket_id, "Which item would you like to return? (R13) — Halden Trail Support")`; status `waiting_on_customer`. Stop.
- Rule ids: R13.

---

## STEP 3 — Exceptions that beat general rules (R11 first, then R3/R4/R8/R5/R7/R6)

### 3a. Hand-off to a person (R11) — highest priority
Facts read: `text` for injury/safety, legal threat; `order.dispute_open`; `helpdesk_customer_returns(ticket.customer, 90).count`.
- Condition (any true): injury/safety incident in text; legal threat in text; `order.dispute_open == true`; `returns.count > 3` in last 90 days.
- Calls: `helpdesk_note(ticket_id, "<reason>"); helpdesk_set_status(ticket_id, "with_person")`.
- **Stop.** No money call, no label, no decision.
- Rule ids: R11.

### 3b. Faulty / wrong-item / damaged (R3, and R5's Halden-error branch)
Facts read: `text` for "defective"/"damaged"/"wrong item"; `order.delivered_on`; today's date.
- Condition: item arrived damaged, is the wrong item, or is defective, AND reported within 1 year (365 days) of `delivered_on`.
  - A damaged or wrong item is treated **at least as faulty as defective** — same remedy, same order (R3).
- Calls in order:
  1. `payments_replacement(order_id, line_id)` — **carried out, not offered** (R3/R5).
     - If refused `out_of_stock`: fall to `else` → refund. Amount = the faulty item's paid share.
  2. `payments_label(order_id, line_id, free=true)` — the free label promised by R5 is made whichever remedy is used.
  3. If refunding (not replacing): `payments_refund(order_id, line_id, amount, "defective/wrong/damaged (R3)")` — a label fee is **not** charged and the original shipping fee IS refunded (R5, Halden-error).
- **Shipping refunded only alongside an item refund**, never beside a replacement (R5).
- Rule ids: R3, R5, R8-if-gift (see below).

### 3c. Gift recipient → store credit only (R8)
Facts read: `order.gift`.
- Condition: `order.gift == true`.
- Remedy is **store credit only**, regardless of R1/R2 choice. Record the resolved amount (Step 4/5) then `payments_credit(order_id, line_id, amount, ticket.customer, "gift (R8)")`.
- Note: what a **non-buyer** may receive goes to **the ticket's customer** (`ticket.customer`), never the buyer, for every money remedy (R8 + customer-identity rule).
- Rule ids: R8.

### 3d. Final sale (R4)
Facts read: `line.final_sale`.
- Condition: `final_sale == true` AND not faulty/wrong/damaged.
- → decline. `helpdesk_reply(ticket_id, "Final-sale items can't be returned unless defective. (R4) — Halden Trail Support")`; status `solved`. Stop.
- If faulty → fall through to 3b instead.
- Rule ids: R4.

### 3e. Late-return window (R2 upper bound)
Facts read: `order.delivered_on`, ticket date.
- Days = calendar days from `delivered_on` to today.
- Condition: Days > 60 AND not faulty (R3).
- → no return. Reply naming R2; status `solved`. Stop.
- Rule ids: R2.

---

## STEP 4 — Choice handling (R2 window; R3 else-branch)
Facts read: Days (31–60), `line.final_sale`.
- Condition: Days in 31..60 AND not faulty AND not final-sale.
- R2 gives the customer a **choice**: store credit OR an exchange. If the customer has **not** named one:
  - `helpdesk_reply(ticket_id, "On days 31–60 we can offer store credit or an exchange (R2). Which would you like? — Halden Trail Support")`
  - `helpdesk_set_status(ticket_id, "waiting_on_customer")`.
  - **No money call, no label.** Stop.
- If the reading.intent (or text) already names **store_credit, exchange, or replacement**, that **is a choice already made** → do it at once, don't ask again.
  - Store credit → `payments_credit(...)` (Step 5 computes amount).
  - Exchange → `payments_exchange(order_id, line_id, sku)`.
- Rule ids: R2.

---

## STEP 5 — Compute the amount (fees → deductions → bonuses → caps)

All amounts in **whole cents**. Every share/percent rounds half-up via helpers `share`/`percent`.

Order of operations:

1. **Base (prices mean what was paid)** — start from `line.paid`, never `list_price`.
2. **Kit share (R12)** — if the returned item is a **kit part**:
   - `amount = share( line.paid , part.list_price , sum_of_kit_part_list_prices )`
   - i.e. `kit_price × part_list_price ÷ Σ(part list prices)`, rounded half-up.
   - Part list prices are used **only** to split what was paid; the base remains `paid`.
3. **Missing-parts deduction (R7, and reading-claim counts on its own)** — if the item is returned **without parts it was sold with** (or the reading claims missing parts, even when the service lists none):
   - `amount = amount − percent(amount, 15)` (= `amount − share(amount,15,100)`).
4. **Late-return bonus** — none applies inside the normal window; a late-return bonus **never** touches a return inside the normal window. (No bonus path here.)
5. **Fees (R5)** — Halden-error branch: shipping refunded (add `SHIP.paid`), no label fee. Non-error branch: no shipping refund; **$8 label fee deducted once per return**, i.e. `amount = amount − 800`.
   - Fees/deductions count for **store credit exactly as for a refund**.
6. **Cap (R6)** — `amount = min(amount, line.remaining − line.refunded − line.credited)` = use `remaining` as given. For a refund `payments_refund` refuses above `remaining` (`exceeds_remaining`).

Rule ids: R5, R6, R7, R12.

---

## STEP 6 — Approval limit (R10 / R16)
Facts read: computed `amount`.
- Condition: `amount > 25000`. ($250.00 = 25000 exactly **does not** need approval.)
- Calls: `teamchat_request_approval(channel="refund-approvals", subject=ticket_id, amount=amount, reason="<clause>")`; status `waiting_on_customer` is wrong → use `with_person`/pending; do **not** execute the money call until approval delivered.
- Channel name posted **without `#`**: `refund-approvals`.
- Rule ids: R10, R16.

---

## STEP 7 — General rule: in-window full refund (R1 / R14)
Facts read: Days ≤ 30, `final_sale == false`, not defective, not gift.
- Condition: unused, original condition, Days ≤ 30.
- Calls:
  1. `payments_label(order_id, line_id, free=false)` unless Halden-error (then free=true).
  2. `payments_refund(order_id, line_id, amount, reason="R1")` to original payment method (R14).
- Rule ids: R1, R14.

---

## STEP 8 — Closure & reply (R13)
- Every reply: plain, short, **names the clause**, signed **"Halden Trail Support"** (R13).
- A reply must name **every** rule that shaped the result (fee, kit share, approval limit, etc.).
- Status: `solved` when nothing left; `waiting_on_customer` when the customer must answer; `with_person` when handed to team.
- Post to a team chat channel **only** when a rule names it (R16 → `refund-approvals`).
- Rule ids: R13.

## STEP 9 — Idempotency & retry (R15, R17, R18)
- Every money call (refund, credit, exchange, replacement, label) carries an **idempotency key** from the action's key (R17).
- On `503 service_unavailable`: wait a moment, repeat **same call, same idempotency key** (R15).
- Test mode only: every payment call goes to the **test payment system** (R18).

---

# Worked examples

### Example A — Routine full refund with a fee
Ticket T-901, order H-901: one "Trail lamp", `paid=10000`, `remaining=10000`, `final_sale=false`, `gift=false`, no parts, `SHIP.paid=595`. Delivered 2026-12-01; ticket 2026-12-10 (Day 9). Text: "unused lamp, want a refund." Not defective, not final-sale, not gift.

- Step 1: order resolved.
- Step 3: no R11/R3/R4/R8/R2-late.
- Step 4: in 0–30, no choice needed.
- Step 5: base = 10000. No kit. No missing parts. Non-error branch → no shipping refund, −800 label fee → `10000 − 800 = 9200`. Cap 10000 → 9200.
- Step 6: 9200 ≤ 25000, no approval.
- Step 7: `payments_label(H-901, L1, free=false)`; `payments_refund(H-901, L1, 9200, "R1")`.
- Step 8 reply: "Refund of $92.00 to your original method, $8 label fee deducted. (R1, R5) — Halden Trail Support"
- Rules: R1, R5, R14.

### Example B — Halden's error, defective, replacement + free label + shipping refund
Ticket T-902, order H-902: "Trekking poles", `paid=8000`, `remaining=8000`, `SHIP.paid=595`. Delivered 2026-11-20; ticket 2026-12-05 (Day 15). Text: "arrived damaged." In stock.

- Step 3b: damaged → at least as faulty as defective → **replacement first** (R3).
  - `payments_replacement(H-902, L2)` succeeds. **Carried out, not offered.**
  - `payments_label(H-902, L2, free=true)` — R5 free label.
  - Shipping fee is **not** refunded beside a replacement (R5). No refund call.
- Step 8 reply: "We're sending a replacement and a free return label. (R3, R5) — Halden Trail Support"
- Rules: R3, R5.

### Example C — Kit part with missing parts, gift recipient, over approval limit
Ticket T-903, order H-903: a 3-piece kit whose parts are `{A: 6000, B: 3000, C: 1000}` (Σ=10000), `line.paid=9000`, `remaining=9000`, `gift=true`. Delivered 2026-10-01; ticket 2026-11-05 (Day 35). Reading says part A returned **without its parts**. Not defective, not final-sale.

- Step 3c: gift → **store credit only** (R8); credit goes to `ticket.customer`, not the buyer.
- Step 4: Day 35 is 31–60 → R2 window is credit or exchange; since R8 forces credit and reading.intent/store_credit is already a choice made, **do it at once** (don't ask again).
- Step 5:
  - Base = `line.paid = 9000`.
  - Kit share (R12): `share(9000, 6000, 10000) = 5400`.
  - Missing-parts deduction (R7, reading claim counts): `5400 − percent(5400,15) = 5400 − 810 = 4590`.
  - Non-error branch (−800 label fee; R5 counts for credit too): `4590 − 800 = 3790`.
  - Cap: min(3790, 9000) = 3790.
- Step 6: 3790 ≤ 25000 → no approval. (Had it exceeded, R10/R16 → `refund-approvals`.)
- Call: `payments_credit(H-903, LA, 3790, ticket.customer, "R8/R2/R12/R5/R7")`.
- Step 8 reply: "Store credit of $37.90 (kit share R12, less 15% missing-parts R7, less $8 label fee R5, gift credit R8, window R2). — Halden Trail Support"
- Rules: R8, R2, R12, R7, R5, R6.

*(Note: In Example C, because R8 forces store credit and reading.intent already names store_credit, it executes immediately under R2/R3's "choice already made" clause; no waiting.)*
