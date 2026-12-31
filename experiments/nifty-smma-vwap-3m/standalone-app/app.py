"""Option Alerts. Run this file; the page opens in the browser. Signals only, never an order.

  python app.py                 start, and open the page
  python app.py --no-browser    start without opening the page
  python app.py --no-send       everything works, but nothing goes to Telegram
"""
import argparse
import json
import socket
import sys
import threading
import urllib.request
import webbrowser
from pathlib import Path

try:
    from waitress import create_server

    from option_alerts.computer import steady_window
    from option_alerts.engine import Engine
    from option_alerts.server import create_app
except ImportError as e:
    sys.exit(f"Missing package '{e.name}'. Run:  python -m pip install -r requirements.txt")

HOME = Path(__file__).resolve().parent
PORTS = range(8421, 8426)


def is_ours(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            return json.load(r).get("app") == "option-alerts"
    except (OSError, ValueError, AttributeError):
        return False


def busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)                    # Windows waits the full time on a free port
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    ap = argparse.ArgumentParser(description="Option Alerts (signals only, no orders)")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-send", action="store_true", help="do not send anything to Telegram")
    ap.add_argument("--home", type=Path, default=HOME, help=argparse.SUPPRESS)      # for tests
    a = ap.parse_args()
    steady_window()
    used = [p for p in PORTS if busy(p)]
    for p in used:
        if is_ours(p):                       # a second copy would send every alert twice
            print(f"Option Alerts is already running: http://127.0.0.1:{p}")
            if not a.no_browser:
                webbrowser.open(f"http://127.0.0.1:{p}")
            return
    port = next((p for p in PORTS if p not in used), None)
    if port is None:
        sys.exit(f"Ports {PORTS[0]} to {PORTS[-1]} are all in use by other programs.")
    engine = Engine(a.home, echo=True, send=not a.no_send)
    server = create_server(create_app(engine, port), host="127.0.0.1", port=port, threads=8, ident=None)
    engine.start()
    url = f"http://127.0.0.1:{port}"
    print(f"\nOption Alerts is running: {url}\nKeep this window open (you can minimise it). Closing it stops the alerts.\n", flush=True)
    if not a.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    print("Stopped. No more alerts until you start it again.")


if __name__ == "__main__":
    main()
