# Option Alerts app: plan

A small local web app for one person. It watches several indices with the same 17 SMMA / VWAP /
Supertrend rule, sends Telegram alerts, and is set up and watched from a browser page instead of
the command line.

**Status (31 Dec 2026):** mocks approved; engine (phase 2), server (phase 3) and page (phase 4) built and checked.
Not run in a live market yet. Next: phase 5, a real market day.
**Rule for every phase:** signals only. The app never places, changes or cancels an order.

## What stays the same

- The signal rule, the message format, 3-min candles, and the nearest expiry per index.
- `live_signals.py` and `standalone/nifty_option_alerts.py` are not touched. The app is a new folder.
- One computer, one user, own Dhan token and own Telegram bot.

## What Dhan offers per index (checked 31 Dec 2026)

Bars = 1-min bars received on 29 Dec for 6 option charts (ATM and ATM±3, call and put); 375 is a full day.

| Index | Nearest expiry | Strike step | Bars per chart | Volume per chart | Verdict |
|---|---|---|---|---|---|
| NIFTY | 5 Jan, weekly | 50 | 375 | 4.5 lakh to 3 crore | Good |
| SENSEX | 31 Dec, weekly | 100 | 375 | 23 lakh to 1.2 crore | Good |
| BANKNIFTY | 25 Jan, monthly | 100 | 373 to 375 | 1.1 to 4.5 lakh | Good |
| MIDCPNIFTY | 25 Jan, monthly | 25 | 0 to 367 | 0 to 88,000 | Thin |
| BANKEX | 31 Dec, monthly | 100 | 0 to 372 | 0 to 10,350 | Thin |
| FINNIFTY | 25 Jan, monthly | 50 | 0 | 0 | No trades |
| NIFTYNXT50 | 25 Jan, monthly | 100 | 0 | 0 | No trades |

**Only NIFTY, BANKNIFTY and SENSEX are supported for now.** VWAP needs real volume, so signals on the other
four would be mostly noise. This is one day's check, four weeks before most of the monthly expiries.

**Request load.** One index = 15 requests per candle (1 spot + 14 options), about 4.5 s at the current
pace of about 4 per second. All three take about 13 s of each 3-minute candle.

**Live prices.** Between candles, one extra request to Dhan returns the current price of every index and
strike on the page together (checked 31 Dec: 3 indices and 1 option in one answer, under 0.1 s). Asked about once a
second, it keeps the whole page moving. Live values only show what is forming; alerts are still decided on the
closed candle, exactly as today.

## Phases

### Phase 1: mocks (approved 31 Dec)
`mocks/index.html`, clickable, sample data only. Screens: first-time setup, Live, Alerts, Replay,
Settings, Activity. Each also has its trouble states (before market, token expired, stopped).
Second round (31 Dec): all three indices on one screen, prices moving every second, dark look.
Third round (31 Dec): bullish signals are green and bearish ones red; blue is only for buttons and menus.
Fourth round (31 Dec): a strike opens a 3-minute candle chart with volume, 17 SMMA and VWAP, and the current candle moving live.
Fifth round (31 Dec): each strike shows which of the 3 conditions it met: letters C (cross), B (break),
S (Supertrend), lit or grey. 1 of 3 is an outline, 2 of 3 a dark fill, 3 of 3 a solid colour. The count is for
one candle, except that Supertrend may turn positive up to 3 candles after a cross, which sends a second alert.
Supertrend alone never sends one. Alerts can be filtered by conditions met. In the Telegram message
"CONFIRMATIONS" (cross + break, so at most 2) becomes "CONDITIONS MET - n of 3", to match the page.
Sixth round (31 Dec), four additions he chose:
- Signal moment: when a closed candle gives a strike 3 of 3, its board lights up and a card names it for about
  7 seconds. Several strikes share one card. On other pages, over an open chart and on phones, only the card shows.
- Bull vs bear bar on each board: how many calls and puts have the 17 SMMA above VWAP now. A summary, not a signal.
- Day timeline along the bottom, one mark per candle and side, taller for more conditions. It replaces the
  legend, which moved to "How to read this".
- Since the alert: the option's move from its price at the alert (now, high, low). Lists show the strongest
  strike, nearest the spot if tied; opening an alert shows every strike. Not profit.
Seventh round (31 Dec): a Health page. One sentence on top says whether everything works; below it, live prices,
candle checks, Telegram, Dhan token, contract list and the app itself, then each index, the time taken per check
and errors and warnings
counted by source with a link to the error log, use of the Dhan API limits, and system details. A red dot appears on the Health tab when something is wrong. Tokens never appear on it.
Eighth round (31 Dec): an About page, with "Made by Akshay Rahatwal": what the app does, the three conditions, when alerts are sent, what it never
does, where data is kept, and the risks. Its claims are promises the app must keep, so phase 5 checks each one.
Ninth round (31 Dec): the chart popup has TradingView and Dhan buttons that open the same strike in a new tab.
- TradingView: `NSE:NIFTY270105C25350`, `NSE:BANKNIFTY270125P63000`, `BSE:BSX261231P82100` (SENSEX is BSX there),
  with `interval=3`. Checked: the option symbols exist, and NIFTY opened on 3-minute candles without signing in.
- Dhan: `charts.dhan.co/?symbol=NSED<id>:NIFTY 05 JAN 25350 CALL` (BSED for SENSEX), id and name from the contract
  list. Not documented by Dhan; the format is from their chart page's own code. It needs a Dhan login, and signing
  in loses the strike, so the first click may need repeating. The colon must stay a plain `:`; written as `%3A` it
  opens the wrong chart (found by Akshay, who gave the correct NIFTY link). Akshay confirmed BANKNIFTY and SENSEX open correctly when signed in (31 Dec).
**Done when:** you approve the mocks. Nothing below starts before that.

### Phase 2: engine for several indices (built 31 Dec)
Code in `option_alerts/`: `rule.py` (signal rule, message), `dhan.py`, `telegram.py`, `config.py`, `journal.py` (log and
counts), `live.py` (moving candle), `engine.py`. Tests: `.venv/bin/python -m pytest tests -q`.

Checked:
- NIFTY replays of 29 and 30 Dec equal the friend's script message for message. Only the index name on the first
  line and "CONDITIONS MET" differ, as decided.
- 29 and 30 Dec played candle by candle, seeing only bars that had passed, send exactly what the replay shows, for all three.
- About 0.3 s per chart, no request refused. Pace set to 0.27 s so no second holds more than 4 chart requests.

Found on the way:
- Just after midnight Dhan returns no bars for yesterday unless the range reaches today, so replays ask one day further.
- Dhan's day volume agrees with the sum of its 1-minute bars to within 0.04% (one NIFTY option, 30 Dec).
- After an outage only the newest candle is checked and sent, like the script; the missed ones are logged as an error.
- A new installation only knows contracts from its first day on, so replays of older days may use a later expiry; it says so.

Not checked yet: a live session, a real token renewal, a real Telegram message, Windows. All belong to phase 5.

- Split the script into `engine.py`: one worker that goes through the enabled indices each candle.
- Per-index table: spot id, exchange (NSE or BSE), strike step, expiry list. Steps read from Dhan's contract list.
- One shared pace for all Dhan requests. If one index fails, the others carry on.
- The index name goes into each message. De-duplication is per index, candle and side.
- Live prices once a second between candles, with the forming SMMA and VWAP for each strike. A failed or slow
  price request never delays the candle check. If prices stop, the page says how old they are.
- The candle in progress is built from those live prices, and its volume from Dhan's running day volume. When
  the candle closes it is replaced by Dhan's own 1-minute bars, which are what the alert uses. A price that
  came and went between two checks can be missing from a wick until then.
- Since the alert: every strike alerted today stays in the once-a-second price request after it leaves the board,
  so no extra requests. High and low come from those prices. After a restart or a gap, each alerted strike's
  1-minute bars are read once to fill in what was missed.
- **Dhan API limits** (Dhan's v2 documentation, checked 31 Dec): charts 5 a second and 1,00,000 a day; live prices
  1 a second, no daily limit. A full day with three indices uses about 5,600 chart requests. Live prices are asked
  every 1.1 s, not 1.0, to stay under the limit. The page shows what this app used. Dhan does not report use, so
  another program on the same account is not counted. "Refused for going too fast" counts Dhan's 429 answers.
- Errors and warnings are counted by source (charts, prices, Telegram, the app) from the log, and reset each day.
  A warning fixed itself; an error needed help or lost something. The log file is capped at 5 MB.
- Health facts are recorded as the engine works, with no extra Dhan requests: price age and reply time, time per
  check, charts read and missing candles per index, Telegram sends and failures, token expiry, contract list date,
  start time, and gaps from the computer sleeping. "Check everything now" makes one Dhan price request and one
  Telegram `getMe` call; it sends no message and never renews the token.
- The engine publishes a snapshot (spot, ladder, checks, log) that the UI reads.

**Done when:** NIFTY replays match today's script message for message, and BANKNIFTY and SENSEX replay correctly.

### Phase 3: Flask server (built 31 Dec)
Run with `.venv/bin/python app.py` (`--no-send` = nothing goes to Telegram). Code: `app.py`, `option_alerts/server.py`.
Checked: 53 tests, and the real app started on this computer with a real token in a temporary folder.

| Address | What it does |
|---|---|
| `GET /api/state`, `/api/chart`, `/api/alerts?day=` | Live page, chart popup, alerts of a day |
| `POST /api/watching` | Start or stop |
| `GET` and `POST /api/settings` | Read (last 4 characters only) and save indices, strikes, auto-renew |
| `POST /api/dhan-token`, `/api/telegram` | Checked with Dhan or Telegram first; a refused one is not saved |
| `POST /api/telegram/test` | Sends one real test message |
| `POST /api/replay`, `GET /api/replay`, `POST /api/replay/stop` | One replay at a time, with progress |
| `GET /api/health`, `/api/log`, `POST /api/check` | Health and Activity pages |

- Port 8421, or the next free one up to 8425. Starting it twice opens the running one, so no alert is sent twice.
- Strikes each side can differ per index, as in the mock: `strikes = NIFTY 3, BANKNIFTY 2, SENSEX 3`; a single number still works.
- Settings and tokens take effect at once, without a restart.
- Testing with Akshay's own token: set `auto_renew = no` first, or his main app loses its token.

- `app.py`: starts the engine in the background and serves the page and a small JSON API
  (state, start/stop, settings, test message, replay, alerts, log). The page asks for state every second.
- Listens on 127.0.0.1 only, and refuses requests coming from other websites.
- Tokens can be saved but are never sent back to the page; it sees only the last 4 characters and the expiry.
- Settings stay in `config.ini`, so an existing file from the script keeps working.

**Done when:** API tests pass, including one that no response or log line ever contains a token.

### Phase 4: the UI (built 31 Dec)

`web/index.html`, `web/style.css`, `web/app.js`, `web/icon.svg`: the approved mock with the made-up
market taken out. Plain files, no build step, nothing loaded from the internet.

- Reads `/api/state` every second; Health, Activity and a running replay refresh every second while open.
- All states of the mock work: first-time setup, before market, watching, token expired or refused, stopped.
  Added because the real app has them: closed, holiday, an index in trouble, live prices stopped, message not
  sent, test mode, and the app itself not answering (the page dims and reconnects by itself).
- `tests/demo.py` runs the page on a made-up market, with a switch for every state. Nothing leaves the computer.

Engine changes the page needed:
- how each alert ended is saved after the close, so "since the alert" also works for older days and in Replay;
- opened after the close, the app shows the finished day (45 charts, once) and sends nothing;
- opened before the market, the strikes show within a few seconds.
- the day change is measured from the official close (`/v2/charts/historical`, read only): NSE closes at the
  average of the last 30 minutes. Found on the first live day; the last price was 70 points off for NIFTY.

Checked: every state above on the demo market; no scroll at 1280x720 and 1100x600 on Live, Settings, Health
and About, also with 5 strikes; no sideways scroll on a phone; text from outside is shown as text, never run.
On real Dhan data (night, Telegram off): setup, before market, Health and a replay of 30 Dec.

Not checked: a live market, a real Telegram message, a real token renewal, Windows, browsers other than Chromium.

### Phase 5: real-world testing
A full market session with three indices, plus: token expiring, internet dropping, computer sleeping,
restart during market hours, a holiday. Alerts compared with a replay of the same day.
**Done when:** the live alerts and the replay agree. Windows is checked on your friend's computer.

### Phase 6: handing it over
`start.bat` (Windows) and `start.command` (Mac) that install what is needed and open the page, a short
README, and one zip file.

## Decisions (31 Dec 2026)

1. **Indices:** NIFTY, BANKNIFTY and SENSEX, all on by default. Each can be switched off.
2. **Telegram:** one group for all, with the index name on the first line of each message.
3. **Rule settings:** only the number of strikes each side of ATM (1 to 5, default 3) can be changed.
   SMMA 17, Supertrend 10,3 and 3-minute candles are fixed.
4. **Starting:** watching starts by itself when the app opens, once setup is complete.

## Left out on purpose
Orders of any kind, logins and several users, use from another computer or phone, profit tracking, MCX,
and the indices MIDCPNIFTY, BANKEX, FINNIFTY and NIFTYNXT50.
