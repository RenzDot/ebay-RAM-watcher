"""eBay UK RAM watcher -> ntfy phone alerts.

Looks for 64GB DDR4 desktop RAM that fits a B550M motherboard, under £300 delivered.
Runs on GitHub Actions (or locally). Standard library only.

Env vars:
  EBAY_CLIENT_ID, EBAY_CLIENT_SECRET  eBay Browse API keys (required)
  NTFY_TOPIC                          ntfy topic name (required unless DRY_RUN)
  STATE_FILE                          path of the seen-listings file (default state/seen.json)
  POLLS, POLL_GAP                     checks per run and seconds between them (default 2, 150)
  QUIET_HOURS                         "off" (default) or UK hours like "0-8": hold alerts overnight
  DRY_RUN=1                           print alerts instead of sending them
  SHOW_ALL=1                          with DRY_RUN: classify every listing found, ignore state

Offline check of the rules against saved search results (a JSON list of item summaries):
  python watcher.py classify results.json
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# --- What I'm looking for -------------------------------------------------------------
MAX_PRICE = 300.0     # must: under this, price + postage
CHEAP_PRICE = 250.0   # nice: under this
WANT_GB = 64          # must: 64GB total
MIN_FAST = 3000       # nice: faster than this (MHz / MT/s)

# A B550M board takes DDR4 desktop DIMMs (288-pin, unbuffered). It does NOT take:
#   laptop SO-DIMMs (260-pin), server RDIMM / LRDIMM (registered), or DDR3 / DDR5.
# Unbuffered ECC works with most Ryzen CPUs, so it is allowed when the title says unbuffered.
# Most B550M boards have 4 RAM slots, but some cheap ones (e.g. Gigabyte B550M S2H / K) have
# only 2, so 4x16GB kits are alerted with a "needs 4 slots" note.

CATEGORY = "170083"   # Computer Components & Parts > Memory (RAM)
AUCTION_SOON = timedelta(hours=3)   # second alert when a matching auction has this long left

# Searches run every poll. Browse API keyword OR syntax: "(a, b, c)".
# Keep this list short: the eBay Browse API allows 5,000 calls a day per key, shared with
# the laptop watcher if it uses the same key. 3 searches x 2 polls x 288 runs = 1,728 a day.
QUERIES = [
    "64gb ddr4",
    "64gb (vengeance, ripjaws, trident, fury, ballistix, lpx, dominator, 3200mhz, 3600mhz, pc4)",
    "(2x32gb, 2x32, 32gbx2, 4x16gb, 16gbx4, ct2k32g4) ddr4",
]

EXCLUDE = re.compile(
    r"\b(for parts|parts only|spares|spare or repair|repairs?|faulty|broken|not working|defect(ive)?|"
    r"untested|failed|read description|empty box|box only|heatsinks? only|"
    r"motherboard|laptop|notebook|macbook|imac|mac pro|mac mini|mini ?pc|nuc|chromebook|"
    r"tower pc|gaming pc|cpu|processor|bundle|job lot|joblot)\b",
    re.I,
)

# Wrong kind of RAM, from words in the title or seller's item specifics.
NOT_DESKTOP = [
    (re.compile(r"so-?\s?dimm|\bsodimm|260[ -]?pin", re.I), "laptop SO-DIMM"),
    (re.compile(r"\b(lr|r)dimm|registered|\breg\b|\becc ?reg|\bserver\b|\b3ds\b|load ?reduced|"
                r"fully buffered|(?<!un)buffered", re.I), "server (registered) RAM"),
    (re.compile(r"\bddr[235]\b|\bpc[235]-|\bddr5", re.I), "not DDR4"),
]
DESKTOP_WORDS = re.compile(r"\bu?dimm\b|desktop|288[ -]?pin|unbuffered|non[- ]?ecc|\bpc ram\b", re.I)

# Part numbers that give the form factor away. Group 1 is the form-factor letter.
PART_FORM = [
    # Samsung M378 = desktop, M391 = ECC unbuffered, M393 = RDIMM, M386 = LRDIMM, M471/M474 = laptop
    (re.compile(r"\bm(378|391)a", re.I), "desktop"),
    (re.compile(r"\bm(393|386)a", re.I), "server"),
    (re.compile(r"\bm47[14]a", re.I), "laptop"),
    # SK Hynix HMA82GU7 = desktop (U), GR/GL = server, GS = laptop
    (re.compile(r"\bhmaa?\d{1,2}gu", re.I), "desktop"),
    (re.compile(r"\bhmaa?\d{1,2}g[rl]", re.I), "server"),
    (re.compile(r"\bhmaa?\d{1,2}gs", re.I), "laptop"),
    # Crucial CT32G4DFD832A = desktop, CT32G4SFD832A = laptop, CT32G4RFD4 = server
    (re.compile(r"\bct\d*k?\d+g4d", re.I), "desktop"),
    (re.compile(r"\bct\d*k?\d+g4s", re.I), "laptop"),
    (re.compile(r"\bct\d*k?\d+g4[rl]", re.I), "server"),
    # Micron MTA..AZ = desktop, ..HZ = laptop, ..PZ / LZ / PSZ = server
    (re.compile(r"\bmta\w+?g72(p|l|ps)z", re.I), "server"),
    (re.compile(r"\bmta\w+?g64hz", re.I), "laptop"),
    (re.compile(r"\bmta\w+?g64az", re.I), "desktop"),
    # Corsair CMSX = laptop; CMK / CMW / CMT / CMH / CMD / CMN = desktop
    (re.compile(r"\bcmsx\d", re.I), "laptop"),
    (re.compile(r"\bcm[kwthdn]\d{2}gx4", re.I), "desktop"),
    # G.Skill F4-xxxx = DDR4 desktop (SO-DIMMs say "S" before the size: F4-3200C22S-)
    (re.compile(r"\bf4-\d{4}c\d+s-", re.I), "laptop"),
    (re.compile(r"\bf4-\d{4}c\d+[dq]-", re.I), "desktop"),
    # Kingston KCP4..S / KF4..S (Impact) = laptop, KSM = server, KF4..C (Beast/Renegade) / KVR..N = desktop
    (re.compile(r"\bkcp4\d+s|\bkf4\d+s\d|\bkvr\d+s\d", re.I), "laptop"),
    (re.compile(r"\bksm\d", re.I), "server"),
    (re.compile(r"\b(kf|hx)4\d\dc\d|\bkvr\d+n\d", re.I), "desktop"),
    # JEDEC labels: PC4-3200AA-UA2 = unbuffered DIMM, -SA2 = SO-DIMM, PC4-2666V-RE2 / -R = registered
    (re.compile(r"\bpc4-\d{4,5}[a-z]{1,2}-?u", re.I), "desktop"),
    (re.compile(r"\bpc4-\d{4,5}[a-z]{1,2}-?s", re.I), "laptop"),
    (re.compile(r"\bpc4-\d{4,5}[a-z]{1,2}-?[rl]", re.I), "server"),
]
FORM_TEXT = {"laptop": "laptop SO-DIMM", "server": "server (registered) RAM"}

# DDR4 speeds, and PC4 bandwidth names (PC4-25600 = DDR4-3200).
SPEEDS = (2133, 2400, 2666, 2667, 2800, 2933, 3000, 3200, 3333, 3466, 3600, 3733, 3800, 3866,
          4000, 4133, 4266, 4400, 4600, 4800, 5000, 5100)
SPEED_RE = re.compile(r"(?<!\d)(" + "|".join(map(str, SPEEDS)) + r")(?!\d)")
PC4_RE = re.compile(r"\bpc4-(17000|19200|21300|23400|24000|25600|26600|27200|28800|32000|35200)\b", re.I)
KINGSTON_SPEED = re.compile(r"\b(?:kf|hx)4(\d\d)c\d", re.I)   # KF436C18 = 3600
CRUCIAL_SPEED = re.compile(r"\bct\d*k?\d+g4\w+?(213|24|266|293|32|36)a?\b", re.I)  # CT32G4DFD832A = 3200
CRUCIAL_MHZ = {"213": 2133, "24": 2400, "266": 2666, "293": 2933, "32": 3200, "36": 3600}
# Part numbers that only exist as DDR4 (Kingston KF4/HX4, Corsair ..X4M, Crucial ..G4, Samsung M378A, SK Hynix HMA)
DDR4_PART = re.compile(r"\b(kf|hx)4\d\dc|\bcm\w*?gx4m|\bct\d*k?\d+g4|\bm3(78|91)a|\bhmaa?\d|\bf4-", re.I)


def detect_speed(t):
    m = PC4_RE.search(t)
    found = [int(m.group(1)) // 8] if m else []
    m = KINGSTON_SPEED.search(t)
    if m:
        found.append(int(m.group(1)) * 100)
    m = CRUCIAL_SPEED.search(t)
    if m:
        found.append(CRUCIAL_MHZ[m.group(1)])
    found += [int(s) for s in SPEED_RE.findall(t)]
    found = [2666 if s == 2667 else 3600 if s == 3599 else s for s in found]
    return max(found) if found else None


def detect_layout(t):
    """Return (sticks, gb_per_stick) if the title says, else (None, None)."""
    t = t.lower()
    m = re.search(r"(?<![\d.])([1248])\s*[x×]\s*(8|16|32|64)\s*gb?\b", t)          # 2x32GB, 2 x 32
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"\b(8|16|32|64)\s*gb\s*[x×]\s*([1248])(?![\d.])", t)           # 32GB x 2, 32GBx2
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.search(r"\b(8|16|32)\s*gb\s*(sticks?|modules?|dimms?)?\s*[x×]\s*([1248])\b", t)
    if m:
        return int(m.group(3)), int(m.group(1))
    m = re.search(r"\bct([24])k(16|32)g4", t)                                          # Crucial CT2K32G4
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"k([24])/(64|128|32)\b", t)                                          # Kingston ...BBK2/64
    if m:
        return int(m.group(1)), int(m.group(2)) // int(m.group(1))
    m = re.search(r"\bcm\w*?(\d{2,3})gx4m([24])", t)                                   # Corsair CMK64GX4M2
    if m:
        return int(m.group(2)), int(m.group(1)) // int(m.group(2))
    m = re.search(r"\bf4-\d{4}c\d+([dq])-(\d{2,3})g", t)                               # G.Skill F4-3600C18D-64G
    if m:
        n = 2 if m.group(1) == "d" else 4
        return n, int(m.group(2)) // n
    m = re.search(r"\b(two|pair of|2)\s*(x\s*)?(16|32)\s*gb", t)
    if m:
        return 2, int(m.group(3))
    m = re.search(r"\b(four|4)\s*(x\s*)?(16)\s*gb", t)
    if m:
        return 4, 16
    return None, None


def detect_total(t):
    sizes = [int(x) for x in re.findall(r"(?<![\d.x×])(\d{1,3})\s*gb\b", t, re.I)]
    return max(sizes) if sizes else None


def aspect(aspects, *names):
    for n in names:
        v = aspects.get(n.lower())
        if v and v.lower() not in ("not specified", "n/a", "does not apply"):
            return v
    return None


def total_price(item):
    """Lowest price you could pay now: the Buy it now price, or the current bid for auctions
    (auction listings have no "price", only "currentBidPrice")."""
    prices = [float(item[k]["value"]) for k in ("price", "currentBidPrice") if item.get(k, {}).get("value")]
    price = min(prices) if prices else 1e9
    ship = None
    for o in item.get("shippingOptions") or []:
        v = o.get("shippingCost", {}).get("value")
        if v is not None:
            ship = float(v) if ship is None else min(ship, float(v))
    return price, ship


def classify(item, aspects=None):
    """Return None if rejected, else a dict describing the match.

    aspects: the seller's item specifics ({name.lower(): value}) from getItem, used to fill
    in what the title leaves out. The title wins when both say something."""
    aspects = aspects or {}
    title = item.get("title", "")
    if EXCLUDE.search(title):
        return None
    price, ship = total_price(item)
    total = price + (ship or 0)
    if total >= MAX_PRICE:
        return None

    spec_text = " ".join(filter(None, [
        aspect(aspects, "Form Factor"), aspect(aspects, "Type"), aspect(aspects, "Memory Features"),
        aspect(aspects, "Number of Pins") and aspect(aspects, "Number of Pins") + "-pin",
        aspect(aspects, "MPN"), aspect(aspects, "Bus Speed"),
    ]))
    notes = []

    # 1. Right kind of RAM for a B550M: DDR4, desktop, unbuffered.
    for text in (title, spec_text):
        for pat, why in NOT_DESKTOP:
            if pat.search(text):
                if why.startswith("server") and re.search(r"unbuffered|\budimm\b", text, re.I):
                    continue
                return None
        for pat, form in PART_FORM:
            if pat.search(text) and form != "desktop":
                return None
    is_ddr4 = re.search(r"ddr4|\bpc4", title + " " + spec_text, re.I) or DDR4_PART.search(title)
    speed = detect_speed(title) or detect_speed(spec_text)
    if not is_ddr4:
        if speed and speed <= 4400:
            notes.append("DDR4 not stated (speed suggests DDR4)")
        else:
            return None
    if re.search(r"\becc\b", title, re.I) and not re.search(r"non[- ]?ecc|unbuffered|udimm", title, re.I):
        # Most "ECC" listings are server RDIMMs. Unbuffered ECC is fine, but the seller has to say so.
        if not re.search(r"unbuffered|udimm", spec_text, re.I):
            return None
        notes.append("ECC unbuffered, works on most Ryzen")
    desktop = bool(DESKTOP_WORDS.search(title) or DESKTOP_WORDS.search(spec_text)
                   or any(f == "desktop" and p.search(title + " " + spec_text) for p, f in PART_FORM))
    if not desktop:
        notes.append("check it's desktop (not laptop) RAM")

    # 2. 64GB in total, in 2 or 4 sticks.
    sticks, per = detect_layout(title)
    if sticks and re.match(r"\s*2\s*x\s+\D", title, re.I):
        sticks *= 2          # "2x Corsair 32GB (2x16GB) kits": two kits in one listing
    if sticks is None:
        n, c = aspect(aspects, "Number of Modules"), aspect(aspects, "Capacity per Module")
        if n and c and n.strip().isdigit() and re.match(r"\d+", c):
            sticks, per = int(n), int(re.match(r"\d+", c).group())
    total_gb = sticks * per if sticks else detect_total(title)
    if total_gb is None:
        tc = aspect(aspects, "Total Capacity")
        total_gb = int(re.match(r"\d+", tc).group()) if tc and re.match(r"\d+", tc) else None
    if total_gb != WANT_GB:
        return None
    if sticks and sticks not in (2, 4):
        return None          # 1x64GB is server RAM; 8x8GB won't fit
    if sticks == 4:
        notes.append("4 sticks: needs a board with 4 RAM slots")
    elif not sticks:
        notes.append("check number of sticks")

    # 3. Nice-to-haves.
    cheap = total < CHEAP_PRICE
    pair = sticks == 2 and per == 32
    fast = bool(speed and speed > MIN_FAST)
    if not speed:
        notes.append("speed not stated")
    score = cheap + pair + fast
    if score == 3 and desktop:
        level = "star"
    elif score >= 2:
        level = "good"
    else:
        level = "match"
    return {"level": level, "price": price, "ship": ship, "total": total, "speed": speed,
            "sticks": sticks, "per": per, "desktop": desktop, "notes": notes,
            "cheap": cheap, "pair": pair, "fast": fast}


def http(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


def ebay_token(cid, secret):
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }).encode()
    r = http("https://api.ebay.com/identity/v1/oauth2/token", body, {
        "Authorization": "Basic " + auth,
        "Content-Type": "application/x-www-form-urlencoded",
    })
    return r["access_token"]


def ebay_headers(token):
    return {"Authorization": "Bearer " + token, "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB"}


def ebay_search(token, q):
    params = {
        "q": q,
        "category_ids": CATEGORY,
        "sort": "newlyListed",
        "limit": "200",
        "filter": f"price:[..{int(MAX_PRICE)}],priceCurrency:GBP,itemLocationCountry:GB,"
                  "conditionIds:{1000|1500|2000|2010|2020|2030|2500|3000},"
                  # Without this the Browse API returns Buy it now listings only, no auctions.
                  "buyingOptions:{FIXED_PRICE|AUCTION|BEST_OFFER}",
    }
    url = "https://api.ebay.com/buy/browse/v1/item_summary/search?" + urllib.parse.urlencode(params)
    return http(url, headers=ebay_headers(token)).get("itemSummaries", [])


def ebay_aspects(token, item):
    """Seller's item specifics (form factor, speed, sticks...). One API call; only used for
    listings that already passed the title checks."""
    item_id = item.get("legacyItemId") or item["itemId"].split("|")[1]
    url = ("https://api.ebay.com/buy/browse/v1/item/get_item_by_legacy_id?"
           + urllib.parse.urlencode({"legacy_item_id": item_id}))
    try:
        r = http(url, headers=ebay_headers(token))
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"item lookup failed ({e}): {item_id}", file=sys.stderr)
        return {}
    return {a["name"].lower(): a.get("value", "") for a in r.get("localizedAspects", [])}


def check(token, item):
    """Classify on the title, then again with item specifics so they can fill gaps or reject."""
    if not classify(item):
        return None
    return classify(item, ebay_aspects(token, item)) if token else classify(item)


def ends_in(item, now):
    end = parse_time(item.get("itemEndDate", ""))
    if not end:
        return ""
    left = end - now
    if left.total_seconds() <= 0:
        return "ended"
    h, m = divmod(int(left.total_seconds() // 60), 60)
    if h >= 24:
        return f"ends {uk_time(end).strftime('%a %d %b %H:%M')} UK ({h // 24}d {h % 24}h)"
    return f"ends {uk_time(end).strftime('%H:%M')} UK ({h}h {m}m left)"


def notify(topic, item, c, dry, ending=False):
    star = {"star": "⭐ ", "good": "👍 ", "match": ""}[c["level"]]
    prio = {"star": 5, "good": 4, "match": 2}[c["level"]]
    opts = item.get("buyingOptions", [])
    if "AUCTION" in opts:
        bids = item.get("bidCount", 0)
        kind = f"Auction: current bid, {bids} bid{'s' if bids != 1 else ''}, " + ends_in(item, datetime.now(timezone.utc))
        if item.get("price"):
            kind += f" · Buy it now £{float(item['price']['value']):.0f}"
    else:
        kind = "Best offer" if "BEST_OFFER" in opts else "Buy it now"
    if ending:
        star = "⏰ " + star
        prio = max(prio, 4)
    post = "postage unknown" if c["ship"] is None else ("free postage" if not c["ship"] else f"incl £{c['ship']:.2f} postage")
    layout = f"{c['sticks']}x{c['per']}GB" if c["sticks"] else "64GB (sticks?)"
    speed = f"{c['speed']}MHz" if c["speed"] else "speed ?"
    ticks = " ".join(("✅" if ok else "▫️") + label for ok, label in
                     ((c["cheap"], "<£250"), (c["pair"], "2x32"), (c["fast"], ">3000MHz")))
    lines = [
        f"£{c['total']:.0f} ({post}) · {kind}",
        f"{layout} · {speed}",
        ticks,
        f"Condition: {item.get('condition', '?')}",
    ]
    if c["notes"]:
        lines.append("Note: " + ", ".join(c["notes"]))
    payload = {
        "topic": topic,
        "title": (star + item.get("title", ""))[:200],
        "message": "\n".join(lines),
        "priority": prio,
        "click": item.get("itemWebUrl", "").split("?")[0],
        "tags": ["floppy_disk"],
    }
    if dry:
        print(f"[ALERT p{prio}] {payload['title']}\n    " + " | ".join(lines) + f"\n    {payload['click']}")
    return payload


def parse_quiet(value):
    """QUIET_HOURS env var: "off" (default: alerts any time) or "start-end" in UK hours, e.g. "0-8"
    or "22-7". Alerts during quiet hours are held and sent when they end."""
    value = (value or "off").strip().lower()
    if value in ("", "off", "none", "0"):
        return None
    try:
        start, end = (int(x) for x in value.split("-"))
    except ValueError:
        print(f"ignoring bad QUIET_HOURS={value!r}, alerts are sent any time", file=sys.stderr)
        return None
    return (start % 24, end % 24) if start % 24 != end % 24 else None


QUIET = parse_quiet(os.environ.get("QUIET_HOURS"))
HEARTBEAT_HOUR = 8              # daily "watcher running" message from 08:00 UK time
MORNING_MAX = 20                # most held alerts sent one by one; the rest are summarised


def uk_time(utc):
    """UK local time: GMT, or BST (UTC+1) from the last Sunday of March to the last Sunday
    of October, switching at 01:00 UTC. Written out so no timezone package is needed."""
    def last_sunday(month):
        d = datetime(utc.year, month, 31, 1, tzinfo=timezone.utc)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    bst = last_sunday(3) <= utc < last_sunday(10)
    return utc + timedelta(hours=1 if bst else 0)


def is_quiet(utc, quiet=None):
    quiet = QUIET if quiet is None else quiet
    if not quiet:
        return False
    start, end = quiet
    h = uk_time(utc).hour
    return start <= h < end if start < end else (h >= start or h < end)


def send_held(topic, state):
    """Send alerts held overnight, most important first."""
    held = sorted(state.pop("held", []), key=lambda p: -p["priority"])
    for p in held[:MORNING_MAX]:
        p["title"] = ("🌙 " + p["title"])[:200]
        p["message"] = "Listed overnight, may be gone\n" + p["message"]
        send(p)
    if len(held) > MORNING_MAX:
        send({"topic": topic, "title": f"🌙 {len(held) - MORNING_MAX} more overnight RAM matches",
              "priority": 2, "message": f"Only the {MORNING_MAX} most important were sent."})
    return len(held)


def send(payload):
    http("https://ntfy.sh", json.dumps(payload).encode(), {"Content-Type": "application/json"}, "POST")


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)


def parse_time(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def run():
    cid, secret = os.environ["EBAY_CLIENT_ID"], os.environ["EBAY_CLIENT_SECRET"]
    dry = os.environ.get("DRY_RUN") == "1"
    show_all = dry and os.environ.get("SHOW_ALL") == "1"
    topic = os.environ.get("NTFY_TOPIC", "")
    if not dry and not topic:
        sys.exit("NTFY_TOPIC is not set")
    path = os.environ.get("STATE_FILE", "state/seen.json")
    polls = int(os.environ.get("POLLS", "2"))
    gap = int(os.environ.get("POLL_GAP", "150"))

    state = None if show_all else load_state(path)
    seeding = state is None
    state = state or {"seen": {}, "heartbeat": ""}
    now = datetime.now(timezone.utc)

    token = ebay_token(cid, secret)
    sent = 0
    for i in range(polls):
        if i:
            time.sleep(gap)
        now = datetime.now(timezone.utc)
        items = {}
        for q in QUERIES:
            try:
                for it in ebay_search(token, q):
                    items[it["itemId"]] = it
            except urllib.error.HTTPError as e:
                print(f"search failed ({e.code}): {q[:40]}", file=sys.stderr)
        auctions = state.setdefault("auctions", {})     # matching auctions: id -> end time
        ending_sent = state.setdefault("ending_sent", {})

        def alert(it, c, ending=False):
            nonlocal sent
            payload = notify(topic, it, c, dry, ending)
            if dry:
                pass
            elif is_quiet(now):
                state.setdefault("held", []).append(payload)  # sent when quiet hours end
            else:
                send(payload)
            sent += 1

        for iid, it in items.items():
            is_auction = "AUCTION" in it.get("buyingOptions", [])
            if iid not in state["seen"]:
                state["seen"][iid] = now.isoformat(timespec="seconds")
                created = parse_time(it.get("itemCreationDate", ""))
                # On first run (or lost state) only alert for very fresh listings, to avoid a flood.
                max_age = timedelta(minutes=30) if seeding else timedelta(days=2)
                fresh = show_all or not created or now - created <= max_age
                # Older auctions are still checked, so they can get the "ending soon" alert.
                if fresh or is_auction:
                    c = check(token, it)
                    if c and is_auction:
                        auctions[iid] = it.get("itemEndDate", "")
                    if c and fresh:
                        alert(it, c)
            # Second alert for a matching auction near its end, if the bid is still under the limit.
            end = parse_time(auctions.get(iid, ""))
            if end and iid not in ending_sent and timedelta(0) < end - now <= AUCTION_SOON:
                ending_sent[iid] = auctions[iid]
                c = classify(it)
                if c:
                    alert(it, c, ending=True)
        if show_all:
            break
        if not dry:
            save_state(path, state)

    # Forget listings after 30 days.
    cutoff = now - timedelta(days=30)
    state["seen"] = {k: v for k, v in state["seen"].items() if (parse_time(v) or now) > cutoff}
    for key in ("auctions", "ending_sent"):   # forget auctions a day after they end
        state[key] = {k: v for k, v in state.get(key, {}).items()
                      if (parse_time(v) or now) > now - timedelta(days=1)}

    quiet = is_quiet(now)
    held_sent = 0
    if not dry and not quiet and state.get("held"):
        held_sent = send_held(topic, state)

    # Daily heartbeat in the morning (and never during quiet hours, if they're set).
    uk = uk_time(now)
    today = uk.date().isoformat()
    if not dry and not quiet and uk.hour >= HEARTBEAT_HOUR and state.get("heartbeat") != today:
        state["heartbeat"] = today
        send({"topic": topic, "title": "RAM watcher running", "priority": 1, "tags": ["white_check_mark"],
              "message": f"Tracking {len(state['seen'])} listings. {held_sent} overnight alert(s) delivered."})
    if not dry:
        save_state(path, state)
    print(f"done: {sent} match(es){' held for morning' if quiet else ''}, {held_sent} overnight sent, "
          f"{len(state['seen'])} listings tracked, seeding={seeding}")


def classify_file(path):
    """Run the title rules over saved search results, without calling eBay."""
    with open(path, encoding="utf-8") as f:
        items = json.load(f)
    if isinstance(items, dict):
        items = items.get("itemSummaries", [])
    hits = 0
    for it in items:
        c = classify(it)
        if c:
            hits += 1
            notify("", it, c, True)
    print(f"{hits} of {len(items)} listings would alert (before item-specifics check)")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        send({"topic": os.environ["NTFY_TOPIC"], "title": "⭐ Test alert", "priority": 5,
              "message": "If you see this, RAM alerts work.", "click": "https://www.ebay.co.uk"})
        print("test notification sent")
    elif len(sys.argv) > 2 and sys.argv[1] == "classify":
        classify_file(sys.argv[2])
    else:
        run()
