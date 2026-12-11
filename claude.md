# Indihomes WhatsApp Assistant — Project Context

## What this project is

A WhatsApp property assistant for Indihomes (Mumbai real estate), built on WATI
(WhatsApp Business API platform) with a FastAPI backend. WATI runs the
conversation; this backend does all the intelligence: location understanding,
property search, and (new) appointment booking.

**Working directory:** `C:\Users\admin\Desktop\wati-webhook`
**Run:** `uvicorn app:app --host 0.0.0.0 --port 8000`
**Expose:** `ngrok http 8000` (WATI must reach the backend over the public internet)
**Current public URL:** `https://jawed-oven-climate.ngrok-free.dev` (free ngrok; changes on restart)

## Existing files (DO NOT rewrite these unless asked)

| File | Purpose |
|---|---|
| `app.py` | FastAPI entrypoint. All routes live here. Loads `.env` first. |
| `property_core.py` | Loads `properties.json`, normalizes it, exposes `search()` and `KNOWN_LOCALITIES`. Single source of truth for search. |
| `llm_location.py` | Groq-powered location extraction + ambiguity detection. |
| `properties.json` | 74 property records (will be replaced with live Indihomes data later). |
| `.env` | `GROQ_API_KEY=...` — never commit. |

### Existing endpoints
- `POST /search` — main endpoint. Location understanding + property search in one call. Returns `recommendations`, `count`, `name1..3`, `detail1..3`, `image1..3`.
- `POST /location` — location extraction only. Returns `needs_clarification` ("yes"/"no"), `clarify_question`, `normalized_location`.
- `POST /api/property-search` — search only, expects a clean location.
- `GET /health` — sanity check: property count, localities, LLM key status.

## CRITICAL: WATI's two variable syntaxes

This cost days of debugging. Get it right:

- **Inside webhook request bodies → `@variable`**
  e.g. `{"location": "@location", "budget": "@budget"}`
- **Inside message/question text → `{{variable}}`**
  e.g. `Thanks! {{recommendations}}`

Using `{{ }}` in a webhook body sends the literal characters `{{location}}` to the
backend. The backend defensively strips any value matching `{{...}}` to empty —
keep that behaviour in any new endpoint (see `_clean_incoming` in `app.py`).

Other WATI constraints learned the hard way:
- Interactive buttons are **static**. A webhook CANNOT render dynamic buttons.
  Any list of choices must be sent as **text** and the user replies with a number.
- Response variables must be saved as **Custom Attribute** with the plain field
  name as the path (e.g. `recommendations`), and the webhook must be tested once
  in the builder before the mapping binds.
- Button `nodeResultId` overrides graph edges. If a button should go somewhere
  new, change `nodeResultId`, not just the edge.

---

# TASK: Add appointment booking via Google Calendar

## Goal

When a user picks **"Book a Site Visit"** or **"Talk to an Advisor"**, show them
real free slots from a shared Google Calendar, let them pick one by replying with
a number, create the calendar event, email the advisor, and store the appointment.

## Design decisions already made (do not redesign)

1. **Slot picker = numbered text list.** WATI cannot render dynamic buttons.
   The backend returns a formatted string; the user replies "2".
2. **One shared Google Calendar**, service-account owned. The 3 advisors are added
   as **event attendees** by email, so Google emails them the invite automatically.
   This works whether their emails are Workspace or personal Gmail.
3. **SQLite** (`appointments.db`) in the project folder. No external DB.
4. **Round-robin advisor assignment** across the 3 advisors.

## What to build

### 1. `calendar_service.py` (new)

Google Calendar integration. Uses a service account.

```python
# Required env vars (add to .env):
#   GOOGLE_CALENDAR_ID=<shared calendar id>
#   GOOGLE_SERVICE_ACCOUNT_FILE=service_account.json
#   ADVISOR_EMAILS=advisor1@x.com,advisor2@x.com,advisor3@x.com
#   BUSINESS_HOURS_START=10      # 10 AM
#   BUSINESS_HOURS_END=19        # 7 PM
#   SLOT_MINUTES=60
#   TIMEZONE=Asia/Kolkata
```

Functions:
- `get_busy_periods(days_ahead: int) -> list` — call Calendar `freebusy().query()`
  for the shared calendar over the next N days.
- `generate_candidate_slots(days_ahead: int) -> list[datetime]` — every slot in
  business hours, skipping Sundays, skipping slots less than 2 hours from now.
- `get_free_slots(days_ahead=5, limit=5) -> list[dict]` — candidates minus busy,
  each `{"index": 1, "start_iso": ..., "label": "Thu 24 Jul, 11:00 AM"}`.
- `create_event(slot_iso, customer_name, customer_phone, advisor_email, notes)`
  → creates the event with the advisor as attendee, `sendUpdates="all"` so Google
  emails them. Returns the Google event id.

**Important:** service accounts cannot invite attendees on personal calendars
without domain-wide delegation. Since we own the shared calendar and simply add
attendees, use `sendUpdates="all"`. If Google rejects attendee invites, fall back
to putting advisor details in the event description and log a warning — do not crash.

### 2. `appointments_db.py` (new)

SQLite, schema per the architecture doc:

```sql
CREATE TABLE IF NOT EXISTS appointments (
  appointment_id INTEGER PRIMARY KEY AUTOINCREMENT,
  lead_phone     TEXT,
  lead_name      TEXT,
  advisor_email  TEXT,
  property_ref   TEXT,
  google_event_id TEXT,
  slot_start     TEXT,
  appt_type      TEXT,      -- 'site_visit' | 'advisor_call'
  status         TEXT,      -- 'confirmed' | 'cancelled'
  created_at     TEXT
);
CREATE TABLE IF NOT EXISTS pending_slots (
  lead_phone TEXT PRIMARY KEY,
  slots_json TEXT,
  created_at TEXT
);
```

`pending_slots` is essential: when we show the user a numbered list, we must
remember which slot each number meant so `/book-slot` can resolve their reply.
Key it on the customer's phone number.

Functions: `save_pending_slots`, `get_pending_slots`, `save_appointment`,
`next_advisor()` (round-robin — store a counter or use `COUNT(*) % 3`).

### 3. New endpoints in `app.py`

**`POST /available-slots`**

Request (from WATI):
```json
{ "phone": "@phone", "appt_type": "site_visit" }
```
Behaviour: get free slots, save them to `pending_slots` for this phone, return a
numbered text block.

Response:
```json
{
  "slots_text": "1. Thu 24 Jul, 11:00 AM\n2. Thu 24 Jul, 2:00 PM\n3. Fri 25 Jul, 10:00 AM",
  "has_slots": "yes",
  "slot_count": 3
}
```
If no slots: `has_slots: "no"` and `slots_text` explaining an advisor will call.
Return `has_slots` as the **string** "yes"/"no" — WATI condition nodes compare
strings and booleans have failed before.

**`POST /book-slot`**

Request:
```json
{ "phone": "@phone", "choice": "@slot_choice", "name": "@name", "appt_type": "site_visit" }
```
Behaviour:
1. Load pending slots for the phone.
2. Parse `choice` — accept "2", "option 2", "2nd". If unparseable or out of range,
   return `booked: "no"` with a helpful `message`, do NOT crash.
3. Pick advisor round-robin.
4. Create the calendar event.
5. Save to `appointments`.
6. Clear pending slots.

Response:
```json
{
  "booked": "yes",
  "message": "Appointment confirmed for Thu 24 Jul, 2:00 PM. Arpit from Indihomes will meet you.",
  "advisor": "Arpit ",
  "slot_label": "Thu 24 Jul, 2:00 PM"
}
```

Keep all response values **flat strings** — WATI cannot read nested JSON reliably.

### 4. Error handling

Every endpoint must degrade gracefully. If Google Calendar is unreachable or
credentials are missing, return `has_slots: "no"` / `booked: "no"` with a message
saying an advisor will call to arrange the visit. Never return a 500 to WATI — a
crash mid-conversation is worse than a fallback message.

Add `GET /health` fields: `calendar: "connected"` or `"NOT CONFIGURED"`, and
`advisors_loaded: 3`.

## Testing (do this before declaring done)

```powershell
# 1. Health shows calendar connected
Invoke-RestMethod -Uri "http://localhost:8000/health"

# 2. Slots come back numbered
Invoke-RestMethod -Uri "http://localhost:8000/available-slots" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999999","appt_type":"site_visit"}'

# 3. Booking works
Invoke-RestMethod -Uri "http://localhost:8000/book-slot" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999999","choice":"2","name":"Test User","appt_type":"site_visit"}'

# 4. Booking the same slot twice must not double-book
# 5. Invalid choice ("9") returns booked:"no" with a friendly message, not a crash
```

Also verify the event actually appears in Google Calendar and the advisor
received an email.

## Style notes

- Match the existing code style: plain functions, no classes unless needed,
  defensive `.get()` everywhere, docstrings explaining WHY not what.
- All user-facing strings should sound like Rachna: warm, plain, no emoji,
  no exclamation-mark spam. Match the tone in `property_core.py`.
- Do not modify `property_core.py` or `llm_location.py` for this task.

---

# TASK: Free-text handling ("users typing instead of tapping buttons")

## The problem, from a real production conversation

A lead (Megha) went through the whole qualification flow correctly - area,
configuration, budget, flexibility, purpose, priority - and got a shortlist
of 3 properties. Then:

```
[Bot] Which one would you like to see in detail? Reply with its number.
[Megha] No one
[Bot] Please reply with a number between 1 and 3 to see that property.
[Bot] Would you like one of our property advisors to help you explore these options further?
[Megha] Send in borivali east also
[Megha] Not Right Now
```

Both typed replies were real, high-intent signals - "none of these fit" and
"show me a different area too" - and both were mishandled. "Send in borivali
east also" landed on a static yes/no button node with no webhook behind the
"no" path, so it silently fell through and the very next thing on record is
"Not Right Now", which reads in the CRM as an advisor decline from someone
who was actually still actively shopping.

**Root cause:** WATI's visual chatflow graph is edges = button clicks. A
typed reply that isn't one of the button labels (or, at a numbered-list
node, isn't a valid number) has nowhere to go in the graph.

## What was built

### 1. `intent_router.py` (new)

A small, dependency-free, **rule-based** classifier - no LLM call, no
network, deterministic. `classify(text)` looks for five GLOBAL intents that
can appear at almost any point in the conversation:

| Intent | Example phrases | 
|---|---|
| `stop` | "stop", "unsubscribe", "don't message me" |
| `talk_to_advisor` | "talk to someone", "call me", "connect me to an agent" |
| `reject_all` | "no one", "none of these", "not interested in these" |
| `change_location` | "send in borivali east also", "kandivali east" (bare) |
| `restart` | "start over", "restart" |

Anything else returns `{"intent": "none"}` and the caller falls back to
whatever local handling that endpoint already had - **no behaviour changed
for the common case** (a valid button tap or a valid number still works
exactly as before).

Why rule-based and not an LLM call: these five intents are each expressed in
a small, closed set of ways in real WhatsApp replies, a keyword/regex tier
answers them for free and instantly, and - critically for `stop` - a
compliance-relevant decision should never depend on "what the model felt
like today". Location extraction re-uses the exact same whitelist
(`llm_location.normalize_location` / `property_core.KNOWN_LOCALITIES_LOWER`)
the rest of the app already trusts; this module only adds the "is this even
a location-change request" trigger, never new location logic. See the
module docstring for the full design rationale and a note on adding an LLM
tier later if logs show the rule-based tier is missing real traffic.

**How to add a new phrase:** open `intent_router.py`, find the matching
`_STOP_PHRASES` / `_ADVISOR_PHRASES` / `_REJECT_PHRASES` / `_RESTART_PHRASES`
list, add the lowercase phrase. No other change needed - `classify()` checks
substrings, so "call me" also catches "can u call me pls".

### 2. `appointments_db.py` - `opted_out` table (new)

`mark_opted_out(phone)` / `is_opted_out(phone)` / `opted_out_count()`.
Deliberately separate from `conversation_tracker`'s `closed` status:
closing a conversation only stops the *current* 2-hour follow-up nudge; a
fresh `/search` reopens a new tracking row. `opted_out` is a permanent
do-not-contact flag any proactive send - the follow-up scheduler today,
anything else later - must check regardless of conversation state.

### 3. `followup_scheduler.py` - opt-out check (patched)

Before every sweep sends a re-engagement message, it now checks
`appointments_db.is_opted_out(phone)` first and skips (closing the row) if
so. This is the actual enforcement point for `stop` - classifying the
intent is useless without something that respects it.

### 4. `app.py` - `_run_global_intent()` + two entry points

`_run_global_intent(intent, req, phone)` executes the side effects for one
classified intent and returns a flat, WATI-friendly dict (`handled`,
`action`, `reply_text`, plus the usual `/search`-shaped fields for
`change_location`). It's the single place all five intents are handled, so
both entry points below share identical behaviour.

**Entry point A - `/property-detail` (patched, works today, no WATI
changes needed):** when the user's reply to "reply with its number" isn't a
valid number, it now runs `intent_router.classify()` on it *before* falling
back to the generic "please reply with a number" message. This directly
fixes the exact transcript above: "No one" -> `reject_all` -> a real offer
to widen the search or connect an advisor, instead of a repeated "reply
1-3". Because this webhook already exists and already fires at that node,
**this half of the fix is live the moment the backend is deployed** - no
WATI Builder change required.

**Entry point B - `POST /interpret-message` (new, needs WATI wiring):** the
general "any node, any time" fallback. Takes `phone`, `message`, and every
slot field the flow has collected so far (`location`, `configuration`,
`budget`, `purpose`, `amenities`, `builder`, `possession`, all optional) and
returns:

```json
{
  "intent": "change_location",
  "is_global": "yes",
  "handled": "yes",
  "reply_text": "Sure — here's what's available there:",
  "recommendations": "1. ...",
  "count": 3,
  "name1": "...", "detail1": "...", "image1": "...",
  "resolved_location": "Borivali East"
}
```

This is the endpoint that would have caught "Send in borivali east also" at
the advisor yes/no node in the transcript - but that node is a static WATI
button question with no webhook on the unmatched-reply path today. **Wiring
it up requires a change in WATI Builder, not just backend code** - see
"Required WATI wiring" below.

### 5. `/health`

Now reports `opted_out_count` alongside the existing fields, so you can see
at a glance whether the stop path is actually being hit in production.

## Required WATI wiring (for full "any point in the workflow" coverage)

The `/property-detail` fix is live with no WATI changes. To get the SAME
protection everywhere else in the flow (the advisor yes/no node, the
possession/builder questions, the budget-flexibility question, etc.), WATI
Builder needs:

1. Open the flow in WATI Builder.
2. Find the flow-level **"No Match" / "Fallback"** handling (WATI calls this
   the default path a message takes when it doesn't match any button or
   keyword at the CURRENT node - check under the node's settings or the
   flow's global fallback, depending on your WATI plan).
3. Point that fallback to a **new webhook node** calling
   `POST {{base_url}}/interpret-message` with body:
   ```json
   {
     "phone": "@phone",
     "message": "@whatsappMessage",
     "location": "@location",
     "configuration": "@configuration",
     "budget": "@budget",
     "purpose": "@purpose",
     "amenities": "@amenities",
     "builder": "@builder",
     "possession": "@possession"
   }
   ```
   (Use whatever custom-attribute names the flow already stores these
   under - see the existing `/search` node's webhook body for the exact
   names in use.)
4. Add a **Condition node** after it on `is_global`:
   - `is_global` Equal `yes` -> send `{{reply_text}}` as a text message,
     then (for `change_location` specifically) also send
     `{{recommendations}}` / `{{name1}}` etc. the same way the existing
     `/search` node's success path does, and route back into the flow at
     the property-picker step.
   - `is_global` Equal `no` -> fall through to whatever "I didn't
     understand, please tap a button" copy that node already had.

This is a one-time flow change; the endpoint itself needs no further work
to support it. Because WATI's fallback routing varies by plan/version,
verify the exact "no match" configuration against your actual WATI account
before wiring this (same caution as the rest of this document).

## Known limitations (v1, by design)

- **Rule-based only, no LLM tier.** Hinglish or indirect phrasing ("kuch
  aur dikhao", "ye theek nahi hai") won't be caught yet. Watch
  `/interpret-message`'s `intent: "none"` rate in logs; if a specific
  phrasing shows up repeatedly, either add it to the keyword list (cheap) or
  revisit adding an LLM tier (see `intent_router.py`'s docstring).
- **`reject_all` doesn't auto-widen the search.** It offers the choice back
  to the customer rather than guessing what would fit - deliberate, but
  worth revisiting if data shows most people just want the same criteria
  with a different area.
- **A bare "no" is never read as `reject_all`**, on purpose - it's a normal
  answer to unrelated yes/no questions elsewhere in the flow (e.g. "is that
  a firm budget?"). This means a genuinely short rejection like "no" (with
  nothing else) at the property-picker still falls through to the generic
  retry message. Acceptable tradeoff; do not "fix" this without checking
  what else in the flow would break.
- **`/interpret-message` needs the WATI-side wiring above** to cover nodes
  other than `/property-detail`. Until that's wired, only the property-
  picker node is protected.

## Testing (do this before declaring done)

Automated (no live WATI/Groq needed - `intent_router.py` is pure rules, and
the app-level tests mock `property_core.search`):

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
python -m unittest tests.test_intent_router -v
```

Manual, against a running `uvicorn app:app` (PowerShell, matching the style
used elsewhere in this file):

```powershell
# 1. Health shows the new opted_out_count field
Invoke-RestMethod -Uri "http://localhost:8000/health"

# 2. Reproduce "No one" at the property-picker (Entry point A - works today)
#    First save a shortlist for a test phone via a real /search call, then:
Invoke-RestMethod -Uri "http://localhost:8000/search" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999998","location":"Kandivali East","configuration":"2 BHK","budget":"1 Cr - 2 Cr"}'

Invoke-RestMethod -Uri "http://localhost:8000/property-detail" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999998","choice":"No one"}'
# Expect: intent = "reject_all", is_global = "yes", detail offers to widen / advisor.

# 3. Reproduce "Send in borivali east also" at the SAME node
Invoke-RestMethod -Uri "http://localhost:8000/property-detail" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999998","choice":"Send in borivali east also"}'
# Expect: intent = "change_location", is_global = "yes", a fresh recommendations block for Borivali East.

# 4. A genuinely unparseable, non-global reply must be unchanged (no regression)
Invoke-RestMethod -Uri "http://localhost:8000/property-detail" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999998","choice":"maybe the blue one"}'
# Expect: intent = "none", is_global = "no", the original "reply 1-3" message.

# 5. The generic fallback endpoint (Entry point B) directly
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999997","message":"talk to an advisor please"}'
# Expect: intent = "talk_to_advisor", is_global = "yes", reply_text confirms an advisor will contact them.

# 6. Opt-out actually sticks
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999996","message":"please stop messaging me"}'
Invoke-RestMethod -Uri "http://localhost:8000/health"
# Expect: opted_out_count went up by 1.

# 7. Empty / garbage body must never 500
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{}'
```

Also worth doing once: after wiring the WATI fallback node (see above),
replay the exact Megha transcript from a real WhatsApp number and confirm
"Send in borivali east also" now returns real Borivali East listings instead
of being silently dropped.

---

# CHANGELOG: WATI flow updated + a bug caught before deploy

## Bug found and fixed: `reply_text` was silently swallowing `recommendations`

While wiring the `/property-detail` global-intent branch into the real WATI
flow (see below), a bug was caught in `_run_global_intent()`'s
`change_location` handler before it ever reached a live customer.

**The bug:** `change_location` sets TWO fields on its result - `reply_text`
(a one-line intro, e.g. `"Sure - here's what's available there:"`) and
`recommendations` (the actual property listings from the fresh search).
`/property-detail`'s fallback combined them with:
```python
"detail": result.get("reply_text") or result.get("recommendations") or fallback
```
Since `reply_text` is always truthy when set, `or` short-circuits on the
first value and **never reaches `recommendations`**.

**Impact:** only the `change_location` path - i.e. only when someone typed
a new area (like "Send in borivali east also") at the property-picker
node. The customer would have seen just the intro line with no listings
after it. Every other intent (`stop`, `talk_to_advisor`, `reject_all`,
`restart`) only ever sets `reply_text`, so they were unaffected.

**The fix**, in `app.py`'s `/property-detail`:
```python
detail_parts = [p for p in (result.get("reply_text", ""),
                             result.get("recommendations", "")) if p]
detail_text = "\n\n".join(detail_parts) or \
    f"Please reply with a number between 1 and {len(items)} to see that property."
```
Both parts now show, joined by a blank line. Covered by a permanent
regression test - `test_change_location_at_property_detail_runs_a_fresh_search`
in `tests/test_intent_router.py` asserts both the intro AND the mocked
project name are present in `detail`.

**Lesson for future intent handlers:** if a handler in `_run_global_intent`
ever needs to return more than one piece of user-facing text, don't reach
for `or` to collapse them into a single field - `or` picks the first
truthy value and discards the rest. Combine explicitly (list + join, like
above) so every present field actually reaches the customer.

## WATI flow updated and imported

The production flow export (`Indihomes-main(prod)_1`) was parsed directly
(not worked from assumptions) and patched with the two changes below, then
re-imported into WATI Builder. Both map to real node IDs in the flow.

**Change 1 - `main_webhook-HFQPC` (`/property-detail`)**

Now also captures `intent` and `is_global` as response variables
(`prop_intent`, `is_global`). A new condition node,
`main_condition-propintent`, checks `@prop_intent == "change_location"`:
- true -> loops back to `main_question-sKKYv` (the property-picker
  question) so the customer immediately sees a fresh numbered list for the
  new area they asked about.
- false -> unchanged, falls through to the existing `main_message-SnfCo`
  (which now correctly shows the combined `reply_text` + `recommendations`
  for every other intent, or the real property detail, thanks to the bug
  fix above).

**Change 2 - `main_buttons-next`** ("Book a Site Visit / Talk to an Advisor
/ Not Right Now" - the exact node "Send in borivali east also" hit in the
Megha transcript)

Its `interactiveButtonsDefaultNodeResultId` (previously empty on every
button node in the flow) is now set to a new webhook node,
`main_webhook-interpret`, which calls `POST /interpret-message` with the
customer's raw typed text plus every slot collected so far. Downstream:
- `main_condition-intloc` checks `@intent == "change_location"` -> shows
  the intro + fresh listings (`main_message-intshow`), then loops into
  `main_question-sKKYv` just like Change 1.
- `main_condition-intglobal` checks `@is_global == "yes"` for everything
  else -> shows `{{reply_text}}` (`main_message-intreply`) if a global
  intent was recognised, or a generic "didn't catch that, please tap a
  button" (`main_message-intfallback`) if not - both loop back to
  `main_buttons-next` to re-ask the same question.

**One flagged uncertainty, now resolved by import:** `interactiveButtonsDefaultNodeResultId`
had no existing working example anywhere in the original flow export to copy
the edge-wiring convention from, so its wiring was inferred from how normal
button taps wire (item `nodeResultId` + matching edge). The import has been
done - **visually confirm in WATI Builder that the default (no-match) path on
`main_buttons-next` actually draws a connecting line to `main_webhook-interpret`**
before relying on it in production; this is the one part of the update that
wasn't backed by a working precedent in your file.

## Deployment status

- Backend fix (`app.py`): written, unit-tested (22/22 passing including the
  new regression test), ready to deploy.
- WATI flow: updated JSON imported into Builder.
- **Before going live:** re-run `python -m unittest tests.test_intent_router -v`
  one more time against the current `app.py` to confirm the fix, then do the
  visual check on `main_buttons-next`'s default path described above, then
  redeploy the backend so the running server matches what the imported flow
  now expects (`intent` / `is_global` on the `/property-detail` response,
  and the `/interpret-message` endpoint existing at all).

---

# CHANGELOG: two more bugs caught during live WATI testing (post-deploy)

Both of these were found using the ACTUAL production bot on a real phone,
after the changes above were deployed and imported. Neither was visible
from code review or the automated test suite alone - both needed a live
run against the real WATI Contact Attributes to surface. Documenting the
diagnosis process itself here, not just the fix, since the same class of
bug (WATI variable-type/syntax mismatches) is likely to recur elsewhere.

## Bug 1: condition nodes compared against `@variable` instead of `{{variable}}`

**Symptom:** "Send Andheri also" was typed at the advisor question. The
Contact Attributes showed the backend HAD correctly returned
`intent: "change_location"` and `is_global: "yes"` - but the bot displayed
the generic fallback message ("Sorry, I didn't quite catch that...") as if
neither condition had matched.

**Root cause:** WATI has TWO separate variable namespaces that look similar
but are not interchangeable:
- **Flow Variables** (shown with an `@` prefix in the picker) - populated by
  response variables mapped as `type: "ContactInputVariable"`.
- **Contact Attributes** (shown with a `{{ }}` prefix in the picker) -
  populated by response variables mapped as `type: "ContactCustomParameter"`.

All THREE new response variables added in the WATI flow update
(`intent`, `is_global`, `prop_intent`) were mapped as `ContactCustomParameter`
- i.e. they only exist as `{{intent}}`, `{{is_global}}`, `{{prop_intent}}`.
But all three new condition nodes were written referencing them as
`@intent`, `@is_global`, `@prop_intent` - Flow Variables that simply don't
exist. Every condition silently evaluated false against a nonexistent
variable, every time, regardless of what the backend actually returned.

The two ALREADY-WORKING condition nodes in the original flow
(`main_condition-slots` checking `{{has_slots}}`, `main_condition-booked`
checking `{{booked}}`) were the tell - both correctly used `{{ }}` because
`has_slots`/`booked` are also `ContactCustomParameter`. The mismatch was a
copy-paste error against the wrong existing pattern in the flow
(`main_condition-loc`, which correctly uses `@needs_clarification` because
`needs_clarification` is mapped as `ContactInputVariable` - a DIFFERENT
response-variable type with the opposite reference syntax).

**The fix (WATI Builder, no backend change needed):** re-pointed all three
condition nodes at the correct variable through the picker (not typed by
hand, to guarantee proper binding - same caution as the existing "webhook
must be tested once before the mapping binds" note below):

| Condition node | Was | Now |
|---|---|---|
| `main_condition-propintent` | `@prop_intent` | `{{prop_intent}}` |
| `main_condition-intloc` | `@intent` | `{{intent}}` |
| `main_condition-intglobal` | `@is_global` | `{{is_global}}` |

**Rule going forward, added to the "CRITICAL: WATI's two variable syntaxes"
section above this changelog - re-read it before adding any new condition
node:** the reference syntax for a response variable in a Condition node is
determined by its `responseVariables` `type` in the webhook that produced
it, NOT by convention or by what "looks right":
- `type: "ContactCustomParameter"` → reference as `{{name}}` in conditions
  AND in message templates.
- `type: "ContactInputVariable"` → reference as `@name` in conditions AND
  in later webhook request bodies.
When adding a new webhook response variable, immediately check which type
it was mapped as before writing the condition node that reads it - don't
assume `@` just because that's the syntax used inside webhook request
bodies elsewhere in the flow (a different context with its own rule, see
the original CRITICAL section above).

## Bug 2: `{{recommendations}}` leaked as a literal, unsubstituted token

**Symptom:** after Bug 1 was fixed, testing continued with "Send Andheri
also" (Andheri is a real Mumbai area, just not one Indihomes stocks). The
bot correctly said *"Sorry, I didn't catch which area you meant."* - but
followed it with a second line reading literally: `{{recommendations}}`.

**Root cause:** `_run_global_intent`'s `change_location` branch has TWO
early-exit paths that return before ever calling `search()` - one when
`resolve_location_text()` finds no matching inventory, one when the
conversation lock can't be acquired. Neither set a `recommendations` key at
all. `main_message-intshow`'s template is:
```
{{reply_text}}

{{recommendations}}
```
`{{recommendations}}` is a Contact Attribute - **persistent per contact,
not reset per conversation turn.** On a contact who had never had that
attribute set before (no prior successful search), WATI had nothing to
substitute and printed the literal unsubstituted token straight into the
WhatsApp message - the exact same failure mode `_clean_incoming()` already
guards against on the INBOUND side (see the CRITICAL section above), just
mirrored on the outbound side, which nothing was guarding.

**Scope check - does this affect the original `/search` flow?** No. Every
return path inside `property_core.search()` unconditionally includes a
`recommendations` key (checked directly), so `main_message-recommend` (the
first shortlist a customer ever sees) was never at risk. This bug was
isolated to the two new early-exits added for the free-text feature, which
return before `search()` is ever called.

**The fix**, both early-exits in `app.py`'s `_run_global_intent`
`change_location` branch now explicitly include `"recommendations": ""`:
```python
if not normalized:
    return {"handled": "no", "action": "change_location",
            "reply_text": "Sorry, I didn't catch which area you meant.",
            "recommendations": ""}
...
if not conversation_lock.acquire(phone):
    return {"handled": "no", "action": "change_location",
            "reply_text": "Still working on your last request - one moment.",
            "recommendations": ""}
```
Covered by two new regression tests in `tests/test_intent_router.py`:
`test_change_location_unrecognised_area_always_includes_recommendations_key`
and `test_change_location_lock_contention_also_includes_recommendations_key`
- both assert the key is present (as `""`) even when no search ran.

**Lesson for future intent handlers, added to Bug 1's fix note above:** any
result dict that can flow into a WATI message template referencing
MULTIPLE `{{variable}}` placeholders must set EVERY one of those keys on
EVERY return path through that handler - including early exits - even if
the value is just `""`. A key that's sometimes present and sometimes
missing doesn't fail loudly; it silently leaks the raw `{{placeholder}}`
text to a real customer on whichever paths omit it.

## Diagnosis method worth reusing

Both bugs were found the same way, and it's a repeatable technique for
future WATI issues: **check the contact's actual Custom Attributes / Flow
Variables in WATI right after a live message**, not just the bot's visible
reply. The visible reply only shows what the MESSAGE TEMPLATE did with the
data; the attribute values show what the BACKEND actually returned. When
those two disagree (backend clearly returned the right value, bot behaved
as if it hadn't), the bug is almost always in the WATI-side variable
reference (wrong syntax, wrong type, or a missing key), not in the backend
logic - which is exactly what both bugs above turned out to be.

## Deployment status (updated)

- Backend: `app.py` fix for Bug 2 deployed; `tests/test_intent_router.py`
  has 24 tests total (22 previous + 2 new regression tests for Bug 2), all
  passing.
- WATI flow: Bug 1's three condition-node fixes applied directly in
  Builder (no re-import needed - existing nodes edited in place).
- **Both bugs confirmed fixed via live WhatsApp test** - "Send Andheri
  also" now correctly shows only the "didn't catch which area" message
  with no leaked placeholder text; a real, stocked area (e.g. "Send Malad
  West also") should be tested next to confirm the full change_location
  success path (fresh listings + loop back into the property-picker) still
  works end-to-end after all three fixes.

---

# TASK: Business-hours gating (10 AM - 7 PM IST)

## Source

Implemented from `Indihomes_Business_Hours_Gating.docx` (design doc,
sections 1-6). Read that document for the full business rationale; this
section covers what was actually built in THIS project (Phase 1 / Direct
Website bot) and where it diverges from or interprets an ambiguity in the
original spec.

**Scope note:** the design doc also covers a Phase 2 Campaign Service
(Housing.com / Meta Ads leads, §3.3 - persisted pending_queue + 9 AM flush
job) that lives in a SEPARATE codebase, not this one. Only §3.1 (shared
utility) and §3.2 (this reactive bot) are implemented here. §3.3 needs the
same `business_hours.py` file dropped into that other project and its own
queue/flush-job wiring - ask for that as a separate pass once pointed at
the right folder.

## What was built

### 1. `business_hours.py` (new)

Exactly the shared utility from the doc's §3.1, plus two small additions
needed to support the notice-tracking logic below:
- `is_business_hours(dt=None) -> bool` - 10:00-19:00 IST, inclusive of
  both endpoints. Always converts to IST first regardless of the caller's
  timezone (Railway containers run UTC).
- `today_ist_date(dt=None) -> str` - 'YYYY-MM-DD' in IST, used to gate the
  once-per-day off-hours notice by IST calendar day, not UTC day (which
  could flip mid-evening IST and cause a spurious second notice).
- `next_business_open(dt=None) -> datetime` - not currently called by
  anything in this project, included because the doc's §3.3 (Phase 2) will
  need it for queue-flush scheduling; kept here so both codebases can share
  one file rather than each reinventing it.

Deliberately zero dependencies beyond the stdlib, so this one file can be
copied as-is into the Phase 2 codebase without pulling this project's
`requirements.txt` along with it.

### 2. `conversation_tracker.py` - off-hours notice tracking (new)

Per the doc's own instruction (§3.2: "conversation_tracker.py (SQLite)
stores the notification flag alongside existing conversation state - no
new table required"), a new column `off_hours_notified_date` was added to
the existing `conversation_activity` table (migrated in via a safe
`ALTER TABLE` that swallows the "duplicate column" error on every run
after the first - same lightweight pattern as every other table's
`CREATE TABLE IF NOT EXISTS` in this project, no external migration tool).

Two new functions:
- `should_send_off_hours_notice(phone) -> bool` - True if this phone
  hasn't been notified yet today (IST calendar date).
- `mark_off_hours_notified(phone) -> None` - records today's date. Unlike
  `touch_user_message`, this INSERTs a row if none exists (a phone's very
  first message could land off-hours, before any `/search` has ever run
  `touch_bot_message` for them).

### 3. `app.py` - `_off_hours_text()` gate + wired into every customer-facing endpoint

A single shared helper, `_off_hours_text(phone)`, returns `None` if within
business hours (caller proceeds normally - zero behaviour change for the
common case) or a string to use as the ENTIRE customer-facing reply if
we're off hours.

Wired into every endpoint that produces text a customer actually reads:
`/search`, `/location`, `/property-detail`, `/interpret-message`,
`/available-slots`, `/book-slot`, `/advisor-request`. Each gate sits at the
very top of the function, before any real processing - no LLM call, no
Google Calendar call, no search, ever runs off-hours. Each returns a
degraded response in that endpoint's OWN normal shape (never a 500),
plus a `business_hours: "no"` flag for visibility/debugging.

**Deliberately NOT gated:**
- `/parse-priorities` - pure classification, produces no customer-facing
  text of its own (its output only feeds WATI's own routing to the next
  static question).
- `/save-lead` - a CRM write, not a chat reply. Gating this would delay
  CRM updates for conversations that are already in progress, which is a
  data-integrity concern unrelated to "don't send replies at 2 AM" - the
  doc's stated objective is about REPLIES, not bookkeeping.
- `/debug-search`, `/debug-location` - developer-only, never customer-facing.
- The WATI flow's static opening message and button prompts (before the
  user answers anything) aren't backend calls at all, so there's nothing
  in THIS codebase to gate there - consistent with the doc's own §2
  framing ("WATI is used purely as a communication layer").

### 4. `/location`'s gate reuses EXISTING WATI wiring - no flow change needed

Worth calling out specifically: off hours, `/location` returns
`needs_clarification: "yes"` with the off-hours text as `clarify_question`.
`main_condition-loc` already routes that straight to `main_question-clarify`,
which displays `@clarify_question` - so the off-hours notice appears with
**zero WATI Builder changes**, the same principle used for the
`/property-detail` fix in "Free-text handling" above. Every other gated
endpoint also needs no WATI changes, since each just repurposes fields the
flow already displays (`recommendations`, `detail`, `slots_text`, `message`,
`reply_text`).

### 5. `/health`

Now reports `business_hours: "open"` or `"closed"`.

## Design deviation, called out explicitly

The doc's §3.2 says: *"repeat messages in the same off-hours window don't
trigger repeat notices"* - which could be read as implying true silence on
the 2nd+ off-hours message. **That's not expressible in this endpoint
shape.** This bot is a synchronous, reactive webhook: WATI blocks waiting
for a response to every call it makes, and every downstream Message/
Question node needs SOME text to render - an empty string risks an error
or a blank chat bubble, not a clean no-op (the doc's proactive-send
language in §3.3, by contrast, genuinely CAN skip a send outright, since
that side is not request/response bound).

**What was actually built:** the FIRST off-hours message today gets the
full notice (`_OFF_HOURS_NOTICE`); every off-hours message after that gets
a short, DISTINCT line (`_OFF_HOURS_SHORT`, "We're currently closed - back
at 10 AM IST.") instead of the full paragraph repeating. This satisfies
the spirit of "no repeat notices" (the same paragraph never shows twice)
within what a reactive webhook can actually do. If real usage shows this
is still too chatty (e.g. a lead spamming messages overnight), the fix is
to revisit this function alone - `_off_hours_text()` is the single choke
point every gated endpoint calls through.

## Known limitations / things to watch

- **`/book-slot` gates unconditionally**, including for a slot list shown
  during business hours where the customer's reply lands right at the
  6:59 PM edge. This mirrors the doc's own §6.2 trade-off ("response
  latency increases... slightly reduces the instant-response advantage")
  rather than trying to special-case the edge - the doc explicitly accepts
  this cost for Phase 2's proactive sends, and the same reasoning applies
  here.
- **The off-hours notice text is currently backend-only copy**, not
  configurable from WATI. If the business wants to edit the wording
  without a redeploy, `_OFF_HOURS_NOTICE` / `_OFF_HOURS_SHORT` would need
  to move to an env var or a WATI-side template - not done here since the
  doc didn't ask for that and it's easy to add later without touching the
  gating logic itself.
- **Phase 2 (§3.3) is not implemented in this codebase** - see "Scope
  note" above.

## Testing

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
python -m unittest tests.test_business_hours -v
```

Covers: `is_business_hours()` boundary times (10:00/19:00 inclusive,
9:59/19:01 excluded) and timezone conversion; `next_business_open()`;
`today_ist_date()` including a UTC-day-vs-IST-day rollover case;
`conversation_tracker`'s notice tracking (fresh phone, idempotent marking,
empty-phone safety); and, for every gated endpoint, that off-hours (a)
returns `business_hours: "no"`, (b) never calls the real underlying logic
(`call_llm`, `calendar_service.get_free_slots`, `calendar_service.create_event`,
`email_service.send_booking_notification` are all asserted NOT called), and
(c) that within-hours behaviour is completely unchanged (no `business_hours`
key appears at all in the normal-hours response). Also confirms the
first-notice-vs-repeat-notice distinction directly.

Manual, against a running `uvicorn app:app`:

```powershell
# 1. Health shows current status
Invoke-RestMethod -Uri "http://localhost:8000/health"
# Look at the "business_hours" field: "open" or "closed" depending on when you run this.

# 2. Force an off-hours response to inspect the shape (works any time of day -
#    /debug-search bypasses the gate, so use a gated endpoint directly and
#    just read whichever field you'd expect the gate to touch; if it's
#    currently within business hours, this will show NORMAL behaviour -
#    that's correct, it means the gate is doing nothing when it shouldn't).
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999995","message":"hello"}'
# During business hours: intent classified normally, no business_hours key.
# Outside business hours: business_hours = "no", reply_text = the notice.

# 3. Confirm the once-per-day behaviour (run twice off-hours, same phone)
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999994","message":"hi"}'
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999999994","message":"hi again"}'
# Expect: first reply_text is the full notice, second is the short line - different text.
```

To actually exercise this without waiting for real off-hours, temporarily
patch the system clock is not practical on a live server - rely on the
automated tests above (which pass explicit datetimes / mock the gate) for
boundary correctness, and use the manual checks only to confirm current
real-time behaviour matches what `/health` reports.

---

# CHANGELOG: burst-message location bug (production, Hitesh transcript)

## The transcript

```
[21:37:17] Hitesh: Malad
[21:37:18] Hitesh: Goregaon        <- sent 1 second later
[21:37:19] Bot: Just to narrow it down - Malad East or Malad West?
[21:37:20] Hitesh: Other Area
```

Two distinct failures in one short exchange:

1. "Goregaon" was sent while the bot was still processing "Malad" - by the
   time the webhook for "Malad" returned and the flow advanced to the
   "Malad East or Malad West?" clarify question, "Goregaon" landed as the
   REPLY to that question instead of a fresh message. It doesn't match
   either offered candidate.
2. Confused, Hitesh then typed/tapped "Other Area" - the MENU LABEL from
   the very first area-selection buttons node, not a real place name -
   which also lands on the same stale clarify question.

This is the exact message-burst race flagged as a risk much earlier in
this project (see "Free-text handling", above): *"She could just as
easily have sent 'Thane' then 'mulund' two seconds apart... buffer inbound
messages, or you'll classify half a thought."* True server-side debouncing
turned out to be the wrong fix once actually reasoned through (see below) -
this is the fix that was built instead.

## Why debouncing the HTTP response is NOT the fix

The instinctive fix - hold the first webhook's response open for ~2
seconds to see if a second message arrives, then process both together -
was considered and rejected. `/location` is a SYNCHRONOUS webhook: WATI
blocks waiting for a response to every call it makes, and the flow only
becomes ready to accept the customer's NEXT message once it has that
response and has advanced to the next node. Holding the first response
open doesn't give the second message anywhere to arrive sooner - if
anything it delays the flow from being ready to receive it. The race
can't be prevented at the transport layer from this backend; the fix has
to make the backend robust to WHICHEVER message wins the race, not try to
reorder them.

## What was actually built, both in `llm_location.py`'s `location()`

### Fix 1 - the "Other Area" sentinel

If `raw.strip().lower()` is `"other area"` or `"other"` while a
clarification is pending, that's recognised explicitly: clear the stale
clarification, ask a fresh open question ("Sure - which area are you
looking in?"), and - important - call `reset_location_retry()`, not
`increment_location_retry()`. This is the customer asking to redo the
question, not a failure to understand them, so it must not count toward
the 3-attempt handoff threshold. Checked BEFORE burning an LLM call on
obvious non-location text.

### Fix 2 - the fresh-location override

When a reply doesn't match the offered candidates AND isn't the "other
area" sentinel, `location()` now checks - deterministically, no LLM call -
whether the raw reply is itself a real, known area on its own, via the
SAME `normalize_location()` whitelist `_resolve()` already trusts:

```python
if match is None and raw:
    override = normalize_location(raw.strip())
    if override:
        appointments_db.reset_location_retry(phone)
        if len(override) == 1:
            # unambiguous - resolve immediately
            ...
        else:
            # still ambiguous, but a DIFFERENT ambiguity than what was
            # pending (e.g. Goregaon E/W instead of Malad E/W) - replace
            # the stale clarification with this new one
            ...
```

For Hitesh's exact case: "Goregaon" doesn't match "Malad East"/"Malad
West", but `normalize_location("Goregaon")` returns `["Goregaon East",
"Goregaon West"]` (a whitelisted, real result via `SPLIT_RULES`) - so
instead of silently failing or looping the now-irrelevant Malad question,
the bot asks a FRESH, correct clarification: "Just to narrow it down -
Goregaon East or Goregaon West?"

**Why this doesn't need the LLM:** `normalize_location()` is a pure
lookup against `SPLIT_RULES` + the real inventory whitelist
(`KNOWN_LOCALITIES_LOWER`) - same trust boundary `_resolve()` already
relies on for the primary path. A non-empty result is as trustworthy as
any other normalized location in this codebase, and it's instant/free
instead of a network round trip.

**What's still NOT fixed, honestly:** if WATI genuinely never delivers a
rapid second message to this backend at all (dropped client-side before
ever calling the webhook), no backend code can recover it - that failure
mode, if it exists, is outside what `llm_location.py` can control. This
fix only guarantees that WHICHEVER message the backend DOES receive gets
interpreted sensibly, not that every burst message is guaranteed to
arrive.

## Testing

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
python -m unittest tests.test_location_burst -v
```

Covers both fixes directly (seeding pending-clarification state via
`appointments_db`, same technique as the existing
`tests/test_pending_clarification_live.py`, so no GROQ_API_KEY or network
is needed - both fixed paths return before `call_llm()` is ever reached):
the "Other Area" sentinel (case-insensitivity, retry-counter reset,
no-pending-state no-op); the fresh-location override (unrelated known area
replacing a stale clarification, an unambiguous override resolving
immediately, a real answer to the actual question still winning over the
override, and unrecognisable text still falling through to the LLM path
unchanged - a regression guard that this fix doesn't change behaviour for
genuinely unclear input).

---

# CHANGELOG: Lead-safety-net - fallback wiring on every button node + needs_human logging

## What was found

A production transcript (Hitesh Tailor, sent to the team outside business
hours) showed a lead going cold after typing "Other Area" at the area
picker. Investigating it turned up two separate things, only one of which
was actually still broken:

1. **Already fixed** - the exact mechanism in that transcript (a burst of
   messages landing on a stale `main_question-clarify` question) was
   root-caused and patched in `llm_location.py` - see the "burst-message
   location bug" changelog above this one. No further action needed there.
2. **Still broken** - every `InteractiveButtons` node in the flow EXCEPT
   `main_buttons-next` had an empty `interactiveButtonsDefaultNodeResultId`.
   Free text or an unmatched tap at `consent`, `config`, `budget`, `flex`,
   `purpose`, `priority`, `possession`, `wFpLC` (loan follow-up), `aIINr`
   (area picker, as defence-in-depth alongside fix #1 above), or `RRfox`
   (closing loan menu) had nowhere to go.
3. **A silent gap even where the fallback DID exist** - `_run_global_intent`'s
   final branch, reached whenever `intent_router.classify()` returns
   `"none"`, returned `{"handled": "no", "action": "none", "reply_text": ""}`
   and did nothing else. The customer still saw a real message (WATI's
   `is_global=="no"` branch shows static local copy, not this empty
   `reply_text` - see `main_message-intfallback`), but nothing was ever
   logged. A lead that hit this looked, in the CRM, indistinguishable from
   one who simply never replied.

## What was built

### 1. `appointments_db.py` - `needs_human` table (new)

`mark_needs_human(phone, name, flow_step, raw_message)`,
`needs_human_count()`, `list_needs_human(unnotified_only, limit)`,
`mark_needs_human_notified(ids)`. Deliberately separate from `opted_out`
and from `conversation_tracker`'s follow-up timer - this is a worklist for
a human to look at BECAUSE the bot couldn't help, not a contact-preference
flag. A phone can appear more than once; repetition is itself a signal.

### 2. `app.py` - `_run_global_intent`'s `"none"` branch (patched)

Now calls `appointments_db.mark_needs_human()` best-effort (same
try/except/log-and-swallow contract as every other side effect in this
function) before falling through to the existing return. `reply_text`
itself is left as `""` on purpose - both call sites (`/interpret-message`
and `/property-detail`) already have real, non-blank local copy for
`is_global=="no"`; this branch's only job is the logging side effect.

`InterpretMessageRequest` gained an optional `flow_step` field so each
WATI node's fallback webhook can tag which node it came from (e.g.
`"budget"`, `"location_selection"`). Falls back to `"property_picker"`
when absent, since `/property-detail`'s call site pre-dates this field.

### 3. `GET /needs-human-leads` + `POST /needs-human-leads/ack` (new)

An advisor-facing worklist endpoint. `GET` returns unnotified rows newest
first (`include_notified=true` to see everything); `POST .../ack` marks
given ids notified so they stop resurfacing. No auth added - same trust
boundary as every other endpoint in this file (see the function's own
docstring for the caveat before exposing this publicly).

`/health` now also reports `needs_human_count`.

### 4. WATI flow - `Indihomes-main_v2_lead-safety-net.json` (new export)

Every previously-empty-default button node now points at a dedicated
webhook node (`main_webhook-fb-*`) calling the EXISTING `/interpret-message`
endpoint - not a new one - each with a hardcoded, distinct `flow_step` in
its body. All ten (including `main_buttons-next`'s pre-existing one) funnel
into a shared `main_condition-fb-global` → `{{is_global}}=="yes"` branches
to `main_message-fb-ack` (shows `{{reply_text}}`, i.e. a real global intent
fired - stop/talk_to_advisor/reject_all/restart/change_location), the
`"no"` branch to a generic `main_message-fb-fallback` acknowledgment.

**Deliberately terminal, not looped back into the flow.** Unlike
`main_buttons-next` (which loops back to itself), these nine nodes sit at
different qualification stages with no single correct "resume" point.
Falling to a human via the `needs_human` queue is the safe default here.
One known limitation this implies: a `restart` intent fired from these
nodes gets its DB state cleared (per `_run_global_intent`) but the WATI
conversation position itself doesn't rewind - acceptable since an advisor
picks it up from the queue, not worth the added graph complexity to fix
for v1.

**Also fixed in this export**: the exported JSON on disk still had
`@intent`/`@is_global`/`@prop_intent` in three condition nodes
(`main_condition-intloc`, `main_condition-intglobal`,
`main_condition-propintent`), even though the "two more bugs caught during
live WATI testing" changelog above documents these were already corrected
to `{{...}}` directly in Builder. Re-exporting from a point before that
live fix and re-importing it would have silently REGRESSED a bug already
fixed in production. Corrected in the new export so this doesn't happen.

## Testing

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
python -m unittest tests.test_intent_router -v
```

Four new tests added to the existing `AppGlobalIntentTests` class:
`test_none_intent_logs_needs_human_with_flow_step`,
`test_none_intent_without_flow_step_defaults_sensibly`,
`test_needs_human_leads_endpoint_lists_and_acks`, and
`test_recognised_intent_does_not_log_needs_human` (a real global intent
must NOT also create a needs_human row).

Manual, against a running `uvicorn app:app`:

```powershell
# 1. Health shows the new field
Invoke-RestMethod -Uri "http://localhost:8000/health"
# Look for needs_human_count.

# 2. Reproduce an unclassifiable reply at a flow_step and see it logged
Invoke-RestMethod -Uri "http://localhost:8000/interpret-message" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999911111","message":"asdkjfh","flow_step":"budget","name":"Test Lead"}'
Invoke-RestMethod -Uri "http://localhost:8000/needs-human-leads"
# Expect: one row, flow_step="budget", raw_message="asdkjfh".

# 3. Ack it and confirm it disappears from the default (unnotified) view
Invoke-RestMethod -Uri "http://localhost:8000/needs-human-leads/ack" -Method Post `
  -ContentType "application/json" -Body '{"ids":[1]}'
Invoke-RestMethod -Uri "http://localhost:8000/needs-human-leads"
# Expect: that row gone; still visible with ?include_notified=true.
```

Before going live: import `Indihomes-main_v2_lead-safety-net.json` into
WATI Builder, then visually confirm each of the nine new default paths
actually draws a connecting line to its `main_webhook-fb-*` node (same
caution as the original `main_buttons-next` import - default/no-match
edges have no working precedent to copy from before this change, so treat
the first import as unverified until checked in the Builder UI). Also
confirm the three condition-node variable fixes landed (`{{prop_intent}}`,
`{{intent}}`, `{{is_global}}`) - if they show as `@`-prefixed after import,
re-point them through the picker as described in the Bug 1 fix above.

## Known limitations

- **Question-type free-text nodes** (`main_question-wYPyQ`,
  `main_question-jzbHS`, `main_question-GLNoN`, `main_question-clarify`,
  `main_question-slotpick`, `main_question-sKKYv`) still have no equivalent
  fallback for what happens after their native 3-attempt retry is
  exhausted - WATI's schema doesn't expose a routable "max fails" edge for
  Question nodes the way it does a default for Buttons nodes. Closing this
  gap needs a backend-side idle-session watchdog (a scheduled job that
  detects a lead who stopped mid-question with no reply for N minutes),
  which belongs in Phase 2's polling infrastructure, not this reactive
  webhook backend - not built as part of this change.
- **`needs-human-leads` endpoints are unauthenticated** - fine behind the
  current private backend URL, but should get auth before any
  advisor-facing dashboard calls them from outside that trust boundary.

---

# CHANGELOG: `/lead-fallback` - matching the backend to the flow that actually imported

## What happened

Every later, more elaborate WATI flow version built during this project
(v2 through v4, adding a continuation loop, a `change_location` branch
with real listing delivery, condition-variable fixes) **repeatedly failed
to import into WATI Builder** with a generic "Request failed" error, even
after multiple rebuilds and structural validation. Eventually a bare
re-import of a file that had ALREADY imported successfully once before
also failed - conclusive evidence the block was environmental (WATI
session/service), not anything in the JSON content, which had in fact
been correct all along.

What's actually live in WATI right now is an EARLIER, simpler draft -
`Indihomes-main_prod__v4_phase1-fallback.json` (despite the "v4" in the
filename, this is structurally the FIRST fallback design from this
project, predating the /interpret-message-based versions). It successfully
imported before the environmental issue started blocking further imports.

## The gap this left

That imported flow wires all 10 previously-empty button-node defaults to
dedicated webhook nodes that call `POST /lead-fallback` - an endpoint that
was designed early in this project but never actually implemented in
`app.py`. Every one of those 10 nodes would have 404'd the moment a real
customer triggered one.

## What was built

`LeadFallbackRequest` + `POST /lead-fallback`, matching this flow's
EXISTING webhook contract exactly (`phone`, `name`, `last_step`,
`raw_message`, `flow_node_id` in; `reply_text`, `is_business_hours` out) -
no WATI changes needed, since the flow already imported successfully and
re-importing has been unreliable.

Internally, this reuses `intent_router.classify()` and `_run_global_intent()`
- the exact same logic `/interpret-message` uses - so behaviour (opt-out,
advisor handoff, reject_all, restart, and `needs_human` logging for
anything unclassifiable) is consistent between both entry points; only the
request/response shape differs to match what each flow version actually
sends and reads.

**One deliberate difference from `/interpret-message`:** this flow's
message node only displays `{{reply_text}}` - there's no separate
`{{recommendations}}` placeholder the more elaborate version has. For
`change_location`, `/lead-fallback` combines `reply_text` and
`recommendations` into a single `reply_text` string before returning, so
real listings still reach the customer rather than only the intro line -
same combine pattern already used in `/property-detail`'s
unparseable-choice branch.

## Known limitations of this simpler flow version (accepted, not fixed)

- **`main_message-fallback-ack` is still a genuine dead end** - no
  Question/Buttons node listens for whatever the customer types next
  (unlike the v3/v4 continuation loop, which never made it into
  production). A customer who keeps chatting after a fallback message
  gets no further response until they trigger a different part of the
  flow. Fixing this needs the same WATI-side change v3 already made
  (main_question-fb-continue) - blocked on the same import issue as
  everything else, not on any backend gap.
- **`change_location` fired from here has no budget/configuration
  context** - `LeadFallbackRequest` doesn't forward the conversation's
  collected slot fields the way `InterpretMessageRequest` does, so a
  fresh-area search here filters on location alone.
- **No `stop`-specific carve-out** - unlike v3's `main_condition-fb-stop`,
  this flow has no branching at all after the webhook call; `stop`'s
  reply_text ("You won't hear from us again...") displays correctly, but
  there's no flow-level distinction preventing further prompts afterward -
  moot in practice since the node is terminal anyway (see above).

## Testing

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
uvicorn app:app --host 0.0.0.0 --port 8000
```

```powershell
# Real global intent
Invoke-RestMethod -Uri "http://localhost:8000/lead-fallback" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999913001","name":"Test","last_step":"budget","raw_message":"call me instead","flow_node_id":"main_buttons-budget"}'
# Expect: reply_text="Perfect! An Indihomes advisor will contact you shortly."

# change_location - confirm listings are actually in reply_text now
Invoke-RestMethod -Uri "http://localhost:8000/lead-fallback" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999913002","name":"Test","last_step":"priority","raw_message":"show me something in Malad","flow_node_id":"main_buttons-priority"}'
# Expect: reply_text starts with "Sure - here'"'"'s what'"'"'s available there:" and
# is followed by actual numbered listings, not just the intro line.

# Unclassifiable - confirm it's logged
Invoke-RestMethod -Uri "http://localhost:8000/lead-fallback" -Method Post `
  -ContentType "application/json" -Body '{"phone":"919999913003","name":"Test","last_step":"consent","raw_message":"asdkjfh","flow_node_id":"main_buttons-consent"}'
Invoke-RestMethod -Uri "http://localhost:8000/needs-human-leads"
# Expect: a row with flow_step="consent", raw_message="asdkjfh".
```

Deploy this to Railway, then test one real WhatsApp message per outcome
above, checking the actual bot reply against what `/lead-fallback` returns.

---

# CHANGELOG: fixed the fallback dead end (v3 import)

## What was found

Live-tested immediately after importing `Indihomes-main_v2_lead-safety-net.json`:
Yashh Rane walked the flow normally, typed free text at the priority
question ("Not sure, whatever you recommend"), correctly got routed to
`main_webhook-fb-priority` → `main_condition-fb-global` (false branch,
since this wasn't a global intent) → `main_message-fb-fallback`. That
message displayed correctly. But `main_message-fb-fallback` (and
`main_message-fb-ack`) had no outgoing edge and no Question/Buttons node
after them - nothing in the flow was listening for whatever the customer
typed next. The exact class of bug this whole feature exists to fix,
reintroduced one layer downstream by the fix itself.

## What was built - `Indihomes-main_v3_lead-safety-net.json`

Four new nodes, inserted after the existing `main_message-fb-ack` /
`main_message-fb-fallback` pair:

```
main_message-fb-ack ------┐
main_message-fb-fallback -┴-> main_question-fb-continue
                                ("Anything else, or want an advisor?")
                                       ↓
                              main_webhook-fb-continue
                                (re-runs /interpret-message,
                                 flow_step="post_fallback")
                                       ↓
                              main_condition-fb-stop  <-────────┐
                               ↓ true          ↓ false        │
                       main_message-fb-stopped   main_condition-fb-global
                       (terminal - opt-out           ↓ true    ↓ false
                        confirmed, do NOT ask     main_message-fb-ack / -fallback
                        "anything else?")              (loops back up)
```

**`main_condition-fb-stop` (new)** sits in front of the existing
`main_condition-fb-global` and checks `{{intent}} == "stop"` first. All 10
`main_webhook-fb-*` webhooks were re-pointed to target this new condition
instead of `main_condition-fb-global` directly - it's the single choke
point every fallback path now runs through, both on first entry and on
every loop iteration via `main_webhook-fb-continue`.

**Why `stop` is carved out and everything else loops:** `reject_all` and
`change_location`'s own `reply_text` already ends with a question
("...would you like me to widen the search, or have an advisor call you
instead?") - that reply had nowhere to route a follow-up before this fix,
which was its own latent version of the same bug. Looping fixes that too.
`stop`, by contrast, must not be followed by another question - continuing
to prompt someone who just opted out reads as ignoring the opt-out, even
if the prompt itself is compliant. `main_message-fb-stopped` shows the
same `{{reply_text}}` ("You won't hear from us again...") and genuinely
ends - no further node, matching the one case where a dead end is correct.

**`main_question-fb-continue` (new)** - a plain free-text Question node,
same shape and same native 3-retry-then-repeat behavior as every other
free-text Question node in this flow (e.g. `main_question-wYPyQ`). Prompts
"Is there anything else you'd like to share, or would you like me to
connect you with an advisor now?"

**`main_webhook-fb-continue` (new)** - re-runs whatever they typed through
the same `/interpret-message` endpoint, `flow_step: "post_fallback"` so
these loop iterations are distinguishable in the `needs_human` log from
the original per-node dead ends.

**No backend code change required** - `/interpret-message` already
accepts arbitrary `flow_step` values and handles repeated calls for the
same phone with no special casing needed. This is a WATI-flow-only fix.

## Testing

Manual only, since this is a graph-structure fix with no new backend
behavior to unit test:

1. Import `Indihomes-main_v3_lead-safety-net.json` into WATI Builder.
2. Test each of the 4 new nodes once in Builder (per the "must-test-once"
   webhook-binding rule - applies to `main_webhook-fb-continue` same as
   every other webhook node in this flow).
3. Walk the flow live, hit a fallback (e.g. free text at the priority
   question), then type something ELSE after the fallback ack - confirm
   the bot asks "anything else..." and actually responds to what you type
   next, instead of going silent.
4. Separately, trigger `stop` from any fallback node and confirm it does
   NOT ask "anything else" afterward - just the opt-out confirmation, full
   stop.

## Known limitations (updated)

- **The loop is unbounded** - a customer can keep chatting indefinitely
  through `main_question-fb-continue`. Given `intent_router.classify()` is
  free (no LLM call, no network), this is cheap to leave open-ended for
  now; if real usage shows customers getting stuck circling this loop
  without ever reaching a real resolution, the fix is to cap iterations
  (e.g. after N unresolved loops, force a hand-off message and stop) - not
  done here since there's no data yet suggesting it's needed.
- **Still doesn't route back into the qualification flow itself** - even
  inside the loop, a `change_location` reply shows fresh listings via
  `reply_text`, but a follow-up like "actually show me 2 BHK" just gets
  re-classified as `"none"` again (intent_router has no `change_configuration`
  intent) rather than actually updating the search. The loop guarantees
  the bot keeps LISTENING; it doesn't mean every follow-up gets fully
  understood - that's still bounded by `intent_router.py`'s five intents.

---

# CHANGELOG: v4 - change_location results were never delivered

## What was found

Live-tested v3 immediately: Yashh typed "Actually just show me something
  in malad" after hitting a fallback. `intent_router` correctly classified
this as `change_location` (Malad is a known locality), the backend
correctly ran a fresh search, but the bot only ever said "Sure - here's
what's available there:" - the actual property listings never appeared.
Two compounding bugs:

1. **None of the `main_webhook-fb-*` nodes (nor the v3 continuation
   webhook) captured `recommendations` or `count` as WATI response
   variables.** They only captured `intent`, `is_global`, `reply_text` -
   so even though the backend returned real listings in its JSON, WATI
   never had anywhere to put them.
2. **`main_message-fb-ack` only ever displays `{{reply_text}}`.** Even
   with `recommendations` captured, this node has no `{{recommendations}}`
   placeholder in its template at all.

The result: `change_location` intents fired from ANY fallback path
(all 10 original nodes, plus every loop iteration through
`main_webhook-fb-continue`) silently dropped the actual results - the one
outcome a customer most wants after specifying a new area.

## What was built - `Indihomes-main_v4_lead-safety-net.json`

Rather than patch `main_message-fb-ack` to conditionally show
recommendations (which risks the exact "unsubstituted `{{recommendations}}`
leaks as literal text" bug already documented above, for contacts who've
never had that attribute set), this reuses the EXISTING, already-correct
pattern `main_buttons-next`'s own loop uses for this exact situation
(`main_condition-intloc` -> `main_message-intshow` -> `main_question-sKKYv`):

```
... fb-* webhook ...
        |
main_condition-fb-stop  (unchanged - stop still checked first)
   false |
main_condition-fb-location   <- NEW: checks {{intent}} == "change_location"
   true |                              | false
main_message-fb-location-show          main_condition-fb-global (unchanged)
(shows reply_text + recommendations)
   |
main_question-sKKYv   <- joins the REAL property-picker flow
```

**All 11 fb-* / continue webhooks** (the original 10 plus
`main_webhook-fb-continue`) now also capture `recommendations` and `count`
as response variables, matching `main_webhook-interpret`'s own shape.

**`main_condition-fb-location` (new)** sits between the stop check and the
global/none check - `change_location` intents never reach
`main_condition-fb-global` at all now; they branch off earlier into a
dedicated path that actually delivers the search results.

**`main_message-fb-location-show` (new)** - same template as the existing
`main_message-intshow` (`{{reply_text}}` + `{{recommendations}}`), then
routes into `main_question-sKKYv` - the SAME property-picker node
`main_buttons-next`'s loop already uses. A customer who says "show me
Malad" from any fallback point now gets real listings AND can reply with
a number to see one in detail, same as the main flow.

**Also trimmed `main_message-fb-fallback`'s text** - dropped the second
sentence ("In the meantime, feel free to share anything else...") since
`main_question-fb-continue` asks the functionally identical question
immediately afterward; saying it twice in two consecutive bot messages
read as repetitive. Confirmed live: Yashh saw both messages back to back
and called it out directly.

## Testing

Manual only (graph-structure fix, no backend code touched):

1. Import `Indihomes-main_v4_lead-safety-net.json`.
2. Test each of the 2 new nodes (`main_condition-fb-location`,
   `main_message-fb-location-show`) once in Builder, plus re-test all 11
   fb-*/continue webhooks since their response-variable mappings changed
   (added recommendations/count) - the "must-test-once" binding rule
   applies again here.
3. Reproduce the exact failure: hit any fallback, then type a message
   naming a known locality (e.g. "show me something in Malad"). Confirm
   the bot now shows a real numbered listing, not just the intro line.
4. Confirm you can reply with a number afterward and get a real property
   detail back (proves the `main_question-sKKYv` join actually works).
5. Confirm the fallback message no longer repeats the "feel free to share
   anything else" line twice in a row.

## Phase 3 — Lead routing to salesperson (new)

**What changed:** `/save-lead` now also calls the NEW
`indihomes-lead-routing-service` (separate repo,
`C:\Users\admin\Desktop\indihomes-lead-routing-service`) right alongside
the existing `crm_service.push_lead()` call. That service resolves the
recommended project's salesperson in Cosmos and notifies them on WhatsApp
via an approved WATI template - this repo does NOT get Cosmos or
salesperson-WATI credentials; it only knows the routing service's URL and
a shared secret.

**New file:** `lead_routing_client.py` — same shape as `crm_service.py`
(`is_dry_run()`, `is_configured()`, never raises). `LEAD_ROUTING_DRY_RUN`
defaults `true`, same safety convention as `CRM_DRY_RUN`.

**New env vars** (see `.env`): `LEAD_ROUTING_URL`, `LEAD_ROUTING_SHARED_SECRET`,
`LEAD_ROUTING_DRY_RUN`. All blank/default until the routing service is
deployed and its URL/secret are filled in - until then this hook is a
silent no-op, same pattern as every other optional integration in this repo.

**Where it's called:** `_save_lead_locked()` in `app.py`, wrapped in its
own try/except (belt-and-suspenders on top of `route_lead()` already never
raising) so a routing-service failure can never affect what `/save-lead`
returns to WATI or whether the CRM push already succeeded.

**`/health` now reports** a `lead_routing` field: `NOT CONFIGURED`,
`configured, DRY-RUN`, or `configured, LIVE`.

See `indihomes-lead-routing-service/README.md` for the full Phase 3 design,
including the one open verification item (confirming the real Cosmos
`salesPerson`/`salesPersonNumber` field names before going live).

---

# CHANGELOG: multi-property selection ("1 & 2", production, Smriti transcript)

## The transcript

```
Bot: Which one would you like to see in detail? Reply with its number.
Smriti: 1 & 2
Bot: [shows only property #1 - Siddhivinayak]
Bot: Would you like one of our property advisors to help you explore these options further?
```

Smriti explicitly asked to see BOTH property #1 and #2. She only ever saw
#1 - her second request was silently dropped, with no error, no partial
acknowledgment, nothing. The bot then moved straight to the advisor
question as if her request had been fully answered.

## Root cause

`_parse_choice()`, the function `/property-detail` used to resolve a
numbered reply, is a single-match parser:

```python
def _parse_choice(choice: str, slot_count: int) -> Optional[int]:
    m = re.search(r"\d+", choice)   # finds the FIRST digit sequence only
    ...
```

`re.search(r"\d+", "1 & 2")` matches `"1"` and stops - `"2"` is never even
looked at. This isn't a parsing failure that fell through to a retry
message (which would at least have been visible); it's a SILENT partial
match that looks, from the customer's side, exactly like a fully successful
reply.

## The fix

A new function, `_parse_choices()` (plural), that finds EVERY valid number
in the reply via `re.finditer` instead of `re.search`, deduped, in
first-mentioned order, capped at `max_choices=3`:

```python
def _parse_choices(choice: str, slot_count: int, max_choices: int = 3) -> List[int]:
    picked: List[int] = []
    for m in re.finditer(r"\d+", choice):
        n = int(m.group())
        if 1 <= n <= slot_count and n not in picked:
            picked.append(n)
        if len(picked) >= max_choices:
            break
    return picked
```

**Ordering bug caught and fixed during implementation, before it ever
shipped:** the first version of this fix nested the new multi-select check
INSIDE `if idx is None:` (i.e. only tried after the OLD single-number
`_parse_choice` had already run). That's wrong - `_parse_choice("1 & 2", 3)`
itself returns `1` (a "successful" single match), so `idx` is never `None`
and the new branch would NEVER execute for exactly the case it was built to
fix. The fix had to check `_parse_choices` FIRST, then fall back to the
single-number/global-intent path only when it finds nothing. Worth
remembering as a general lesson: when replacing a "first match wins" parser
with a "find every match" one, the new parser has to run BEFORE the old one
gets a chance to silently "succeed" on a partial answer.

**Response shape, and why it needs no WATI changes:** for 2+ picks, every
property's `detail` is joined into ONE string (`"\n\n---\n\n"`-separated)
and returned as the SAME `detail` field the existing WATI message node
already prints via `{{detail}}` - so both properties show up with **zero
flow changes required**, the same "fix works without a WATI edit"
principle used throughout this project (see "Free-text handling" and
"Business hours gating" above for the same pattern). Per-index fields
(`name1`/`detail1`/`image1`/`code1`, `name2`/...) are ALSO included for a
future WATI update that shows each property as its own message/card.

**Known, documented limitation:** WATI can only render ONE inline image
per message today. `image_url` for a multi-select reply is only the FIRST
picked property's image - showing every picked property's own image needs
a future WATI flow update (e.g. a loop over the per-index `image1`/`image2`
fields, sending each as a separate Image message), not just this backend
change. This is a real, permanent gap in the current single-message
response shape, not a bug - flagging it here so it isn't rediscovered as a
surprise later.

## Testing

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
python -m unittest tests.test_intent_router -v
```

Two new test classes: `ParseChoicesTests` (direct, no-HTTP - single number,
`&`/`,`/`and` separators, first-mentioned-order preservation, dedup,
out-of-range dropping, the `max_choices` cap, empty/no-digits) and
`MultiPropertySelectionTests` (full HTTP reproduction of the Smriti
transcript via `/property-detail` - both properties present in `detail`,
the third NOT asked for correctly absent, per-index fields populated,
`image_url` is deliberately only the first pick's image, a plain single
`"1"` completely unaffected by this change, three-at-once, and confirms
multi-select resolves before ever reaching `intent_router.classify()`).

---

# Phase 3 fix — notification trigger moved from /save-lead to /search

**The bug:** the original Phase 3 wiring (see "Phase 3 — Lead routing to
salesperson" above) only fired `lead_routing_client.route_lead()` from
`/save-lead` - which only gets called when a lead reaches a TERMINAL
outcome (books a site visit, asks for an advisor, or is explicitly marked
not interested). The overwhelming majority of leads who see a shortlist of
properties never reach that point in a single session - meaning most
salesperson notifications were never firing at all. Phase 3's actual
purpose - "tell the salesperson someone is looking at their listing" - was
being gated behind an outcome most leads never produce.

**Why not just call `/save-lead` right after `/search`:**
1. `/save-lead` calls `conversation_tracker.close_conversation(phone)` -
   closing the conversation the moment results are SHOWN, before the
   customer has said anything else, would break the 2-hour re-engagement
   follow-up for every single search.
2. `/save-lead` calls `crm_service.push_lead()` - creating a CRM lead
   record for every search (including someone testing three different
   areas in one sitting) would flood the CRM with low-intent noise that
   isn't a real lead handoff.

**The fix:** new `lead_routing_client.notify_recommendations()`, a
separate function from `route_lead()`, called from `one_call_search()`
(`/search`) right after the shortlist is saved - fires ONE independent
best-effort POST per project code shown, with NO CRM push and NO
conversation close. `route_lead()` / `/save-lead` are unchanged and still
handle the terminal-outcome case exactly as before.

**Idempotency design (the part worth understanding, not just copying):**
each code's request uses its own key, `direct_website:search:{phone}:{code}`
- scoped to (phone, project_code), not the whole shortlist as one unit.
This means: showing the SAME property again in a refined/repeated search
does NOT re-notify that salesperson (already recorded as sent for that
phone+code pair); a DIFFERENT phone shown the SAME property DOES get its
own independent notification; a NEW code the phone hasn't seen before DOES
notify even if other codes in the same shortlist were already sent
earlier. All of this dedup logic lives entirely in the routing service's
own idempotency store (see `indihomes-lead-routing-service`'s
`app/repositories/routing_log.py`) - nothing new to track on this side.

**Accepted trade-off - no name at search time:** WATI typically hasn't
collected the customer's name by `/search` (`SearchRequest` gained an
optional `name` field for the rare case it has, but usually this will be
blank at this stage, and the WATI template shows "(no name)" for that
variable). This was weighed against firing later, at `/property-detail`
(which already has `name` on `PropertyDetailRequest`, since the customer
has engaged further by then) - firing at `/search` was chosen anyway, on
the product decision that speed-to-salesperson matters more than a
complete name field. If that decision changes, moving the
`notify_recommendations()` call from `one_call_search()` to
`property_detail()` is a small, contained change - the function itself
doesn't care which endpoint calls it.

**Also worth knowing:** this trigger point means a lead casually browsing
multiple unrelated areas can generate several salespeople getting pinged
for properties that never go anywhere. The per-(phone, code) idempotency
key caps this at one notification per property-per-phone ever, but does
not suppress notifying many DIFFERENT salespeople for a single browsing
session. Not addressed here - flagged for whoever owns the product call on
whether that's acceptable long-term.

Tested: `lead_routing_client.py`'s new `notify_recommendations()` and
refactored shared `_post()` helper were syntax-checked and functionally
exercised (dry-run payload shape per code, correct per-code idempotency
keys, no-phone/no-codes skip paths, `route_lead()` unchanged) before this
was considered done - see conversation history for the actual command
output, not just the code.

---

# CHANGELOG: "not these" reject_all gap + two WATI flows patched (Meta Ads + Phase 2 campaign flow)

## Bug fixed: `_REJECT_PHRASES` had a plural gap

Sonali replied "Not these..liberty garden locality" to a property
shortlist. Should have classified as `reject_all`; instead fell through to
the generic "reply 1-5" message. Cause: `_REJECT_PHRASES` had `"not this"`
but not `"not these"` - a real, one-line gap.

**Fix** in `intent_router.py`: added `"not these"` to `_REJECT_PHRASES`.

**Deliberately NOT changed:** "liberty garden locality" was never
recognised as a location either - Liberty Garden isn't in
`KNOWN_LOCALITIES`/`SPLIT_RULES` (it's a real Malad West sub-locality, not
one of the broad areas this whitelist covers). Whether to add it as an
alias is a PRODUCT/DATA decision, not a code bug - not changed without
that confirmation.

**Also observed, not fixed:** Sonali sent one more message after the
conversation reached its terminal "Not Right Now" closing message
(`main_buttons-wFpLC`'s branch) and got no reply. Same class of dead-end
the v3 continuation loop fixed for the `fb-*` nodes, just via a different
path (`main_buttons-wFpLC` has no default wiring or continuation loop of
its own). Flagged as a follow-up candidate, not fixed here.

## Two more WATI flows patched: Meta Ads flow (prod) + Phase 2's campaign flow

Both flows uploaded, patched programmatically (not hand-edited), and
verified after generation: every `InteractiveButtons` default path resolves
to a real node, every edge target exists, every Condition node's
true/false targets exist, and fan-in (multi-parent) nodes were enumerated
and confirmed to be only intended shared real targets.

### `Meta-Ads_flow__prod__updated.json`

Turned out to be a near-exact structural duplicate of Phase 1's own main
flow (identical node IDs) but **completely unpatched** - all 10
`InteractiveButtons` nodes had empty default paths, `main_webhook-HFQPC`
had no `intent`/`is_global` capture. A separate WATI flow (different lead
source), not the same flow re-exported.

Patched with the FINAL, already-debugged version of every fix documented
above - not the intermediate buggy states:

1. **`main_webhook-HFQPC`** - added `prop_intent`/`is_global` response
   variables (`{{ }}` syntax correct from the start - no Bug-1-style `@`
   mistake this time), plus `main_condition-propintent` looping
   `change_location` back to `main_question-sKKYv`. Body also now forwards
   full slot context from day one (better than Phase 1's original minimal
   body).
2. **`main_buttons-next`** keeps its OWN dedicated subgraph
   (`main_webhook-interpret` + condition/message chain, self-looping),
   mirroring Phase 1's actual live-tested structure exactly.
3. **The other 9 buttons nodes** each get a `main_webhook-fb-*` node with
   a distinct `flow_step`, funnelling into ONE shared chain:
   `main_condition-fb-stop` -> `-location` -> `-global` -> `ack`/`fallback`
   -> `main_question-fb-continue` -> loop. Final v2+v3+v4 design, not the
   intermediate dead-end/missing-recommendations states.
4. **`main_buttons-wFpLC` gained a new `interactiveButtonsUserInputVariable`**
   (`loan_followup_reply`) - had none set at all originally, so there was
   no variable for free text to land in. Purely additive.
5. **Used `POST /interpret-message` throughout, not `/lead-fallback`** -
   unlike Phase 1's history (which fell back to `/lead-fallback` only
   because later versions failed to import, an environmental issue, not a
   design choice), this flow is fresh, so it gets full context forwarding
   from the start.

### `phase2-v3_prod__updated.json`

Much smaller flow - only 2 `InteractiveButtons` nodes (`camp_buttons-confirm`,
`camp_buttons-next`). A useful discovery while patching: **`camp_webhook-slots`
and `camp_webhook-book` already point at PHASE 1's backend**
(`web-production-ea977.up.railway.app`), not Phase 2's own - this answers
the open question in Phase 2's own `claude.md` about how site-visit
booking actually works in that flow. Updated there too.

**A real design mistake caught and corrected before finalizing this file**:
the first draft tried to SHARE one condition chain between both button
nodes' default paths, forking only at the very end for the origin-specific
"no match" loop-back. Doesn't work - WATI condition nodes have no memory of
which node they were entered from, so a shared chain can't know, at its
final branch, whether to loop back to `camp_buttons-confirm` or
`camp_buttons-next`. **The fix**: each origin gets its OWN self-contained
5-condition chain, but every condition's TRUE branch still points at the
SAME real, pre-existing nodes (`camp_message-advisor`, `camp_webhook-slots`,
`camp_message-close`, `camp_message-detail`) since those don't care which
node the fallback came from - only the chain STRUCTURE is duplicated.
Verified programmatically: every multi-parent node in the final file is
one of these four real targets, never a new condition/webhook node.

Each of the 5 conditions per chain routes to the ACTUAL useful action, not
a generic acknowledgment: `stop` -> opt-out -> `camp_message-close`;
`talk_to_advisor` -> real `camp_message-advisor`; `site_visit` -> real
`camp_webhook-slots` (now confirmed to actually work, per the Phase-1-
backend discovery above); `not_interested` -> real `camp_message-close`;
`show_details` -> real `camp_message-detail` (re-displays already-cached
Contact Attributes, no extra backend round-trip - simpler than the
backend's own `show_details` handler).

**Known limitation, same as Phase 1's `intent_router.py` itself**: neither
chain resolves a LOCAL yes/no answer to `camp_buttons-confirm`'s own
question if typed as free text - "yes that's right" doesn't match any of
the 5 global intents, falls through to the generic fallback, loops back to
the SAME question. Not silently broken (re-asks correctly), just not
maximally clever - out of scope for a straight port of the global-intent
pattern.

## Verification performed before handing off both files

For each output file: parsed and re-serialized to confirm valid JSON;
every `InteractiveButtons` default confirmed non-empty and pointing at a
real node; every edge target confirmed to exist; every Condition node's
true/false targets confirmed to exist; fan-in nodes enumerated and
confirmed intended.

**Not verified, and can't be from the JSON alone**: visually confirm in
Builder, after import, that every new default-path connector actually
draws a visible line, and that `{{ }}` vs `@` syntax bound correctly on
every new Condition node - re-point through the picker if any show the
wrong prefix after import, per Bug 1's lesson earlier in this file. Given
the volume of new nodes in the Meta Ads flow especially (26 new nodes), a
visual pass through the whole canvas is worth the time before trusting
this live.

---

# TASK: Lead events - feeding indihomes-os's Lead Capture UI

## What this is

indihomes-os (the internal CRM/ops app - separate repo,
`indihomes-os-restructured` on this machine) grew a "Lead Capture" screen
with an AI Activity tick (did WhatsApp/voice actually reach this lead) and
a vertical "Lead Journey" checkpoint tracker. Both need real data from
this bot's conversations. This task wires that up on the sending side.

## What was built

### `os_events_client.py` (new)

Mirrors `lead_routing_client.py`'s exact shape - `is_configured()`,
`is_dry_run()` (default `true`, same safety convention), plain `urllib`,
never raises. One function, `emit(phone, checkpoint, payload=None,
source_ref="", idempotency_key="")`, posting to indihomes-os's
`POST /api/lead-events`. `channel` is always `"whatsapp"` from this repo -
there is no voice concept here (that's Sarvam, posting directly to
indihomes-os, not through this client).

**Not live yet, on purpose**: `OS_EVENTS_URL` isn't set, so every call is
currently a no-op (or, once you set it, a DRY-RUN log) - indihomes-os's
own `server.cjs` doesn't exist yet either (see that repo's
`backend/LEAD_EVENTS_INTEGRATION.md` for the full story), so there is
literally nothing to POST to right now. Wiring it in on this side ahead of
that being ready is deliberate - the moment indihomes-os's backend is
restored and `OS_EVENTS_URL`/`OS_EVENTS_DRY_RUN=false` are set here, every
checkpoint below starts flowing with zero further code changes.

### `app.py` - emit() calls added at five real checkpoints

| Checkpoint | Where | Notes |
|---|---|---|
| `requirements_shared` | `one_call_search()` | Fired regardless of match count - it's about what the customer told us, not the search outcome. |
| `options_shared` | `one_call_search()`, inside the `shortlist` branch | idempotency_key scoped to `(phone, resolved_location, count)` so a genuinely new search logs fresh, not deduped against an unrelated earlier shortlist. |
| `detail_shared` | `property_detail()`, both the multi-select and single-select success branches | Multi-select emits all picked codes in one event, matching the "1 & 2" fix's own combined-response shape. |
| `advisor_requested` | `advisor_request()` | Fires once, inside the lock, after the advisor email is sent. |
| `tagging_sent` | `_save_lead_locked()` | Fired regardless of whether the CRM push itself succeeded (crm_service already tracks that separately) - this event means "the conversation reached a terminal outcome," not "the CRM push worked." |

Also, as a bonus (not originally asked for, but cheap and consistent):
`opted_out` fires from `_run_global_intent`'s `stop` branch, right
alongside the existing `appointments_db.mark_opted_out` call.

### `followup_scheduler.py` + `conversation_tracker.py` - `no_reply` / `followup_sent`

**Design decision, revised from the original plan**: earlier design
notes for this feature assumed indihomes-os would need to synthesize
"no reply within 2h" itself via a polling sweep. That turned out to be
unnecessary - `followup_scheduler.py`'s `get_due_followups()` **already
computes exactly this** (see that function's own eligibility query). So
`no_reply` is emitted directly in `run_followup_sweep()`, right when a row
is confirmed due, before the actual WATI send is attempted (so it's
logged even if the send itself then fails); `followup_sent` is emitted
right after `conversation_tracker.mark_followup_sent()` succeeds.

**A real bug caught while wiring this**: the idempotency key for
`no_reply` needs to change across follow-up cycles for the same phone
(so a second, later occurrence isn't wrongly deduped against the first),
but `get_due_followups()`'s `SELECT` didn't return `followup_due_at` at
all - only `lead_phone`/`lead_name`. Using it in the idempotency key
would have silently produced a constant, near-useless key. Fixed by
adding `followup_due_at` to that `SELECT` (purely additive - the
function's contract and every existing caller are unaffected).

### `/health`

Now reports `os_events`: `NOT CONFIGURED` / `configured, DRY-RUN` /
`configured, LIVE` - same three-state convention as `lead_routing`.

## Required env vars (not in this repo's `.env` - no `.env.example` exists
## here to template from, so documenting directly)

```
OS_EVENTS_URL=                  # indihomes-os's base URL, e.g. https://<indihomes-os host>
OS_EVENTS_SHARED_SECRET=        # optional - sent as X-OS-Events-Secret if set
OS_EVENTS_DRY_RUN=true          # flip to false only once indihomes-os's POST /api/lead-events is confirmed reachable
OS_EVENTS_TIMEOUT=10            # seconds
```

## Known limitations

- **Not tested against a live indihomes-os** - that backend doesn't exist
  yet (see indihomes-os-restructured's own gap, documented in that repo's
  `structure.md` and `backend/LEAD_EVENTS_INTEGRATION.md`). `os_events_client.py`
  itself was fully tested in isolation (dry-run logging, not-configured
  no-op, real HTTP POST against a throwaway local server) before being
  wired into `app.py`.
- **No "lead_replied" / "template_sent" checkpoints from this repo** -
  this bot is reactive (WATI's own static flow sends the very first
  message and receives the customer's first reply; this backend only
  sees whichever webhook node fires after that), so this backend has no
  reliable signal for "the very first message was sent/replied to." Not
  fabricated - left as a gap for whichever part of the system does have
  that visibility (WATI's own delivery status, if ever exposed).
- **Phone format is passed through unchanged** (typically `91XXXXXXXXXX`,
  no leading `+`) - normalization to indihomes-os's bare-10-digit
  convention happens entirely on that repo's side
  (`lead-intake.cjs`'s `normalizePhone`), not here. See `os_events_client.py`'s
  module docstring for why guessing at that convention on this side would
  be worse than leaving it to the system that owns it.

---

# CHANGELOG: `@amenities` leaked as a literal Flow Variable, corrupting search ranking

## The evidence

User-reported, backed by real logs from two different phone numbers
(Pratyush, and a second Hitesh-adjacent session). Both showed this in the
`lead_routing_client` DRY-RUN log for `/search`:

```
"amenities": "@amenities",
```

A literal, unsubstituted WATI Flow Variable, sitting in what should have
been a real value (or a clean empty string).

## Diagnosis process worth remembering

First instinct was to dismiss this as unrelated - `notify_recommendations()`'s
caller in `app.py` never includes a `"recommendations"` key at all, so a
previous question about `{{recommendations}}` showing blank turned out to
be a red herring from this same log. That correctly-debunked theory almost
caused the REAL `@amenities` leak sitting three lines away in the same
payload to be missed too. Lesson: when a user pushes back with "look at
the conversation again," re-read the WHOLE evidence, not just re-confirm
the first theory - the same log can contain one red herring and one real
bug side by side.

## Root cause

`main_webhook-dcBeI` (the `/search` webhook, per `Indihomes_prof_fix_RENAMED.json`)
unconditionally sends `"amenities":"@amenities"` in its body, every single
time. But `@amenities` is only ever ASSIGNED a value when the customer
picks "Amenities" as their top priority - that's the one path that routes
to `main_question-jzbHS`, the only node that sets it. Every other priority
choice ("Near Possession", "A Reputed Builder" - which is what BOTH
affected transcripts took) never touches that variable at all THIS
session. When a WATI Flow Variable has never been assigned anything in
the current session - not even blank, genuinely untouched - WATI sends
the raw unsubstituted `@amenities` text instead of an empty string.

That literal string then landed in `app.py`'s `SearchRequest.amenities`
field completely unguarded: `_clean_incoming()` only ever defended against
`{{...}}`-style leaks (the CRITICAL section's long-known Contact Attribute
case), never `@variable`-style ones.

## Why this corrupted results without zeroing them out

`property_core.search()` treats amenities as a SOFT SCORING signal (sorts
best-amenity-match first), not a hard filter - which is why properties
still came back correctly in both transcripts (5 real matches, real
project codes, confirmed via `lead_routing_client`'s per-code DRY-RUN
calls). `"@amenities"` never matches any real amenity tag, so it silently
zeroed out the amenity-scoring boost on every affected search - a quiet
ranking-quality degradation on the MAJORITY of real searches (anyone who
didn't pick "Amenities" as their top priority), not a visible failure.
That's exactly why it went unnoticed until someone actually read a raw
log line closely.

## The fix

Extended `_clean_incoming()` (the single choke-point every inbound field
in this file already passes through) to guard against BOTH unsubstituted
placeholder syntaxes, not just `{{...}}`:

```python
def _clean_incoming(value: str) -> str:
    v = (value or "").strip()
    if v.startswith("{{") and v.endswith("}}"):
        return ""
    if re.fullmatch(r"@[A-Za-z_][A-Za-z0-9_]*", v):
        return ""
    return v
```

**Deliberately backend-side, not a WATI-flow patch.** Matches the same
philosophy already used for the burst-message fix: make the backend
robust to whatever WATI actually sends, rather than chasing every
individual flow-wiring quirk one node at a time. This one change protects
EVERY field that flows through `_clean_incoming()` in every endpoint -
not just `amenities` on `/search`, but any future field on any future
endpoint that might hit the same "variable never assigned this session"
condition.

**Matched narrowly on purpose**: only an EXACT whole-string match against
a bare `@identifier` shape is stripped (`re.fullmatch`, not `re.search` or
a `.startswith()` check). A real customer message that merely contains an
`@` - an email address, a stray `@` in free text - is never touched. Same
discipline as the pre-existing `{{...}}` guard right above it.

**Not fixed, and deliberately so**: the WATI-side root cause (this
specific webhook body always sending `@amenities` regardless of which
priority path was taken) is still there. The backend fix protects THIS
and every other field from ever leaking garbage into a search or a
database write again, but the flow itself could still be tightened (e.g.
only sending `amenities` in the webhook body when the amenities question
actually ran, or defaulting the flow-level Flow Variable to an empty
string). Not required given the backend fix already neutralizes the
symptom, but worth knowing this is a defense-in-depth fix, not a removal
of the underlying WATI quirk.

## Testing

```powershell
cd C:\Users\admin\Desktop\Indihomes-chatbot-V1
python -m unittest tests.test_intent_router -v
```

New `CleanIncomingAtVariableLeakTests` class: bare `@identifier` leaks
(`@amenities`, `@builder_pref`, `@possession_pref`, `@x`) all stripped to
`""`; leading/trailing whitespace still matches; a real message merely
CONTAINING an `@` (an email address, "call me @ 5pm") is left completely
untouched; the pre-existing `{{...}}` guard is unaffected; normal values
pass through unchanged; and an end-to-end `/search` call reproducing the
exact malformed body WATI sent live (`"amenities": "@amenities"`) asserts
`property_core.search()` is called with `amenities=""`, never the literal
garbage string.



# IndiHomes retired: switch to propOG's copy of the API (2026-12-11)

Branch `feat/indihomes-retirement`. **The runbook below is written, not run.** Nothing on the VM was changed.

IndiHomes' API (`api.indihomes.co.in`) and Cosmos DB are being shut down. propOG serves the same API, same paths and the same JSON, at `/compat/indihomes/api/v1`, and refuses any request without its Bearer token.

Code:
- `property_api.py` (project reads) and `crm_service.py` (`createLead`) send `Authorization: Bearer $INDIHOMES_API_KEY` when it is set (`property_api.api_headers()`), and exactly the old headers when it isn't. Tests: `tests/test_api_key_header.py`.
- `scripts/compare_indihomes_vs_propog.py --old ... --new ... --token ...` is read-only. Projects must be identical; `get-new-leads` is checked by shape only. Exit 1 on any project difference. Same file in Phase 2.

What changes for this bot:
- `createLead` now lands in propOG's Lead Capture (source WhatsApp Bot, merged on phone), not the IndiHomes CRM. `CRM_DRY_RUN` still decides whether anything is sent at all. Leave it at its production value.
- **A wrong token does not look like an outage**: `property_core` silently falls back to the frozen `properties.json` (74 projects) when the API fails. Step 4 checks for that explicitly.

## Runbook: cutover (on `indihomes-prod-az`)

Each step has its rollback. `OS_EVENTS_URL` stays as it is.

1. **Prerequisite:**
   - propOG's compat API is live (propOG `.context/indihomes-retired.md`, steps 1–3), and you have its `INDIHOMES_COMPAT_TOKEN`, here `$T`.
   - This branch is deployed the usual way (`git archive` + `scp`, unit tests on the VM, restart only after 60 s with no nginx traffic). With `INDIHOMES_API_KEY` unset it behaves exactly as before.
2. **Compare, while IndiHomes still answers.** From `/opt/indihomes-v1`:
   `.venv/bin/python scripts/compare_indihomes_vs_propog.py --old https://api.indihomes.co.in/api/v1 --new http://172.16.0.4:3001/compat/indihomes/api/v1 --token "$T"`
   It must end "All project checks identical." and exit 0. If not, stop here.
3. **Switch.**
   - Back up `/etc/indihomes/v1.env` with a timestamp.
   - Set:
     ```
     INDIHOMES_API_BASE=http://172.16.0.4:3001/compat/indihomes/api/v1
     INDIHOMES_API_KEY=<propOG INDIHOMES_COMPAT_TOKEN>
     ```
     (Public fallback if the private address is unreachable: `https://api.propog.co/compat/indihomes/api/v1`.)
   - Once the nginx log shows no request in the last 60 s: `sudo systemctl restart indihomes-v1`.
   *Rollback:* restore the backup and restart again after a quiet 60 s. This only works while IndiHomes is still up.
4. **Check it is really live, not the fallback:**
   `sudo bash -c 'set -a; . /etc/indihomes/v1.env; set +a; cd /opt/indihomes-v1 && .venv/bin/python -c "import property_core as p; p.load(force=True); print(p.data_source())"'`
   It must print `'source': 'live api'` with about 156 projects. `'properties.json (offline fallback)'` means the base URL or token is wrong: look for `[property_api] HTTP 401` in `journalctl -u indihomes-v1`, then fix or roll back.
   Also check `/v1/health` is unchanged, and that the next qualified WhatsApp lead appears in propOG's Lead Capture (if `CRM_DRY_RUN=false`).
5. **After IndiHomes is shut down** there is no rollback to it. propOG is the source.
