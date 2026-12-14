# PetPooja Integration Setup

This uses PetPooja's **dedicated Dine-In Orders API** ("Generic Dine-in API —
New Flow"), confirmed directly with PetPooja's integration contact
(Ajaysinh Solanki) for this project's exact use case — not the generic
"PetpoojaOnlineOrdering APIs V2.1.0" family, which was tried first and ruled
out (see "Why Dine-In, not the generic API" below). Integration is
**webhook-driven in both directions**, not request/pull-based:

| Direction | What happens |
|---|---|
| Menu | PetPooja → us. PetPooja calls `POST /petpooja/push-menu` on our server whenever the restaurant's menu changes in their system. (The old pull-based "Fetch Menu" API is deprecated.) |
| KOT push | Us → PetPooja. We call `save_order` after each ordering round (KOT) is created locally — every KOT for the same table shares one `parent_order_id` so PetPooja compiles them into a single final bill. |
| Order/table status | PetPooja → us. We pass a `callback_url` in every `save_order` call; PetPooja posts to `callback_url + "/add"`, `/confirm`, `/reject`, `/cancel`, `/edit`, `/bill`, `/close` as the order/table's state changes. There is **no polling/"get status" endpoint**. |

## Why Dine-In, not the generic API
Two problems with the generic V2.1.0 API, both confirmed in writing by
PetPooja, ruled it out for this restaurant's flow:
1. Each `save_order` call is billed as a **separate bill** — no way to
   compile a table's multiple ordering rounds into one final bill.
2. It has **no settlement/"bill paid" signal** at all — only kitchen-progress
   states (`-1 Cancelled, 1/2/3 Accepted, 4 Dispatched, 5 Food Ready, 10 Delivered`).

The Dine-In API solves both: KOTs sharing a `parent_order_id` are compiled
into one bill, and PetPooja confirmed the **`/close` callback fires even
when the manager settles a bill entirely manually in POS**, with no
`request_bill`/`bill_settlement` call needed from us. That's our real
"clear the table" signal — we never poll and never call those two APIs.

## What's built
- `petpooja_client.py` — HTTP client for the Dine-In `save_order` endpoint
  (`save_kot()`), built against the confirmed PDF spec.
- `menu_sync.py` — normalizes the payload PetPooja pushes to
  `/petpooja/push-menu` into our app's internal menu format.
- `category_map.json` — maps PetPooja's raw `category_id`s to our existing
  UI category keys (`veg_soups`, `veg_starters`, etc.).
- `/petpooja/push-menu` — inbound webhook PetPooja calls on menu changes;
  caches items in the `petpooja_items` PostgreSQL table.
- `/petpooja/callback/{add,confirm,reject,cancel,edit,bill,close}` — inbound
  webhooks PetPooja calls as a table's KOTs/bill change state, matched back
  to our rows via `petpooja_order_id`/`parent_order_id`/`table_no`.
- `/admin/menu-status` — read-only report of the last menu push received and
  which PetPooja category ids still need mapping.
- `/admin/settle-table` — manual safety-net for staff to force-clear a table
  if a `/close` callback is ever missed/delayed; `/close` is the primary
  mechanism now, not the only one.
- Until PetPooja pushes a menu, the app keeps using the original hardcoded
  menu (`FALLBACK_MENU` in `app.py`) — nothing breaks locally without
  credentials.

## Known placeholders (confirm with PetPooja before go-live)
- ~~Exact auth mechanism for `save_order`~~ — **CONFIRMED Dec 2026** against
  the real sandbox: `save_order` succeeded both with no auth fields at all
  and with `app-key`/`app-secret`/`access-token` headers — `outlet_id` alone
  identifies the restaurant. We keep sending the headers as a safe default.
  The separate `thirdparty_fetch_dinein_menu` endpoint confirmed it needs
  these same 3 fields **in the JSON body** (plus `restID`), not headers.
- ~~Who generates `parent_order_id`~~ — **CONFIRMED**: it's a **third-party
  (our) generated id** representing the whole dine-in session, not something
  PetPooja returns to reuse. We generate one UUID-based id per table session
  (`push_kot_to_petpooja()` in `app.py`) the first time a table places an
  order, store it in `tables.parent_order_id`, and resend the same value on
  every later KOT for that table until `/close` clears it.
- Exact callback payload field names — `_callback_value()` in `app.py`
  defensively tries a couple of common key variants per field; update once
  real sandbox callbacks are seen (we've only confirmed `save_order`'s own
  response shape so far, not the callback payloads — those require the POS
  terminal to be paired, see "Sandbox POS pairing" below).
- Per-item `id` in `kot_items` — needs PetPooja's real item ids mapped to
  our menu, same idea as `category_map.json` for menu categories. The
  sandbox's `thirdparty_fetch_dinein_menu` endpoint returned areas/tables
  but no actual item catalog for our demo outlet yet — likely populated
  once a real menu is pushed via `/petpooja/push-menu`.
- Whether the restaurant's PetPooja POS terminal is Windows-based (PetPooja
  stated this as a requirement for Dine-In APIs) — confirm before relying
  on this flow in production.

## Sandbox POS pairing (required before orders actually register)
A live `save_order` test call against the sandbox returns `success: true`
but `order_id: null` — this is expected until the sandbox POS terminal is
paired to our outlet. Per PetPooja's setup email:
1. Install the PetPooja PoS app from the link they sent
   (`Petpooja Setup 128.0.1.exe`), log in with the given username/password.
2. A pairing code appears on screen — send that code back to Ajaysinh so
   PetPooja can map it to outlet `r7fxtukghi` / RID 336224.
3. Only after pairing will `save_order` return a real `order_id`, and will
   the `/add`, `/confirm`, `/bill`, `/close`, etc. callbacks actually fire —
   test those against our callback routes only after this step.

## Environment variables to set
```
PETPOOJA_APP_KEY=
PETPOOJA_APP_SECRET=
PETPOOJA_ACCESS_TOKEN=
PETPOOJA_REST_ID=
PETPOOJA_OUTLET_ID=
PETPOOJA_PLATFORM_ID=
PETPOOJA_PLATFORM_NAME=Bobby Da Dhaba QR Ordering

# Public HTTPS URL of this app once deployed (Azure/Render) — required so
# the callback_url we send PetPooja is reachable from the internet. PetPooja
# appends /add, /confirm, /reject, /cancel, /edit, /bill, /close to this.
PUBLIC_BASE_URL=https://your-app.azurewebsites.net

# Sandbox: https://ordgendineincb.petpooja.com/save_order (default below).
# Only override once PetPooja shares a different production URL.
# PETPOOJA_SAVE_ORDER_URL=
```

## How menu sync works now (inbound-only)
1. Set the environment variables above and deploy with a real `PUBLIC_BASE_URL`.
2. Give PetPooja's integrations team your `/petpooja/push-menu` URL so they
   can configure it as your restaurant's Push Menu webhook target.
3. Whenever the manager edits the menu in PetPooja, it gets pushed to us
   automatically — no manual trigger needed.
4. Check `/admin/menu-status?token=YOUR_ADMIN_TOKEN` to see which PetPooja
   category ids have been seen and which still need mapping.
5. Open `category_map.json` and add each relevant PetPooja `category_id`
   under the matching `our_category_key` (e.g. `"veg_starters": ["10", "11"]`).
   The next menu push will pick up the mapping automatically.

## KOT push & callback webhooks
- `/placeorder` builds a Dine-In `save_order` payload
  (`build_dinein_kot_payload()` in `app.py`) and calls
  `petpooja_client.save_kot()` via `push_kot_to_petpooja()`.
- Only dine-in tables are pushed — takeaway orders (`TK...` tokens) are
  recorded locally with `push_status = PENDING` and NOT pushed; takeaway
  needs separate confirmation from PetPooja before wiring it up.
- The first KOT for a table stores PetPooja's returned `order_id` as that
  table's `parent_order_id`; every later KOT for the same table re-sends it
  so PetPooja compiles all rounds into one bill.
- Every KOT records `push_status` (`PENDING`/`SENT`/`FAILED`/`CANCELLED`),
  `petpooja_order_id`, and `kitchen_status` (`ACCEPTED`/`REJECTED`/`CANCELLED`)
  so failures are visible instead of silent.
- `/petpooja/callback/close` is what actually clears a table locally
  (`settle_and_clear_table()`), matched via the `table_no` in the payload.
- Manual test without live PetPooja:
  `curl -X POST <app>/petpooja/callback/close -H "Content-Type: application/json" -d "{\"table_no\":\"1\"}"`

## Admin routes are token-protected
`/admin/settle-table` and `/admin/menu-status` require an `ADMIN_TOKEN` env
var to be set. Pass it as `?token=...` or an `X-Admin-Token` header. **With
no `ADMIN_TOKEN` configured, both routes return 503 (blocked)** rather than
being left open — set a real token before deploying.

## Production checklist (before deploying)
- [ ] `SECRET_KEY` — set to a real random value (`python -c "import secrets; print(secrets.token_hex(32))"`)
- [ ] `FLASK_DEBUG=0` — never leave debug mode on in production
- [ ] `ADMIN_TOKEN` — set to a real random value, keep it secret
- [ ] `PUBLIC_BASE_URL` — real public HTTPS URL, so PetPooja's callbacks can reach you
- [ ] `DATABASE_URL` — points at a real PostgreSQL instance (e.g. Azure
  Database for PostgreSQL), not a local/throwaway database
- [ ] Real PetPooja credentials (`PETPOOJA_APP_KEY/SECRET/ACCESS_TOKEN/REST_ID/OUTLET_ID`)
- [ ] Give PetPooja your `/petpooja/push-menu` URL and confirm each
      `/petpooja/callback/*` route is being hit correctly in their sandbox
      before going live
- [ ] Confirm the restaurant's POS terminal is Windows-based (PetPooja's
      stated requirement for Dine-In APIs)

## Testing without live credentials
`test_menu_sync.py` verifies the normalize → category-map → build-menu
pipeline against a sample PetPooja-shaped payload. Run: `python test_menu_sync.py`
