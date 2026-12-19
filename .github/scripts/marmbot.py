"""MARMBot: the MARMCast podcast robot.

Checks the MARMCast podcast feed for new episodes. For each new one it downloads the audio,
transcribes it with Whisper (faster-whisper, free, runs on the GitHub runner), asks Google Gemini
(free tier) to pull out any race reviews, and puts them in the site's Review queue as
auto-drafted official scores. Nothing is published until an admin approves it.

  python3 marmbot.py check   -> writes work=true/false to $GITHUB_OUTPUT (stdlib only, quick)
  python3 marmbot.py run     -> processes the oldest new episode

Settings (GitHub secrets / workflow env):
  SUPABASE_URL, SUPABASE_SECRET_KEY        the site's database (secret key: GitHub secrets only)
  GEMINI_API_KEY                           from Google AI Studio (free)
  GMAIL_ADDRESS, GMAIL_APP_PASSWORD        to email admins (same as the other emails)
  SUMMARY_TO                               optional fallback recipient
  EPISODE   optional: process this episode (part of its title, e.g. "Episode 66", or its guid)
  PREVIEW   "true" = don't add anything to the site; email the admins what it found instead
  GEMINI_MODEL, WHISPER_MODEL, FEED_URL, PODCAST_START   optional overrides

Logs are public (the repository is public), so this never prints transcripts, scores, notes
or email addresses: only episode titles and counts.
"""
import json, os, re, smtplib, ssl, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html import escape as esc

FEED_URL = os.environ.get("FEED_URL") or "https://feeds.buzzsprout.com/2488903.rss"
# Episodes before this date were imported by hand; MARMBot starts after them.
PODCAST_START = os.environ.get("PODCAST_START") or "2026-12-14"
WHISPER_MODEL = os.environ.get("WHISPER_MODEL") or "medium.en"
MAX_ATTEMPTS = 3
UA = "MARMBot/1.0 (MARMCast Race Ladder)"
OFFICIAL_RUNNERS = ["Tim (MARM)", "Andy Goldsby", "Tim & Andy (joint)"]
DISTANCES = ["5K", "10K", "10 mile", "Half marathon", "Marathon", "Ultra", "Other"]
TERRAINS = ["Road", "Trail", "Mixed", "Fell"]
# Helps Whisper spell names it hears on the show
VOCAB = ("MARMCast, Marm, Tim Stent, Andy Goldsby, Andre, Goldie on Guitar, Thunderboxes, Vibes, swag bag, "
         "parkrun, Run Through, Arrow Valley, Redditch, Coombe Abbey, Cirencester, Tewkesbury, Alcester, "
         "Ironbridge, Telford, Stratford, Warwick, Worcester, Malvern, Strava, Indigo Sunsets, Brett Ellsmore.")


def log(msg):
    print(msg, flush=True)


def env(name, required=True):
    v = (os.environ.get(name) or "").strip()
    if required and not v:
        sys.exit(f"Missing setting {name}. Add it under Settings > Secrets and variables > Actions (see README).")
    return v


# ---------------------------------------------------------------- HTTP helpers
def http(method, url, headers=None, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": UA, **(headers or {})}
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw and raw.strip()[:1] in (b"{", b"[") else raw


def sb(method, path, params=None, body=None, prefer=None):
    """Supabase REST call with the secret key."""
    base = env("SUPABASE_URL").rstrip("/").removesuffix("/rest/v1")
    url = f"{base}/rest/v1/{path}" + ("?" + urllib.parse.urlencode(params, safe="(),.*:") if params else "")
    headers = {"apikey": env("SUPABASE_SECRET_KEY"), "Accept": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    try:
        return http(method, url, headers, body)
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read()).get("message", "")
        except Exception:
            why = ""
        raise RuntimeError(f"Supabase refused {method} {path}: HTTP {e.code}. {why}") from None


# ---------------------------------------------------------------- feed
def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    items = []
    for it in root.iter("item"):
        enc = it.find("enclosure")
        guid = (it.findtext("guid") or "").strip()
        if enc is None or not guid:
            continue
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate") or "")
        except Exception:
            pub = None
        items.append({"guid": guid, "title": (it.findtext("title") or "").strip(), "published_at": pub,
                      "audio_url": enc.get("url"), "bytes": int(enc.get("length") or 0)})
    return items


def get_feed():
    req = urllib.request.Request(FEED_URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:   # follows the feeds. -> rss. redirect
        return parse_feed(r.read())


def seen_episodes():
    rows = sb("GET", "podcast_episodes", {"select": "guid,status,attempts"})
    return {r["guid"]: r for r in rows}


def pick_episode(items, seen, wanted=""):
    """The oldest new episode on or after PODCAST_START, or the one asked for."""
    if wanted:
        w = wanted.lower()
        hits = [i for i in items if i["guid"].lower() == w or w in i["title"].lower()]
        return hits[0] if hits else None
    start = datetime.fromisoformat(PODCAST_START).replace(tzinfo=timezone.utc)
    todo = [i for i in items if i["published_at"] and i["published_at"] >= start
            and (i["guid"] not in seen or seen[i["guid"]]["status"] == "preview"
                 or (seen[i["guid"]]["status"] == "failed" and seen[i["guid"]]["attempts"] < MAX_ATTEMPTS))]
    return sorted(todo, key=lambda i: i["published_at"])[0] if todo else None


# ---------------------------------------------------------------- transcription
def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=300) as r, open(path, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)


def load_audio(path):
    """Decode to 16 kHz mono with ffmpeg. (faster-whisper's own MP3 reader breaks with newer
    versions of its audio library, so we don't rely on it.)"""
    import shutil, subprocess
    import numpy as np
    if not shutil.which("ffmpeg"):
        return path
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def transcribe(path):
    from faster_whisper import WhisperModel   # installed by the workflow
    model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 2)
    segments, _ = model.transcribe(load_audio(path), language="en", beam_size=1, vad_filter=True, initial_prompt=VOCAB)
    lines = []
    for s in segments:
        m, sec = divmod(int(s.start), 60)
        lines.append(f"[{m}:{sec:02d}] {s.text.strip()}")
    return "\n".join(lines)


# ---------------------------------------------------------------- Gemini
GEMINI = "https://generativelanguage.googleapis.com/v1beta"


def pick_model(models):
    """Best stable Gemini Flash model that can generate content (newest version first)."""
    def version(name):
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
        return float(m.group(1)) if m else 0.0
    bad = ("lite", "image", "tts", "live", "audio", "embedding", "8b", "learnlm", "native", "thinking", "exp", "robotics", "computer")
    names = [m["name"].removeprefix("models/") for m in models
             if "generateContent" in m.get("supportedGenerationMethods", []) and "flash" in m["name"]
             and not any(b in m["name"] for b in bad)]
    stable = [n for n in names if "preview" not in n] or names
    return max(stable, key=lambda n: (version(n), -len(n))) if stable else None


def gemini_model():
    if os.environ.get("GEMINI_MODEL"):
        return os.environ["GEMINI_MODEL"].strip()
    data = http("GET", f"{GEMINI}/models?pageSize=200", {"x-goog-api-key": env("GEMINI_API_KEY")})
    name = pick_model(data.get("models", []))
    if not name:
        sys.exit("Couldn't find a Gemini Flash model for this API key. Set GEMINI_MODEL in the workflow.")
    return name


REVIEW_SCHEMA = {
    "type": "OBJECT",
    "properties": {"reviews": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {
            "race_name": {"type": "STRING", "description": "The race as named on air (corrected spelling)"},
            "existing_race": {"type": "STRING", "nullable": True,
                              "description": "EXACT name from KNOWN RACES if it is one of them, else null"},
            "new_race": {"type": "OBJECT", "nullable": True, "properties": {
                "name": {"type": "STRING"}, "city": {"type": "STRING"},
                "country": {"type": "STRING", "description": "ISO 3166 two-letter code, e.g. GB"},
                "distance": {"type": "STRING", "enum": DISTANCES}, "terrain": {"type": "STRING", "enum": TERRAINS}},
                "required": ["name", "city", "country", "distance", "terrain"]},
            "year": {"type": "INTEGER"},
            "scorer": {"type": "STRING"},
            "fourth_category": {"type": "STRING", "enum": ["vibes", "thunderboxes"]},
            "fourth": {"type": "INTEGER"}, "fourth_note": {"type": "STRING"},
            "scenery": {"type": "INTEGER"}, "scenery_note": {"type": "STRING"},
            "swag": {"type": "INTEGER"}, "swag_note": {"type": "STRING"},
            "performance": {"type": "INTEGER"}, "performance_note": {"type": "STRING"},
            "timestamp": {"type": "STRING", "description": "Where the scoring starts, e.g. 52:10"},
            "quote": {"type": "STRING", "description": "A short phrase (under 15 words) from the scoring, to help the admin find it"},
            "confidence": {"type": "STRING", "enum": ["high", "medium", "low"]},
        },
        "required": ["race_name", "year", "scorer", "fourth_category", "fourth", "scenery", "swag", "performance",
                     "fourth_note", "scenery_note", "swag_note", "performance_note", "timestamp", "confidence"]}},
    "mentioned": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {
            "name": {"type": "STRING", "description": "Race name without year or sponsor"},
            "city": {"type": "STRING"},
            "country": {"type": "STRING", "description": "ISO 3166 two-letter code, e.g. GB"},
            "distance": {"type": "STRING", "enum": DISTANCES},
            "terrain": {"type": "STRING", "enum": TERRAINS},
            "context": {"type": "STRING", "description": "Why it came up, under 15 words, e.g. 'Andy has booked it for 2027'"},
        },
        "required": ["name", "city", "country", "distance", "terrain", "context"]}}},
    "required": ["reviews", "mentioned"],
}


def build_prompt(episode, races, transcript):
    known = "\n".join(f"- {r['name']} | {r['distance']} | {r['city']}, {r['country']}"
                      + (f" | also: {', '.join(r['aliases'])}" if r.get("aliases") else "") for r in races)
    ep_year = episode["published_at"].year if episode["published_at"] else datetime.now().year
    return f"""You extract race reviews from a transcript of MARMCast, a UK running podcast hosted by Tim (aka Marm) and Andy Goldsby.
The transcript is automatic, so names may be misheard (e.g. "Ulster 10K" for Alcester 10K, "Chooksbury" for Tewkesbury, "Sirencester" for Cirencester). Correct them using KNOWN RACES and context.

A REVIEW is when someone scores a running event on air in the site's four categories, each 0-5:
1. Vibes (atmosphere, crowds, and the toilets). It replaced the old "Thunderboxes" (toilets) category in November 2026.
   fourth_category = "vibes" if they score Vibes/atmosphere; "thunderboxes" only if the score is explicitly for Thunderboxes/toilets.
2. Scenery  3. Swag bag (medal, t-shirt, goodies)  4. Performance (how the runner ran on the day).

Rules:
- Only include events actually scored on air with numbers for all four categories. Skip parkruns, races merely mentioned, and old scores just read out from the ladder.
- If a score is changed during the discussion, use the final one. If two hosts disagree and settle on one, use the agreed score and mention both in that note.
- scorer: use exactly "Tim (MARM)", "Andy Goldsby", or "Tim & Andy (joint)" for the hosts. Anyone else: "Firstname Lastname (guest)" (e.g. a listener's voice-note review).
  If a guest scores separately from the hosts, that is a separate review.
- year: the year the race was run. This episode came out on {episode['published_at']:%d %B %Y}, so assume {ep_year} unless they say it was an earlier edition.
- existing_race: if the event is in KNOWN RACES, copy its name EXACTLY (match on meaning and place; ignore sponsor names and years). Otherwise null, and fill new_race (name without year or sponsor, e.g. "Telford 10K").
- Each note: one or two plain sentences in British English summarising what they said about that category (specific details, no filler). Don't quote more than a few words.
- confidence: high if the scores were stated clearly; medium or low if you had to infer or the transcript is garbled.
- If there are no reviews, return an empty list.

MENTIONED races are separate: organised running events that come up in the episode without being scored
(booked, recommended, run by a guest or listener, planned for next year...). List each one that is NOT already in KNOWN RACES.
Skip parkruns, junior parkruns, virtual runs, vague ones ("a local 10K"), and events you can't name properly.
Give your best guess for city, country and distance, and a short context. Don't list a race here if it's in "reviews".

EPISODE: {episode['title']}

KNOWN RACES (name | distance | place | also known as):
{known}

TRANSCRIPT:
{transcript}"""


def ask_gemini(prompt, model):
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "responseSchema": REVIEW_SCHEMA}}
    url = f"{GEMINI}/models/{model}:generateContent"
    for attempt in range(4):
        try:
            data = http("POST", url, {"x-goog-api-key": env("GEMINI_API_KEY")}, body, timeout=300)
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            data = json.loads(text)
            return data.get("reviews", []), data.get("mentioned", [])
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < 3:
                log(f"Gemini busy (HTTP {e.code}); waiting a minute and trying again...")
                time.sleep(60 * (attempt + 1))
                continue
            why = ""
            try:  # Gemini's own reason is about the request, never the transcript
                why = json.loads(e.read().decode("utf-8", "replace")).get("error", {}).get("message", "")
            except Exception:
                pass
            raise RuntimeError(f"Gemini refused the request: HTTP {e.code}" + (f" ({why[:300]})" if why else "")) from None
        except (KeyError, IndexError, json.JSONDecodeError):
            if attempt < 3:
                time.sleep(10)
                continue
            raise RuntimeError("Gemini's answer couldn't be read") from None


# ---------------------------------------------------------------- checking what Gemini found
def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def match_race(name, races):
    if not name:
        return None
    n = norm(name)
    for r in races:
        if norm(r["name"]) == n:
            return r
    for r in races:
        if any(norm(a) == n for a in (r.get("aliases") or [])):
            return r
    return None


def clean_scorer(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    low = s.lower()
    for o in OFFICIAL_RUNNERS:
        if low == o.lower():
            return o
    if low in ("tim", "marm", "tim stent", "tim (marm)"):
        return "Tim (MARM)"
    if low in ("andy", "andy goldsby", "andrew goldsby"):
        return "Andy Goldsby"
    if re.fullmatch(r"(tim|marm).{0,12}(&|and).{0,6}andy.*|andy.{0,6}(&|and).{0,6}(tim|marm).*", low):
        return "Tim & Andy (joint)"
    if not s.endswith(")"):
        s = f"{s} (guest)"
    return s[:40]


def check_review(rv, races, episode_year):
    """Return (clean review, problem). Problem is a reason to skip it."""
    try:
        sc = {k: int(rv[k]) for k in ("fourth", "scenery", "swag", "performance")}
    except (KeyError, TypeError, ValueError):
        return None, "missing scores"
    if any(not 0 <= v <= 5 for v in sc.values()):
        return None, "a score outside 0-5"
    vals = set(sc.values())
    if len(vals) == 1 and vals.pop() in (0, 1, 5):
        return None, "all scores the same extreme"
    year = int(rv.get("year") or episode_year)
    if not 2015 <= year <= episode_year + 1:
        year = episode_year
    race = match_race(rv.get("existing_race"), races) or match_race(rv.get("race_name"), races)
    new = None
    if not race:
        nr = rv.get("new_race") or {}
        name = re.sub(r"\b(19|20)\d{2}\b", "", str(nr.get("name") or rv.get("race_name") or "")).strip()
        if len(name) < 3:
            return None, "no race name"
        new = {"name": name[:120], "city": str(nr.get("city") or "Unknown")[:80],
               "country": str(nr.get("country") or "GB").upper()[:2],
               "distance": nr.get("distance") if nr.get("distance") in DISTANCES else "Other"}
    cat = "thunderboxes" if rv.get("fourth_category") == "thunderboxes" else "vibes"
    out = {"race": race, "new_race": new, "race_label": race["name"] if race else new["name"], "year": year,
           "scorer": clean_scorer(rv.get("scorer")), "cat": cat, "scores": sc,
           "notes": {k: (str(rv.get(f"{k}_note") or "").strip()[:500] or None) for k in ("fourth", "scenery", "swag", "performance")},
           "timestamp": str(rv.get("timestamp") or "")[:12], "quote": str(rv.get("quote") or "")[:200],
           "confidence": rv.get("confidence") or "medium"}
    return out, None


# ---------------------------------------------------------------- writing to the site
def admin_id():
    rows = sb("GET", "admins", {"select": "user_id", "limit": "1"})
    if not rows:
        sys.exit("No admin found: add yourself to public.admins first.")
    return rows[0]["user_id"]


def auto_note(episode, rv):
    where = f" at about {rv['timestamp']}" if rv["timestamp"] else ""
    conf = "" if rv["confidence"] == "high" else f" MARMBot was only {rv['confidence']}ly sure of these scores, so check carefully."
    quote = f' ("{rv["quote"]}")' if rv["quote"] else ""
    return f"Drafted from {episode['title']}{where}{quote}.{conf}"[:1000]


def already_scored(race_id, year, scorer):
    rows = sb("GET", "scores", {"select": "id,display_name", "race_id": f"eq.{race_id}", "year": f"eq.{year}", "source": "eq.admin"})
    return any((r.get("display_name") or "").lower() == scorer.lower() for r in rows)


def add_to_site(episode, reviews, admin):
    added, skipped = [], []
    for rv in reviews:
        race_id, request_id = (rv["race"]["id"] if rv["race"] else None), None
        if race_id and already_scored(race_id, rv["year"], rv["scorer"]):
            skipped.append(rv); continue
        if not race_id:
            req = sb("POST", "race_requests", body={**rv["new_race"], "user_id": admin,
                     "note": f"Suggested by MARMBot from {episode['title']}"[:300]}, prefer="return=representation")
            request_id = req[0]["id"]
        s, n = rv["scores"], rv["notes"]
        row = {"race_id": race_id, "request_id": request_id, "year": rv["year"], "user_id": admin, "display_name": rv["scorer"],
               "source": "admin", "status": "pending", "on_behalf": True,
               rv["cat"]: s["fourth"], f"{rv['cat']}_note": n["fourth"],
               "scenery": s["scenery"], "scenery_note": n["scenery"], "swag": s["swag"], "swag_note": n["swag"],
               "performance": s["performance"], "performance_note": n["performance"],
               "auto_episode": episode["guid"], "auto_note": auto_note(episode, rv)}
        try:
            sb("POST", "scores", body=row, prefer="return=minimal")
            added.append(rv)
        except RuntimeError as e:
            if request_id:
                sb("DELETE", "race_requests", {"id": f"eq.{request_id}"})
            if "409" in str(e) or "duplicate" in str(e).lower():
                skipped.append(rv); continue
            raise
    return added, skipped


MAX_MENTIONS = 50   # safety cap in case the AI lists far too many


def check_mentions(found, races, reviews):
    """Mentioned races not already on the site, not already suggested, and not being reviewed."""
    taken = {norm(r["new_race"]["name"]) for r in reviews if r["new_race"]}
    taken |= {norm(q.get("name")) for q in sb("GET", "race_requests", {"select": "name"})}
    out = []
    for m in found:
        name = re.sub(r"\b(19|20)\d{2}\b", "", str(m.get("name") or "")).strip()
        if len(name) < 4 or "parkrun" in name.lower() or match_race(name, races) or norm(name) in taken:
            continue
        taken.add(norm(name))
        out.append({"name": name[:120], "city": str(m.get("city") or "Unknown")[:80], "country": str(m.get("country") or "GB").upper()[:2],
                    "distance": m.get("distance") if m.get("distance") in DISTANCES else "Other",
                    "context": str(m.get("context") or "").strip()[:150]})
    return out[:MAX_MENTIONS]


def suggest_races(episode, mentions, admin):
    for m in mentions:
        ctx = f": {m['context']}" if m["context"] else ""
        sb("POST", "race_requests", body={"name": m["name"], "city": m["city"], "country": m["country"], "distance": m["distance"],
           "user_id": admin, "note": f"Mentioned by MARMBot in {episode['title']}{ctx}"[:300]}, prefer="return=minimal")
    return len(mentions)


def record(episode, status, **extra):
    row = {"guid": episode["guid"], "title": episode["title"], "audio_url": episode["audio_url"],
           "published_at": episode["published_at"].isoformat() if episode["published_at"] else None,
           "status": status, "processed_at": datetime.now(timezone.utc).isoformat(), **extra}
    sb("POST", "podcast_episodes", {"on_conflict": "guid"}, row, prefer="resolution=merge-duplicates,return=minimal")


# ---------------------------------------------------------------- email
def recipients():
    admins = {r["user_id"] for r in sb("GET", "admins", {"select": "user_id"})}
    prefs = [p for p in sb("GET", "admin_prefs", {"select": "user_id,email,daily"}) if p["user_id"] in admins]
    if prefs:
        return sorted({p["email"] for p in prefs if p.get("daily") and p.get("email")})
    fallback = env("SUMMARY_TO", False) or env("GMAIL_ADDRESS", False)
    return [x.strip() for x in fallback.split(",") if x.strip()]


def email(subject, html):
    user, pw = env("GMAIL_ADDRESS", False), env("GMAIL_APP_PASSWORD", False)
    if not (user and pw):
        log("No Gmail settings, so no email was sent."); return
    to = recipients()
    if not to:
        log("No admin has the daily email switched on, so no email was sent."); return
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        for addr in to:
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = subject, f"MARMCast Race Ladder <{user}>", addr
            m.set_content("Open this email in an app that shows HTML.")
            m.add_alternative(html, subtype="html")
            s.send_message(m)
    log(f"Email sent to {len(to)} admin(s).")


def review_card(rv, status=""):
    s, n, cat = rv["scores"], rv["notes"], ("Vibes" if rv["cat"] == "vibes" else "Thunderboxes 🚽")
    total = sum(s.values())
    rows = "".join(f'<tr><td style="padding:2px 10px 2px 0;color:#444">{lab}</td><td><b>{v}</b></td><td style="color:#555;font-size:13px">{esc(note or "")}</td></tr>'
                   for lab, v, note in [(cat, s["fourth"], n["fourth"]), ("Scenery", s["scenery"], n["scenery"]),
                                        ("Swag Bag", s["swag"], n["swag"]), ("Performance", s["performance"], n["performance"])])
    new = ' <span style="background:#fef3c7;color:#92400e;border-radius:10px;padding:1px 8px;font-size:12px">New race</span>' if rv["new_race"] else ""
    tag = f' <span style="color:#888;font-size:12px">{esc(status)}</span>' if status else ""
    conf = "" if rv["confidence"] == "high" else f'<div style="color:#b45309;font-size:13px">MARMBot was only {esc(rv["confidence"])}ly sure: check carefully.</div>'
    return (f'<div style="border:1px solid #ddd;border-left:4px solid #5ddb56;border-radius:8px;padding:10px 12px;margin:10px 0">'
            f'<div><b>{esc(rv["race_label"])}</b> {rv["year"]}{new}{tag}</div>'
            f'<div style="color:#555;font-size:13px">{esc(rv["scorer"])} · {total}/20 · at about {esc(rv["timestamp"] or "?")}</div>{conf}'
            f'<table style="margin-top:6px;border-collapse:collapse">{rows}</table></div>')


def summary_email(episode, added, skipped, rejected, preview, mentions=()):
    site = os.environ.get("SITE") or "https://marmcast.github.io"
    head = ('<div style="background:#000;color:#fff;padding:14px 16px;border-radius:10px"><div style="font-size:20px;font-weight:900">MARMCAST '
            '<span style="color:#5ddb56">RACE LADDER</span></div><div style="color:#ccc;font-size:13px">MARMBot · the podcast robot</div></div>')
    if preview:
        intro = f"<p><b>Preview only:</b> nothing was added to the site. This is what MARMBot found in <b>{esc(episode['title'])}</b>.</p>"
    elif added:
        intro = (f"<p>MARMBot listened to <b>{esc(episode['title'])}</b> and drafted <b>{len(added)}</b> score(s). "
                 "They're waiting in the <b>Review queue</b>: check each against the episode, then approve, fix or delete.</p>")
    elif skipped:
        intro = (f"<p>MARMBot listened to <b>{esc(episode['title'])}</b>. The race scores it heard are already on the site, "
                 "so there's nothing new to review.</p>")
    else:
        intro = (f"<p>MARMBot listened to <b>{esc(episode['title'])}</b> and <b>found no race scores</b> in it. "
                 "Nothing needs doing, unless you know a race was scored on the show: if so, add it in <b>Submit a score</b>.</p>")
    body = "".join(review_card(r) for r in added)
    body += "".join(review_card(r, "already on the site, skipped") for r in skipped)
    if rejected:
        body += f'<p style="color:#888;font-size:13px">{len(rejected)} other possible review(s) were left out because the scores didn\'t make sense: {esc("; ".join(rejected))}.</p>'
    if mentions:
        items = "".join(f'<li>{esc(m["name"])} <span style="color:#666">({esc(m["distance"])}, {esc(m["city"])}, {esc(m["country"])})'
                        f'{" · " + esc(m["context"]) if m["context"] else ""}</span></li>' for m in mentions)
        what_m = "would be suggested" if preview else "have been added to <b>Manage races</b> as race suggestions"
        body += (f'<p style="margin-top:18px"><b>{len(mentions)} race(s) mentioned without a score</b> {what_m}. '
                 f'Add, link or dismiss each one:</p><ul style="font-size:14px">{items}</ul>')
    btn = "" if preview or not (added or mentions) else f'<p><a href="{esc(site)}" style="background:#5ddb56;color:#061006;padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:bold">Open the Review queue</a></p>'
    html = f'<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:auto;color:#111">{head}{intro}{body}{btn}</div>'
    what = "preview" if preview else (f"{len(added)} score(s) to review" if added else "scores already on the site" if skipped else "no scores found")
    if mentions and not preview:
        what += f", {len(mentions)} race suggestion(s)"
    email(f"MARMBot: {episode['title']} ({what})", html)


# ---------------------------------------------------------------- main
def check():
    items = get_feed()
    wanted = env("EPISODE", False)
    ep = pick_episode(items, seen_episodes(), wanted)
    work = "true" if ep else "false"
    log(f"Next episode: {ep['title']}" if ep else ("No episode matches that name." if wanted else "No new episodes."))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"work={work}\n")


def run():
    preview = env("PREVIEW", False).lower() in ("true", "1", "yes")
    items = get_feed()
    seen = seen_episodes()
    ep = pick_episode(items, seen, env("EPISODE", False))
    if not ep:
        log("Nothing to do."); return
    log(f"Episode: {ep['title']}{' (preview only)' if preview else ''}")
    attempts = (seen.get(ep["guid"], {}).get("attempts") or 0) + 1
    try:
        with tempfile.TemporaryDirectory() as d:
            audio = os.path.join(d, "episode.mp3")
            log("Downloading..."); download(ep["audio_url"], audio)
            log("Transcribing (this takes a while)..."); t0 = time.time()
            transcript = transcribe(audio)
            log(f"Transcribed in {int(time.time() - t0) // 60} minutes ({len(transcript.split())} words).")
        try:   # leave parkruns out: MARMBot only drafts race reviews, and there are hundreds of them
            races = sb("GET", "races", {"select": "id,name,aliases,city,country,distance", "kind": "neq.parkrun", "order": "name"})
        except Exception:   # parkrun_preview.sql not run yet (no kind column)
            races = sb("GET", "races", {"select": "id,name,aliases,city,country,distance", "order": "name"})
        model = gemini_model()
        log(f"Asking {model} for race scores...")
        found, mentioned = ask_gemini(build_prompt(ep, races, transcript), model)
        year = ep["published_at"].year if ep["published_at"] else datetime.now().year
        reviews, rejected = [], []
        for rv in found:
            ok, problem = check_review(rv, races, year)
            if ok:
                reviews.append(ok)
            else:
                rejected.append(f"{rv.get('race_name', '?')} ({problem})")
        log(f"Found {len(reviews)} review(s){f', left out {len(rejected)}' if rejected else ''}.")
        mentions = check_mentions(mentioned, races, reviews)
        log(f"Races mentioned without a score and not on the site: {len(mentions)}.")
        draft = {"reviews": [{k: v for k, v in r.items() if k != "race"} | {"race_id": r["race"]["id"] if r["race"] else None} for r in reviews],
                 "mentioned": mentions}
        if preview:
            if seen.get(ep["guid"], {}).get("status") != "done":   # don't undo a finished episode
                record(ep, "preview", attempts=attempts - 1, scores_found=len(reviews), draft=draft, transcript=transcript)
            summary_email(ep, reviews, [], rejected, True, mentions)
            return
        admin = admin_id()
        added, skipped = add_to_site(ep, reviews, admin)
        log(f"Added {len(added)} to the Review queue; {len(skipped)} already on the site.")
        suggest_races(ep, mentions, admin)
        log(f"Suggested {len(mentions)} race(s) in Manage races.")
        record(ep, "done", attempts=attempts, scores_found=len(added), draft=draft, transcript=transcript, error=None)
        summary_email(ep, added, skipped, rejected, False, mentions)
    except Exception as e:
        msg = str(e)[:500]
        try:
            record(ep, "failed", attempts=attempts, error=msg)
        except Exception:
            pass
        try:
            again = "It will try again on its next run (every 3 hours)." if attempts < MAX_ATTEMPTS and not env("EPISODE", False) \
                else "It won't try this episode again by itself: run it from GitHub (Actions > MARMBot > Run workflow) once the problem is fixed."
            email(f"MARMBot couldn't finish {ep['title']}",
                  '<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:auto;color:#111">'
                  f"<p>MARMBot started on <b>{esc(ep['title'])}</b> but couldn't finish (attempt {attempts} of {MAX_ATTEMPTS}).</p>"
                  f'<p style="background:#f4f4f4;padding:8px 10px;border-radius:6px;font-size:13px">{esc(msg)}</p>'
                  f"<p>{again} Nothing was added to the site.</p></div>")
        except Exception:
            pass
        sys.exit(f"Failed on {ep['title']}: {msg}" + (" Will try again on the next run." if attempts < MAX_ATTEMPTS else " Giving up on this episode."))


if __name__ == "__main__":
    {"check": check, "run": run}.get(sys.argv[1] if len(sys.argv) > 1 else "run", run)()
