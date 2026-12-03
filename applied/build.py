"""Build /applied/: the jobs applied to in the last 7 days as an Excel sheet, locked with a password.

Reads job-harness's logs: full-time applications (logs/applied.jsonl, status submitted) and freelance proposals
(data/freelance/log.jsonl, status submitted). A full-time posting whose title says contract, freelance or part-time
counts as freelance. Each side is split by where the job is: Remote, India, Abroad (or Location not stated).
Writes an .xlsx (one sheet per section, plus All) and encrypts it, with the rows, into week.enc (AES-256-GCM, key
from PBKDF2-SHA256 of the password). Only week.enc goes in the repo; the page decrypts it in the browser.

Exported per posting: company, role, apply link, location, dates, form type, where it was found. Never the
logs' notes (they hold answers, salary and other personal details).

Run (needs openpyxl and cryptography, which uv fetches):
    uv run --no-project --with openpyxl --with cryptography python applied/build.py
Options: --root <job-harness checkout>, --days N or --since YYYY-MM-DD, --password "<new password>" (saved).
The password is kept outside the repo, in ~/.config/prathameshjadhav-site/applied-password.
publish.sh runs this once a day and pushes week.enc (launchd job com.pratham.applied-sheet).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import secrets
import string
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = Path.home() / "personal/prathamesh/job-harness"
PASSWORD_FILE = Path.home() / ".config/prathameshjadhav-site/applied-password"
ITERATIONS = 600_000

TYPES = ["Full-time", "Freelance"]
WHERE = ["Remote", "India", "Abroad", "Location not stated"]

# Form type from the apply link's host, for rows whose note does not say.
HOSTS = {
    "ashbyhq.com": "ashby", "greenhouse.io": "greenhouse", "lever.co": "lever", "workable.com": "workable",
    "myworkdayjobs.com": "workday", "recruitee.com": "recruitee", "teamtailor.com": "teamtailor",
    "pinpointhq.com": "pinpoint", "smartrecruiters.com": "smartrecruiters", "breezy.hr": "breezy",
    "personio.de": "personio", "personio.com": "personio", "dover.com": "dover", "bamboohr.com": "bamboohr",
}
# The prefix ends at ")." so a location with brackets, "United States (Remote)", stays whole.
NOTE = re.compile(r"applyrun \((.*?)\)(?:\.\s|\.?$)", re.S)
FREELANCE = re.compile(r"\b(contract|contractor|freelance|freelancer|part[- ]time)\b", re.I)
REMOTE = re.compile(r"\b(remote|anywhere|worldwide|distributed|work from home|wfh)\b", re.I)
INDIA = re.compile(
    r"\b(india|bengaluru|bangalore|pune|mumbai|hyderabad|chennai|delhi|gurgaon|gurugram|noida|kolkata|ahmedabad"
    r"|kochi|jaipur|indore|chandigarh|coimbatore|trivandrum|thiruvananthapuram|mysuru|mysore|nagpur)\b", re.I)


def where(location: str) -> str:
    if not location:
        return "Location not stated"
    if REMOTE.search(location):
        return "Remote"
    return "India" if INDIA.search(location) else "Abroad"


def from_note(note: str) -> dict:
    """Site, posted date, location and source from the 'applyrun (ashby; posted …; London; found via …)' prefix."""
    m = NOTE.search(note or "")
    if not m:
        return {}
    parts = [p.strip() for p in m.group(1).split(";") if p.strip()]
    out: dict = {"form": parts[0]} if parts and parts[0] != "generic" else {}
    for p in parts[1:]:
        if p.startswith("posted "):
            out["posted"] = p[len("posted "):]
        elif p.startswith("found via "):
            out["found_via"] = p[len("found via "):]
        elif "location" not in out:
            out["location"] = p
    return out


def form_from_url(url: str) -> str:
    host = urlsplit(url).hostname or ""
    for suffix, name in HOSTS.items():
        if host == suffix or host.endswith("." + suffix):
            return name
    return ""


def url_key(url: str) -> str:
    return (url or "").split("#")[0].rstrip("/")


def local(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def fulltime_rows(log: Path, since: date) -> list[dict]:
    lines = read_jsonl(log)
    # What earlier attempts on the same posting recorded (the submitted line does not always repeat it).
    known: dict[str, dict] = {}
    for r in lines:
        for k, v in from_note(r.get("note", "")).items():
            known.setdefault(url_key(r["url"]), {}).setdefault(k, v)
    rows, seen = [], set()
    for r in lines:
        key = url_key(r["url"])
        if r.get("status") != "submitted" or key in seen:
            continue
        when = local(r["ts"])
        if when.date() < since:
            continue
        seen.add(key)
        info = {**known.get(key, {}), **from_note(r.get("note", ""))}
        location = info.get("location", "")
        rows.append({
            "type": "Freelance" if FREELANCE.search(r["role"]) else "Full-time",
            "where": where(location),
            "company": r["company"], "role": r["role"], "url": r["url"], "location": location,
            "applied": when.date().isoformat(), "posted": info.get("posted", ""),
            "form": info.get("form") or form_from_url(r["url"]), "found_via": info.get("found_via", ""),
        })
    return rows


def title_from_url(url: str) -> str:
    """'…/jobs/Python-Web-Scraper-for-Sports-Odds_~01…' -> 'Python Web Scraper for Sports Odds'."""
    last = unquote(urlsplit(url).path.rstrip("/").split("/")[-1])
    return last.split("_~")[0].replace("-", " ").strip()


def freelance_rows(log: Path, since: date) -> list[dict]:
    rows, seen = [], set()
    for r in read_jsonl(log):
        key = url_key(r.get("url", ""))
        if r.get("kind") != "proposal" or r.get("status") != "submitted" or not key or key in seen:
            continue
        when = local(r["ts"])
        if when.date() < since:
            continue
        seen.add(key)
        title = r.get("title") or title_from_url(r["url"])
        platform = r.get("platform", "")
        company, _, role = title.partition(": ")
        if not role:
            company, role = platform.title(), title
        rows.append({
            "type": "Freelance", "where": "India" if INDIA.search(title) else "Remote",
            "company": company, "role": role, "url": r["url"], "location": "India" if INDIA.search(title) else "Remote",
            "applied": when.date().isoformat(), "posted": "", "form": platform, "found_via": platform,
        })
    return rows


COLUMNS = [  # key, header, width
    ("company", "Company", 24), ("role", "Role", 48), ("url", "Apply link", 50), ("location", "Location", 28),
    ("applied", "Applied on", 12), ("posted", "Posted", 12), ("form", "Form", 13), ("found_via", "Found via", 13),
]
ALL_COLUMNS = [("type", "Type", 11), ("where", "Where", 19)] + COLUMNS


def sections(rows: list[dict]) -> list[tuple[str, str, list[dict]]]:
    return [(t, w, [r for r in rows if r["type"] == t and r["where"] == w]) for t in TYPES for w in WHERE]


def add_sheet(wb: Workbook, name: str, columns: list, rows: list[dict]) -> None:
    ws = wb.create_sheet(name)
    ws.append([h for _, h, _ in columns])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    link_col = [k for k, _, _ in columns].index("url") + 1
    for r in rows:
        ws.append([date.fromisoformat(r[k]) if k in ("applied", "posted") and r[k] else r[k] for k, _, _ in columns])
        link = ws.cell(row=ws.max_row, column=link_col)
        link.hyperlink = r["url"]
        link.style = "Hyperlink"
    for i, (key, _, width) in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
        if key in ("applied", "posted"):
            for cell in ws[get_column_letter(i)][1:]:
                cell.number_format = "yyyy-mm-dd"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def to_xlsx(rows: list[dict], title: str) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for kind, place, part in sections(rows):
        if part:
            add_sheet(wb, f"{kind} - {place}"[:31], COLUMNS, part)
    if not any(r["type"] == "Freelance" for r in rows):
        ws = wb.create_sheet("Freelance")
        ws.append(["No freelance applications in these days."])
    add_sheet(wb, "All", ALL_COLUMNS, rows)
    wb.properties.title = title
    wb.properties.creator = ""
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def password(new: str | None) -> tuple[str, bool]:
    """The saved password, or a new one (given or generated) saved for next runs. Second value: newly set."""
    if new:
        pw = new
    elif PASSWORD_FILE.exists():
        return PASSWORD_FILE.read_text().strip(), False
    else:
        alphabet = string.ascii_lowercase + string.digits
        pw = "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))
    PASSWORD_FILE.parent.mkdir(parents=True, exist_ok=True)
    PASSWORD_FILE.write_text(pw + "\n")
    PASSWORD_FILE.chmod(0o600)
    return pw, True


def encrypt(payload: bytes, pw: str) -> dict:
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    key = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, ITERATIONS, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iterations": ITERATIONS, "salt": b64(salt), "iv": b64(iv),
            "data": b64(AESGCM(key).encrypt(iv, payload, None))}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="the job-harness checkout")
    ap.add_argument("--days", type=int, default=7, help="days to include, today counted (default 7)")
    ap.add_argument("--since", type=date.fromisoformat, help="first day to include (overrides --days)")
    ap.add_argument("--password", help="set a new password (saved for next runs)")
    args = ap.parse_args()

    today = datetime.now().astimezone().date()
    since = args.since or today - timedelta(days=args.days - 1)
    rows = fulltime_rows(args.root / "logs/applied.jsonl", since)
    rows += freelance_rows(args.root / "data/freelance/log.jsonl", since)
    order = {(t, w): i for i, (t, w, _) in enumerate(sections([]))}
    rows.sort(key=lambda r: (order[r["type"], r["where"]], r["applied"], r["company"].lower()))

    span = f"{since:%-d %b} – {today:%-d %b %Y}"
    title = f"Jobs Prathamesh applied to, {span}"
    filename = f"jobs-applied-{since.isoformat()}-to-{today.isoformat()}.xlsx"
    payload = {
        "title": title, "from": since.isoformat(), "to": today.isoformat(),
        "generated": datetime.now().astimezone().isoformat(timespec="minutes"),
        "types": TYPES, "where": WHERE,
        "filename": filename, "rows": rows, "xlsx": base64.b64encode(to_xlsx(rows, title)).decode(),
    }
    pw, fresh = password(args.password)
    out = HERE / "week.enc"
    out.write_text(json.dumps(encrypt(json.dumps(payload).encode(), pw)) + "\n")
    counts = ", ".join(f"{t} {w} {len(p)}" for t, w, p in sections(rows) if p)
    print(f"{len(rows)} applications, {span} ({counts}) -> {out}")
    print(f"password set to: {pw}" if fresh else "password unchanged", f"(kept in {PASSWORD_FILE})")


if __name__ == "__main__":
    main()
