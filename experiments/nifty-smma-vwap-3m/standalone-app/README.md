# Option Alerts

Watches NIFTY, BANKNIFTY and SENSEX option charts on 3-minute candles and sends a Telegram message on a
17 SMMA / VWAP / Supertrend signal. Runs on your own computer, with your own Dhan and Telegram accounts.

**Signals only, not advice.** It never places an order. The full rule lost about ₹12,500 when tested on 2026
NIFTY data.

## Windows

1. Double-click **Start Option Alerts** in this folder. The first time, it installs what it needs.
2. Follow the three setup steps in the browser.

**Guide.html** in this folder has every step with pictures. Double-click it to read it.

## Mac or Linux

    python3 -m venv .venv
    .venv/bin/python -m pip install -r requirements.txt
    .venv/bin/python app.py

## For developers

- Tests: `python -m pytest tests` (also needs `pytest`). Made-up market: `python tests/demo.py`.
- `python handover/make_zip.py` builds one zip with the start file, the guide and the app.
