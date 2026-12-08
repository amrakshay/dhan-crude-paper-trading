# Dhan Mirror — plan

Copy the operator's REAL NIFTY option fills into a paper portfolio, at the
same moment and the same lots, and measure how far paper lands from real.
Strategy key `nse-dhan-mirror`. Ships OFF.

Status: **built 2026-11-29 on `feature/dhan-mirror`, ships OFF.** D1 = A, D2 = A, label "Zen Credit Spread". See section 11 for what was verified and what was not.

---

## 1. What it is

1. A NIFTY option order fills in the operator's real Dhan account (web, app or
   API — the stream covers all three).
2. Dhan pushes an order update over the Live Order Update WebSocket.
3. If the strategy is ENABLED, the fill is journalled. If it is also ARMED, the
   same side, same contract, same lots is sent as a paper MARKET order into the
   mirror portfolio (₹2,00,000) and fills against our own book with our usual
   pessimistic rules.
4. The page pairs each real fill with its paper copy: his price, ours, the
   difference, the delay, charges, and P&L both ways.

The point is the MEASUREMENT. Paper does not copy his price; it earns its own.

## 2. His decisions (2026-11-29)

| # | Decision |
|---|---|
| 1 | Read access through the **Live Order Update WebSocket** (receive-only). Not polling. `/v2/orders` and `/v2/positions` are never allowlisted. |
| 2 | NIFTY index options only. |
| 3 | Executed trades only; pending / modified / cancelled ignored. |
| 4 | Paper fills on its own (market order, book, slippage); his price recorded beside it. |
| 5 | Mirror exits by lots; if he is flat and paper still holds, close at once. |
| 6 | App down → a late ENTRY is recorded missed, not copied; exits always caught up. |
| 7 | Positions held before the feature starts are ignored. |
| 8 | Portfolio "Zen Credit Spread", **₹2,00,000**; a refusal for funds is journalled and the comparison continues. |
| 9 | Strategy `nse-dhan-mirror`, enable + arm, ships OFF. |
| 10 | A page: per-trade comparison and totals. |
| 11 | Only Zen (Dhan Algos) trades NIFTY options in his account, so everything copied IS Zen. Label "Zen Credit Spread" on the page and portfolio; the key stays `nse-dhan-mirror` so a later algo is a second portfolio, not a rename. `AlgoId` / `AlgoOrdNo` are journalled so a Zen-only filter can be added if a manual trade ever appears. |

## 3. What Dhan's documentation says (read 2026-11-29, docs export of 2026-11-25)

**The stream.** `wss://api-order-update.dhan.co`, no path, token NOT in the URL.
The client sends ONE message after connecting:

    {"LoginReq": {"MsgCode": 42, "ClientId": "<id>", "Token": "<jwt>"}, "UserType": "SELF"}

and then only receives `{"Data": {...}, "Type": "order_alert"}`. No subscribe,
no ping messages are documented. Updates cover "all orders placed via your
account, irrespective of the platform".

Fields used: `OrderNo`, `ExchOrderNo`, `SecurityId`, `Symbol`, `TxnType` (B/S),
`Product` (I = intraday, M = margin, C = CNC …), `Status`, `Quantity`,
`TradedQty`, `RemainingQuantity`, `TradedPrice`, `AvgTradedPrice`, `LotSize`,
`OptType`, `StrikePrice`, `ExpiryDate`, `ExchOrderTime`, `LastUpdatedTime`.

**Not documented — must be handled defensively and verified live:**
- Status casing: the field table says `CANCELLED`, the sample says `Cancelled`.
  → normalise to upper case.
- A partial-fill status (`PART_TRADED` is in the annexure, not in this table).
  → never trust the status alone: copy on an INCREASE of `TradedQty` per
  `OrderNo`, whatever the status says.
- The `Segment` letter for F&O (equity is `E`).
  → do not use it. A message is ours only if `SecurityId` resolves in OUR
  instrument master to an active NIFTY `OPTIDX` row.
- Server reply to the login, heartbeats, idle timeout, connection limit.
  → treat silence as normal; reconnect with the feed client's backoff.
- Whether orders from before the connection are replayed. → assume not.

**Account endpoints, checked for safety:**

| URL | Methods documented | Verdict |
|---|---|---|
| `/v2/orders` | GET list, **POST place** | never |
| `/v2/positions` | GET, **DELETE = "Exit All Positions" at market** | never |
| `/v2/positions/convert` | POST | never |
| `/v2/trades` (exact) | **GET only** — "all trades for the current trading day" | see D1 |
| `/v2/trades/{order-id}`, `/v2/trades/{from}/{to}/{page}` | GET | not needed |

## 4. Decisions (settled 2026-11-29: A and A)

**D1 — Catching up after downtime.** The stream does not replay. A fill made
while this app is down (restart, laptop asleep, network) is invisible, so
decision 6 ("exits always caught up") cannot be kept from the stream alone:
he exits at 11:00 while we are down, and paper holds the position forever.

- **A (recommended).** Allowlist exactly `https://api.dhan.co/v2/trades`
  (GET-only, today's trades). Read it once each time the stream (re)connects,
  and diff against what the journal already saw. Entries found this way are
  journalled MISSED (decision 6); exits are copied at once. One request per
  reconnect, not a poll. Same containment as `/RenewToken`: one module, one
  URL, asserted.
- B. Stream only; a missed exit is detected only if he trades that contract
  again, and must be closed by hand from the page.

Limit either way: the trade book is TODAY only. A whole day of downtime with an
exit in it is still unrecoverable — it is reported, not guessed.

**D2 — Day one, and carry-forward positions.** No allowed endpoint shows his
open positions (that is `/v2/positions`, which is never allowed). So a SELL of a
contract the mirror has never seen him buy is ambiguous: a new short, or the
close of a position he held before mirroring began.

- **A (recommended).** Start the mirror when he is flat in NIFTY options. From
  then on the mirror keeps his position per contract itself, in the database,
  across restarts and across days, so carry-forward positions opened after the
  start are known. A sell with no known position is copied as a new short and
  flagged "no prior position seen" on the page.
- B. Never copy a sell with no known position (treat it as closing an old
  long). Wrong whenever he sells options to open.

## 5. Safety — the second account read

`CLAUDE.md` §1 changes, and says so in words, the way `/RenewToken` did.

- New module `src/market/services/dhan_order_update_client.py` is the ONLY file
  naming `wss://api-order-update.dhan.co` (and, under D1-A,
  `https://api.dhan.co/v2/trades`). Both exact strings are added to
  `ALLOWED_DHAN_URLS`; the pattern and the scanner are untouched.
- New tests in `test_no_real_orders.py`:
  - only that file names either URL;
  - the file calls `send` exactly once, and what it sends is a dict with the
    key `LoginReq` and nothing else;
  - the trade-book request is a GET (no `post`/`put`/`delete`/`request(` with a
    method in that file);
  - it never names `/orders`, `/positions`, `/killswitch` or any forbidden
    identifier (already enforced for `dhan_*` modules).
- The login message carries the token: never logged (`register_secret` on read,
  as the feed does), asserted in `test_no_secrets_in_logs.py`.
- Raw messages are stored only after stripping to the fields above; `ClientId`
  is not stored.

## 6. How it works

**Shape.** `src/mirror/` (routes, controllers, services, api_schemas, database).
`conf/strategies/nse-dhan-mirror.yaml`: `OPTIDX` NIFTY on `NSE_FNO` with the
SAME ingestion signature as `nse-options-trader` (shared rows are allowed),
`automation: {armed_by_default: false}`, rate card `nse-equity-options`,
margin `nse_span`. Hooks module with no policies.

**Two strategies now claim NIFTY options.** `submit_paper_order` already refuses
an ambiguous instrument with no `strategy_key`. Audit every caller that can
reach a NIFTY option (positions close, basket, risk desk, expiry) — closes
resolve from the position, the rest must pass their key. Tested.

**The stream task** `dhan-order-update`: runs only while the strategy is
ENABLED; reads the token live on each connect (it rotates daily); reconnect
with the feed client's jittered backoff; added to `TASK_DESCRIPTIONS` and
`expected_task_names`. A second upstream connection to Dhan per process
(feed + this); the 5-per-user limit is documented for the feed, not this socket.

**From a message to a paper order** (off the socket's read loop, own session):
1. Normalise; drop anything whose `SecurityId` is not an active NIFTY OPTIDX in
   our master.
2. Dedupe on `(OrderNo, TradedQty)`. A fill DELTA is `TradedQty` minus the last
   seen for that `OrderNo`; his price for the delta is derived from the change in
   `AvgTradedPrice` (or `TradedPrice` when it is the first fill).
3. Update his tracked position for the contract (persisted).
4. Decide: increase in the same direction = ENTRY; decrease = EXIT; through
   zero = exit then entry for the excess. Lots = delta / our lot size (an
   uneven number is journalled and not copied).
5. If armed: pin the contract onto the feed, wait (bounded, ~3 s) for a book,
   send `submit_paper_order(strategy_key="nse-dhan-mirror", portfolio_id=mirror,
   order_type="MARKET", product=INTRADAY|CARRYFORWARD from his Product,
   is_close_order=<exit>, reason="Copy of Dhan order …")`. An exit never sells
   more than paper holds.
6. Journal everything: his fill, our order, outcome (COPIED, PARTIAL, REFUSED
   with reason, MISSED, NOT_ARMED, IGNORED with reason).

**Latency.** To cut the pin-and-wait, while the mirror is enabled it keeps a
window of near-expiry NIFTY strikes around ATM pinned (both sides), so most
contracts already have a book when a fill arrives.

**Paper-only safety net.** If paper holds a position he no longer holds (per
his tracked position), close it — decision 5.

**Product.** His `I` → our INTRADAY (the risk desk squares off at 15:25 as Dhan
does), `M` → CARRYFORWARD. Anything else is journalled and not copied.

## 7. Tables (one migration, head `d502f42c787a`)

- `mirror_fills` — one row per real fill delta: Dhan order no, security id,
  side, quantity, his price, his exchange time, received at, product, outcome,
  reason, our order id. Append-only.
- `mirror_positions` — his tracked net per contract (updated; history is the
  fills table).
- `mirror_stream_state` — connected since, last message at, reconnects,
  last trade-book reconcile (if D1-A).

## 8. Page `/mirror`

- **Trades:** each real fill beside its copy: time, contract, side, lots, his
  price, paper price, slippage (₹ and %), delay (s), outcome.
- **Round trips:** real P&L vs paper P&L per closed trade, charges, the gap.
- **Totals:** cumulative real vs paper, average slippage, average delay,
  copy rate (copied / refused / missed).
- **Stream:** connected?, last message, reconnects, last reconcile (admin).

His real P&L here is computed from his fills with our rate card — labelled an
estimate; his actual Dhan contract note may differ.

## 9. Verification

- Unit: message parsing (both status casings, partial fills by `TradedQty`,
  duplicate messages, non-NIFTY ignored), the decision rules (entry, exit,
  flip, exit larger than paper holds), lots arithmetic, product mapping.
- Safety: the tests in §5.
- A fake stream server on localhost replaying recorded-shape messages through
  the real client, end to end into a paper order.
- **Live, before arming:** enable unarmed, he trades one NIFTY lot, and the
  journal must show the fill with the right contract, side, quantity and
  price. That run settles the undocumented points in §3. Arm only after it.

## 10. Not in scope

BANKNIFTY / other indices, futures, stock options, copying his price, copying
pending orders, backfilling a missed entry, reading his funds or positions.

## 11. As built (2026-11-29)

**Deviations from the plan above.**
- The ATM strike window is NOT pre-pinned. A contract not already on the feed
  is pinned when his fill arrives and the copy waits (bounded,
  `mirror.book_wait_seconds`, 4 s) for a book. Contracts paper already holds
  are always on the feed, so exits never wait. The delay this costs is what
  the page's Delay column measures; pre-pinning is the fix if it proves large.
- `mirror_stream_state` was not created: stream status is process-scoped and
  in memory (the page says so); the journal is the durable record.
- Order resolution: NIFTY options are now claimed by two strategies, so a
  portfolio that runs exactly one of them decides (`OrderService._resolve_strategy`
  case 4). The mirror always names its own key.
- On (re)connect the trade book is read even on the first connect of the day,
  so today's earlier fills become known: entries are journalled MISSED, exits
  copied or NOTHING_HELD. This makes his tracked position correct for
  contracts opened earlier TODAY; earlier days remain unknown (D2).

**Verified, 2026-11-29 (a Sunday), on a copy of the live database (port 24612):**
- The stream accepts the login with the live token and stays CONNECTED; Dhan
  sends NO reply to the login (0 messages) -- silence is the normal state.
- `GET /v2/trades` answers 200 with the live token (no trades on a Sunday).
- The page renders; enable without arm shows the stream connected.

**Not yet verified (needs a market day and a real Zen fill, unarmed first):**
- The shape of a real fill message: status casing, the partial-fill status,
  `Segment` letter, `Source`/`AlgoId` values for a Dhan Algos order.
- The trade book's top-level shape on a day with trades (list vs `{"data": [...]}`;
  both are handled).
- Whether Dhan drops an idle order-update socket after a long silence (the task
  reconnects with backoff and re-reads the trade book either way).
- Paper fill delay in practice.

## 12. What went wrong in week one, and the fix (2026-12-07)

Zen held a NIFTY 8 Dec put spread opened on 4 Dec, and the mirror showed
nothing. Three causes, all found on the live instance:

1. **Dhan keeps the order-update socket open after revoking its token.** The
   stream logged in at 30 Nov 12:16; the app's daily renewal rotated the token
   at 12:54, and the socket then stayed "connected" for a week delivering
   nothing (0 messages). Fix: the session ends itself the moment the configured
   token's fingerprint changes, and reconnects with the new one.
2. **The live instrument master had no NIFTY options at all** -- last refreshed
   23 Sep, before the Options Trader existed; nothing refreshes it on its own.
   Even a live stream would have dropped every Zen fill as "not ours", silently.
   Fix: every (re)connect checks for an active NIFTY option expiring within 7
   days and runs the ordinary master refresh if there is none; and a fill whose
   security id the master does not know, but whose Dhan name is a NIFTY
   option, is journalled IGNORED with the reason and alerted instead of
   vanishing.
3. **The catch-up only read TODAY's trade book**, so a fill on an earlier day
   during an outage was lost for good -- and with it his position, making his
   later exit look like two new trades (one a naked short). Fix, on his choice
   of the options offered: read Dhan's Trade History from the day the strategy
   was switched on (the STRATEGY toggle row's last write) on every reconnect.
   Late entries are journalled MISSED and not copied; exits are recognised.

Verified read-only against the live account before deploying: the history
returns ISO `exchangeTime` values ("2026-12-04T10:15:55"), `createTime` "NA",
`productType` "MARGIN", and 9 trades since 29 Nov including the open spread.

**Expiry (added the same day).** An option he holds to expiry is settled by
the exchange, not traded, so no fill ever takes it off his tracked book. The
stream now settles it after the margin card's `settle_after` on expiry day
(or any time after), at intrinsic value against the underlying's official
close -- the same lookup and formula the options risk desk uses to settle
PAPER -- and journals it EXPIRED with his realised P&L. No close published
yet means it waits and retries every minute, never guesses.


## 13. The stream is silent for Zen's orders; the trade book is polled (2026-12-08)

His 10:16 entries on 8 Dec reached the journal only at 11:20, through the
catch-up after the socket happened to drop -- so they were MISSED. After that
reconnect the socket showed CONNECTED while Zen closed the spread at
11:28:23-24, and again nothing arrived. Dhan's documentation says a SELF login
receives every order in the account "irrespective of the platform"; for orders
placed by Dhan Algos it demonstrably does not (or not on this account). A
standalone probe with the same login was accepted and also received nothing.

Fix: `MirrorStream.poll()` reads today's trade book every `mirror.poll_seconds`
(10) while the strategy's market is open, through the same engine with source
`TRADE_POLL`. The rule for an ENTRY found in the trade book is now FRESHNESS,
not where it was read: within `mirror.copy_window_seconds` (60) of his fill it
is copied; older is MISSED, as before. The engine's per-order de-duplication
means the poll and the stream can never copy one fill twice. Dhan counts
`/v2/trades` as an Order API (7,000/day); 10 s over a session is ~2,250.
Expected copy delay is now the poll interval plus the book wait, ~10-15 s,
against his sub-second -- the slippage figure will show what that costs.

The stream is kept and now logs every frame at INFO, so if Dhan ever does push
an order it will be visible.
