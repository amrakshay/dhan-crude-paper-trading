"""Builds dist/option-alerts.zip: the start file, the guide with its pictures inside, and the app. Nothing else."""
import base64
import re
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = ROOT / "dist" / "option-alerts.zip"
START = "Start Option Alerts.bat"


def picture(m):
    return 'src="data:image/png;base64,' + base64.b64encode((ROOT / m[1]).read_bytes()).decode() + '"'


def main():
    guide = re.sub(r'src="(handover/pictures/[\w-]+\.png)"', picture, (ROOT / "Guide.html").read_text(encoding="utf-8"))
    start = (ROOT / START).read_bytes()
    assert start.count(b"\n") == start.count(b"\r\n"), "the start file needs Windows line ends"
    app = [ROOT / "app.py", ROOT / "requirements.txt", *sorted((ROOT / "option_alerts").glob("*.py")),
           *sorted(p for p in (ROOT / "web").iterdir() if p.suffix in (".html", ".css", ".js", ".svg"))]
    OUT.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"Option Alerts/{START}", start)
        z.writestr("Option Alerts/Guide.html", guide)
        for p in app:
            z.write(p, f"Option Alerts/app/{p.relative_to(ROOT).as_posix()}")
    print(f"{OUT}  {OUT.stat().st_size / 1024:.0f} KB, {len(app) + 2} files")


if __name__ == "__main__":
    main()
