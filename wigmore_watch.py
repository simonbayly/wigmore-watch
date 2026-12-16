#!/usr/bin/env python3
"""Wigmore Hall returns watcher.

Polls Wigmore Hall's own availability endpoint (the one its concert pages use)
and pushes a phone notification when a concert that was SOLD OUT gets seats
back (returns or released holds).

Standard library only. Configure with environment variables:

  NTFY_TOPIC     ntfy.sh topic to push to (required to send alerts; pick a
                 long random name, it acts as the password)
  NTFY_SERVER    default https://ntfy.sh
  WATCH          optional, comma-separated words; only concerts whose title
                 contains one of them (case-insensitive) are watched.
                 Empty = watch every sold-out concert.
  MAX_PAGES      listing pages to scan for concerts (12 per page), default 40
  LISTING_EVERY  minutes between full listing rescans, default 180
  STATE_FILE     default ./wigmore_state.json
  LOOP_MINUTES   keep running and re-check for this many minutes (default 0 =
                 check once and exit)
  INTERVAL       seconds between checks when looping, default 120
  NOTIFY_START   if "1", also send a test notification listing what is
                 currently sold out (handy for checking the phone setup)
"""
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://www.wigmore-hall.org.uk"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")

STATE_FILE = os.environ.get("STATE_FILE", "wigmore_state.json")
MAX_PAGES = int(os.environ.get("MAX_PAGES", "40"))
LISTING_EVERY = int(os.environ.get("LISTING_EVERY", "180")) * 60
WATCH = [w.strip().lower() for w in os.environ.get("WATCH", "").split(",") if w.strip()]
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def fetch(path, data=None, accept="text/html"):
    headers = {"User-Agent": UA, "Accept": accept, "Accept-Language": "en-GB,en;q=0.9"}
    if data is not None:
        data = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers)
    with opener.open(req, timeout=30) as r:
        return r.read().decode("utf-8")


def now():
    return datetime.now(timezone.utc)


def parse_dt(s):
    return datetime.fromisoformat(s) if s else None


def scan_listings():
    """Walk the What's On listing via the JSON feed its infinite scroll uses."""
    events, page, total = {}, 1, 1
    while page <= min(total, MAX_PAGES):
        data = json.loads(fetch(f"/api/v1/listings/whats-on?page={page}",
                                accept="application/json"))
        total = data.get("totalPages") or 0
        for item in data.get("items") or []:
            n = item.get("node") or {}
            if n.get("tessituraId") and n.get("url"):
                events[n["tessituraId"]] = {
                    "title": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ",
                                    n.get("titleOverrideText") or n.get("title") or "")
                                    ).replace(" ;", ";").strip(),
                    "url": BASE + n["url"], "date": n.get("date", "")}
        page += 1
        time.sleep(1)  # be gentle
    return events


def sales_info(ids):
    fetch("/api/v1/sessions", accept="application/json")  # anonymous session cookie
    out = {}
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        data = json.loads(fetch("/api/v1/performances/sales-information",
                                {"performanceIds": chunk}, accept="application/json"))
        for row in data:
            out[str(row["performanceId"])] = row
    return out


def notify(title, body, click=None, priority="high", tags="tickets"):
    if not NTFY_TOPIC:
        print(f"[no NTFY_TOPIC] {title}: {body}")
        return
    headers = {"Title": title.encode("utf-8"), "Priority": priority, "Tags": tags}
    if click:
        headers["Click"] = click
        headers["Actions"] = f"view, Book now, {click}"
    req = urllib.request.Request(f"{NTFY_SERVER}/{urllib.parse.quote(NTFY_TOPIC)}",
                                 data=body.encode("utf-8"), headers=headers, method="POST")
    urllib.request.urlopen(req, timeout=20).read()


def watched(ev):
    return not WATCH or any(w in ev["title"].lower() for w in WATCH)


def fmt_when(ev):
    d = parse_dt(ev["date"])
    return d.strftime("%a %d %b, %H:%M") if d else ev["date"]


def main():
    state = {"events": {}, "status": {}, "listed_at": 0}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    first_run = not state["status"]

    if time.time() - state.get("listed_at", 0) > LISTING_EVERY or not state["events"]:
        state["events"].update(scan_listings())
        state["listed_at"] = time.time()

    # drop past concerts
    cutoff = now()
    state["events"] = {k: v for k, v in state["events"].items()
                       if (parse_dt(v["date"]) or cutoff) >= cutoff}
    ids = list(state["events"])
    info = sales_info(ids) if ids else {}

    alerts, sold_out_now = [], []
    for tid, row in info.items():
        ev = state["events"].get(tid)
        if not ev or not watched(ev):
            continue
        seats = int(row.get("totalAvailableSeatsForConstituent") or 0)
        start, end = parse_dt(row.get("mosStartDate")), parse_dt(row.get("mosEndDate"))
        # Bookable by the public right now (on general sale, not cancelled, not closed)
        bookable = (row.get("performanceStatus") != 4 and not row.get("hiddenButton")
                    and start is not None and start <= now()
                    and (end is None or end > now()))
        sold = row.get("isSoldOut") is True  # absent = not on sale yet, so not "sold out"
        prev = state["status"].get(tid) or {}
        if sold and bookable:
            sold_out_now.append(ev)
        if prev.get("sold") and not sold and seats > 0 and bookable:
            alerts.append((ev, seats))
        elif prev.get("sold") and not sold and not bookable:
            sold = True  # sold out in priority booking: keep watching until it's bookable
        state["status"][tid] = {"sold": sold, "seats": seats, "checked": now().isoformat()}

    for ev, seats in alerts:
        s = "seat" if seats == 1 else "seats"
        notify(f"Returns: {ev['title']}",
               f"{seats} {s} just appeared for {fmt_when(ev)} (was sold out). Tap to book.",
               click=ev["url"])
        print("ALERT", ev["title"], seats)

    if first_run and os.environ.get("NOTIFY_START") == "1":
        lines = "\n".join(f"• {fmt_when(e)}: {e['title']}" for e in
                          sorted(sold_out_now, key=lambda e: e["date"])[:15])
        notify("Wigmore watcher is running",
               f"Watching {len(sold_out_now)} sold-out concerts for returns:\n{lines}",
               priority="default", tags="eyes")

    state["status"] = {k: v for k, v in state["status"].items() if k in state["events"]}
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1, ensure_ascii=False)
    print(f"{now():%Y-%m-%d %H:%M} checked {len(info)} concerts, "
          f"{len(sold_out_now)} sold out, {len(alerts)} alerts")


if __name__ == "__main__":
    # LOOP_MINUTES > 0 keeps checking every INTERVAL seconds for that long, so one
    # GitHub run covers hours even when GitHub's scheduler is late or skips runs.
    loop_until = time.time() + 60 * float(os.environ.get("LOOP_MINUTES", "0"))
    interval = int(os.environ.get("INTERVAL", "120"))
    failures = 0
    while True:
        try:
            main()
            failures = 0
        except Exception as e:  # log and carry on; the next check may work
            failures += 1
            print("error:", e, file=sys.stderr, flush=True)
        os.environ["NOTIFY_START"] = "0"
        if time.time() + interval > loop_until:
            break
        sys.stdout.flush()
        time.sleep(interval)
    sys.exit(1 if failures else 0)
