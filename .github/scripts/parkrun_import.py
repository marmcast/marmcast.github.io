"""One-off: load every UK 5K parkrun into the race list as a hidden parkrun.

Reads parkrun's public events list, keeps the Saturday 5K events in the UK, Channel
Islands and Isle of Man (no junior parkruns), and adds any that aren't already in the
race list. parkruns stay hidden from the public until parkrun_public is switched on.

DRY_RUN=true  -> only reports what it would add (nothing changes)
DRY_RUN=false -> adds them
Safe to run again: anything already in the list (same name or same parkrun page) is skipped.
"""
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

EVENTS_URL = "https://images.parkrun.com/events.json"
UK_CODE = 97          # parkrun's country code for the UK
UK_SITE = "https://www.parkrun.org.uk"
UA = "MARMCast-Race-Ladder/1.0 (one-off parkrun list import; https://marmcast.github.io)"


def log(msg):
    print(msg, flush=True)


def env(name):
    v = (os.environ.get(name) or "").strip()
    if not v:
        sys.exit(f"Missing setting {name}. Add it under Settings > Secrets and variables > Actions.")
    return v


def http(method, url, headers=None, body=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw.strip()[:1] in (b"{", b"[") else None


def sb(method, path, params=None, body=None, prefer=None):
    base = env("SUPABASE_URL").rstrip("/").removesuffix("/rest/v1")
    url = f"{base}/rest/v1/{path}" + ("?" + urllib.parse.urlencode(params, safe="(),.*:") if params else "")
    headers = {"apikey": env("SUPABASE_SECRET_KEY")}
    if prefer:
        headers["Prefer"] = prefer
    try:
        return http(method, url, headers, body)
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read()).get("message", "")
        except Exception:
            why = ""
        raise RuntimeError(f"Supabase said HTTP {e.code} on {path}: {why[:300]}") from None


def name_key(s):   # mirrors race_name_key / nameKey on the site
    s = unicodedata.normalize("NFD", str(s or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"\b(19|20)\d{2}\b", " ", s).replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"^the ", "", s)


def place_code(lat, lng):
    """The UK list includes the Channel Islands and Isle of Man, which the site treats separately."""
    if lat is None or lng is None:
        return "GB"
    if 49.15 <= lat <= 49.28 and -2.27 <= lng <= -1.98:
        return "JE"
    if 49.4 <= lat <= 49.75 and -2.7 <= lng <= -2.15:
        return "GG"
    if 54.03 <= lat <= 54.43 and -4.85 <= lng <= -4.3:
        return "IM"
    return "GB"


def load_events():
    try:
        data = http("GET", EVENTS_URL)
    except urllib.error.HTTPError as e:
        sys.exit(f"parkrun's events list refused the request (HTTP {e.code}). Try again later.")
    except Exception as e:
        sys.exit(f"Couldn't download parkrun's events list: {e}")
    try:
        features = data["events"]["features"]
    except (TypeError, KeyError):
        sys.exit("parkrun's events list wasn't in the expected format, so nothing was added.")
    out = []
    for f in features:
        p = f.get("properties") or {}
        if p.get("countrycode") != UK_CODE or p.get("seriesid") != 1:   # UK, 5K (not junior)
            continue
        coords = (f.get("geometry") or {}).get("coordinates") or [None, None]
        lng, lat = (coords + [None, None])[:2]
        slug = str(p.get("eventname") or "").strip()
        name = str(p.get("EventLongName") or "").strip() or (f"{slug.replace('-', ' ').title()} parkrun" if slug else "")
        if not name:
            continue
        loc = re.sub(r"\s+", " ", str(p.get("EventLocation") or "")).strip()
        out.append({
            "name": name[:120],
            "city": (loc or str(p.get("EventShortName") or name.replace(" parkrun", "")))[:80],
            "country": place_code(lat, lng),
            "distance": "5K",
            "terrain": "Mixed",
            "organiser": "parkrun",
            "website": f"{UK_SITE}/{slug}/" if slug else None,
            "aliases": [],
            "kind": "parkrun",
            "lat": round(lat, 6) if isinstance(lat, (int, float)) else None,
            "lng": round(lng, 6) if isinstance(lng, (int, float)) else None,
        })
    return out


def main():
    dry = (os.environ.get("DRY_RUN") or "true").strip().lower() != "false"
    events = load_events()
    log(f"parkrun's list has {len(events)} UK 5K parkruns.")
    if not events:
        sys.exit("No UK parkruns found in the list, so nothing was added.")

    have, off = [], 0
    while True:   # Supabase returns at most 1,000 rows per request
        page = sb("GET", "races", {"select": "name,aliases,website", "order": "id", "limit": 1000, "offset": off}) or []
        have += page
        if len(page) < 1000:
            break
        off += 1000
    keys = {name_key(n) for r in have for n in [r["name"], *(r.get("aliases") or [])]}
    sites = {(r.get("website") or "").rstrip("/").lower() for r in have if r.get("website")}
    new, seen = [], set()
    for e in events:
        k = name_key(e["name"])
        if k in keys or k in seen or (e["website"] and e["website"].rstrip("/").lower() in sites):
            continue
        seen.add(k)
        new.append(e)
    by = {}
    for e in new:
        by[e["country"]] = by.get(e["country"], 0) + 1
    log(f"Already in the race list: {len(events) - len(new)}. New to add: {len(new)} "
        f"({', '.join(f'{c} {n}' for c, n in sorted(by.items()))}).")
    for e in new[:8]:
        log(f"  e.g. {e['name']} | {e['city']} | {e['country']}")

    if dry:
        log("Dry run: nothing was added. Run again with dry run switched off to add them.")
        return

    added = failed = 0
    for i in range(0, len(new), 200):
        batch = new[i:i + 200]
        try:
            sb("POST", "races", body=batch, prefer="return=minimal")
            added += len(batch)
        except RuntimeError:
            for e in batch:   # one bad row shouldn't stop the rest
                try:
                    sb("POST", "races", body=e, prefer="return=minimal")
                    added += 1
                except RuntimeError as err:
                    failed += 1
                    log(f"  Skipped {e['name']}: {err}")
    log(f"Added {added} parkruns to the race list (hidden from the public)." + (f" {failed} couldn't be added." if failed else ""))
    if failed and not added:
        sys.exit(1)


if __name__ == "__main__":
    main()
