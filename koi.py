#!/usr/bin/env python3
"""
koi: watches a few web pages and pings you when something new shows up.

Config comes from the KOI_CONFIG environment variable (a JSON string, kept
as a repo secret) or, locally, from config.json. See config.example.json.

Notifier environment variables (all optional, use at least one):
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
  DISCORD_WEBHOOK_URL
  WHATSAPP_PHONE + WHATSAPP_APIKEY   (CallMeBot)

Flags:
  --dry-run              print matches, send nothing, don't update seen.json
  --seed                 remember everything currently visible, send nothing
  --verbose              print matched titles (never use in public CI logs)
  --file NAME=PATH       read source NAME from a saved local file (repeatable)

Windows marked "remote": true only keep posts open to where you live (see remote_places / remote_title_block
in the config).

Health: health.json (fingerprinted, counts only) tracks failures per window.
A window that fails `warn_after` checks in a row (default 6) gets a Telegram
warning, then a note when it recovers. A summary of the previous day is sent
after `summary_hour` local time (default 8).
"""

import argparse
import base64
import gzip
import hashlib
import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

import feedparser
import requests

from db import Database
import oracle

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SEEN_PATH = ROOT / "seen.json"
HEALTH_PATH = ROOT / "health.json"
SEEN_LIMIT = 50000   # posts remembered; posts a site still lists are never the ones forgotten
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
LOCAL_TZ = timedelta(hours=5, minutes=30)


# ---------- helpers ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def load_config():
    raw = (os.getenv("KOI_CONFIG") or "").strip()
    if raw.startswith("gz:"):   # compressed config (gzip + base64), so a big config fits in a 48 KB secret
        try:
            raw = gzip.decompress(base64.b64decode(raw[3:])).decode("utf-8")
        except (ValueError, OSError) as exc:
            sys.exit(f"KOI_CONFIG could not be unpacked ({type(exc).__name__})")
    if raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            sys.exit(f"KOI_CONFIG is not valid JSON (line {exc.lineno}, col {exc.colno})")
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        sys.exit("No config. Set the KOI_CONFIG secret, or create config.json from config.example.json.")
    return cfg


def fingerprint(item_id):
    """Store hashes, not links, so the public seen.json reveals nothing."""
    return hashlib.sha256(item_id.encode("utf-8")).hexdigest()[:20]


def strip_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def contains_any(text, words):
    """Words found in text. "data + analyst" means both words, in any order ("Analyst - Data" matches)."""
    t = (text or "").lower()
    hits = []
    for w in words:
        w = w.lower()
        parts = [p.strip() for p in w.split(" + ")] if " + " in w else [w]
        # word-boundary match so short tokens like "qa" don't match inside words
        if all(re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", t) for p in parts if p):
            hits.append(w)
    return hits


def names_any(text, words):
    """Like contains_any, but an ALL-CAPS entry ("US", "UK", "EU") only matches in capitals,
    so "US" catches "Data Engineer (US)" without catching "join us"."""
    caps = [w for w in words if w.isupper()]
    found = [w for w in caps if re.search(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])", text or "")]
    return found + contains_any(text, [w for w in words if not w.isupper()])


def fetch(url, method="GET", json_body=None, params=None, headers=None):
    """HTTP or a local file path (for offline tests). Returns bytes."""
    if url and Path(url).exists():
        return Path(url).read_bytes()
    resp = requests.request(method, url, json=json_body, params=params, timeout=20,
                            headers=headers if headers is not None else {"User-Agent": USER_AGENT, "Accept-Language": "en"})
    resp.raise_for_status()
    return resp.content


def load_relay():
    """Helpers on other networks (notes 'relay', 'relay2', ... in the database: {"url", "key", "headers"}),
    tried in order when a site shuts its door."""
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not db:
        return []
    try:
        found = [db.note(k) for k in ("relay", "relay2", "relay3", "relay4")]
        return [r for r in found if r and (r.get("url") or r.get("template"))]
    except Exception:
        return []
    finally:
        db.close()


SHUT = (403, 429, 503, 520, 521, 522, 523, 524, 525, 526)   # refused, rate-limited, or the shield in front failed


def via_relay(relay, url):
    """Ask one relay for a page. Own relays take ?k=&u=; public readers use a URL template."""
    if relay.get("template"):
        return requests.get(relay["template"].replace("{u}", url), headers=relay.get("headers") or {}, timeout=40)
    return requests.get(relay["url"], params={"k": relay["key"], "u": url},
                        headers=relay.get("headers") or {}, timeout=40)


def fetch_or_relay(url, relays, method="GET", json_body=None, params=None, used=None):
    """Fetch normally; if a plain GET is refused or can't connect, ask each relay in turn."""
    if isinstance(relays, dict):
        relays = [relays]
    try:
        return fetch(url, method=method, json_body=json_body, params=params)
    except (requests.HTTPError, requests.ConnectionError, requests.Timeout) as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if method != "GET" or params or (code is not None and code not in SHUT):
            raise
        last = exc
    # some shields only dislike browser-looking visitors from data centres: knock plainly first
    for greeting in ({}, {"User-Agent": "UniversalFeedParser/6.0 +https://github.com/kurtmckee/feedparser"}):
        try:
            body = fetch(url, headers=greeting)
            if used is not None:
                used.append(0)
            return body
        except (requests.HTTPError, requests.ConnectionError, requests.Timeout) as exc:
            last = exc
    if not relays:
        # a site that said "too many" or "not now" often lets the same visitor in a little later
        resp = getattr(last, "response", None)
        if resp is not None and resp.status_code in (403, 429, 503):
            wait = resp.headers.get("Retry-After", "")
            time.sleep(min(int(wait), 30) if wait.isdigit() else 15)
            try:
                body = fetch(url)
                if used is not None:
                    used.append(0)
                return body
            except (requests.HTTPError, requests.ConnectionError, requests.Timeout) as exc:
                last = exc
        raise last
    for i, relay in enumerate(relays, 1):
        try:
            resp = via_relay(relay, url)
            resp.raise_for_status()
            checked = relay.get("expect_hosts")   # the content check is only meant for some sites
            if relay.get("expect") and (not checked or any(h in url for h in checked)) \
                    and relay["expect"] not in resp.text[:500]:
                raise requests.HTTPError(f"relay {i} returned something else", response=resp)
            if used is not None:
                used.append(i)
            return resp.content
        except requests.RequestException as exc:
            last = exc
    raise last


def slug_title(url):
    """'.../careers/283/2026-09-account-manager-sri-lanka' -> 'Account Manager Sri Lanka'"""
    seg = [x for x in urlparse(url).path.split("/") if x]
    while len(seg) > 1 and seg[-1].isdigit():                  # ".../housekeeping-staff/10085"
        seg.pop()
    slug = seg[-1] if seg else ""
    slug = re.sub(r"^\d{4}-\d{2}-", "", slug)                 # leading 2026-09-
    slug = re.sub(r"(-ref-?\d+|-copy|-\d{1,2})$", "", slug, flags=re.I)
    words = re.sub(r"[-_]+", " ", slug).strip()
    return " ".join(w if w.isupper() and len(w) > 1 else w.capitalize() for w in words.split())


def new_item(name, src, *, id, title, link, place="", kind="", published=None, body="", closing="", org="",
             company=True):
    """company=False for job boards (many employers); True for one company's own careers feed."""
    return {"id": id, "source": name, "company": company, "title": title.strip(),
            "org": org or src.get("org") or src.get("label", name),
            "place": place or src.get("place", ""), "kind": kind or "", "closing": closing,
            "link": link, "published": published, "body": body or ""}


def epoch_ms(v):
    try:
        return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc)
    except (TypeError, ValueError):
        return None


def epoch_s(v):
    try:
        return datetime.fromtimestamp(int(float(v)), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def iso(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        try:
            return datetime.strptime(str(v)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


# ---------- source type: rss ----------

def labelled_field(text, label, all_labels):
    others = "|".join(re.escape(l) for l in all_labels)
    m = re.search(rf"{re.escape(label)}:\s*(.+?)(?=\s+(?:{others}):|$)", text)
    return m.group(1).strip() if m else ""


def read_rss(name, src, get):
    feed = feedparser.parse(get(src["url"]))
    if feed.bozo and not feed.entries:
        raise ValueError("feed could not be parsed")
    labels = src.get("field_labels", {})  # e.g. {"org": "Company", "place": "Location", "kind": "Type"}
    all_labels = list(labels.values()) + src.get("extra_labels", [])
    items = []
    for entry in feed.entries:
        raw = entry.content[0].get("value", "") if entry.get("content") else entry.get("summary", "")
        body = strip_html(raw)
        published = None
        if entry.get("published_parsed"):
            published = datetime.fromtimestamp(time.mktime(entry.published_parsed), tz=timezone.utc)
        title = html.unescape(entry.get("title", "")).strip()
        if src.get("title_strip"):   # e.g. "^\\([^)]*\\)\\s*" drops a "(LKA-Colombo) " prefix
            title = re.sub(src["title_strip"], "", title, flags=re.I).strip()
        title_org = ""
        sep = src.get("title_org_sep")   # feeds whose titles read "Org: Title" (We Work Remotely uses ": ")
        if sep and sep in title:
            title_org, title = (x.strip() for x in title.split(sep, 1))
        org = labelled_field(body, labels["org"], all_labels) if "org" in labels else ""
        org = org or title_org or src.get("org") or entry.get("author", "") or (src.get("label") if src.get("company") else "")
        if org:  # titles look like "Thing at Org": keep just the thing
            title = re.sub(rf"\s+at\s+{re.escape(org)}\s*$", "", title, flags=re.I)
        place = labelled_field(body, labels["place"], all_labels) if "place" in labels else ""
        if not place and src.get("place_tag"):   # a feed's own element, e.g. <region>Anywhere in the World</region>
            place = strip_html(str(entry.get(src["place_tag"]) or ""))
        items.append({
            "id": entry.get("id") or entry.get("link"),
            "source": name,
            "company": bool(src.get("company")),
            "title": title,
            "org": org,
            "place": place or src.get("place") or (strip_html(entry.get("description", "")).split(":", 1)[-1].strip()[:80] if labels else ""),
            "kind": labelled_field(body, labels["kind"], all_labels) if "kind" in labels
                    else strip_html(str(entry.get(src["kind_tag"]) or "")) if src.get("kind_tag") else "",
            "closing": "",
            "link": entry.get("link", ""),
            "published": published,
            "body": body,
        })
    return items


# ---------- source type: table (rows with a JS onclick holding link params) ----------

def read_table(name, src, get):
    page = get(src["url"]).decode("utf-8", errors="replace")
    row_re = re.compile(
        rf"<tr id=\"tr\d+\"\s+onclick=\"{re.escape(src['onclick_fn'])}\('(\d+)','([^']*)','([^']*)','([^']*)'[^\"]*\">(.*?)</tr>",
        re.S,
    )
    items = []
    for rid, ac, jc, ec, row in row_re.findall(page):
        row = re.sub(r"<!--.*?-->", "", row, flags=re.S)
        t = re.search(r"<h2>\s*<span>(.*?)</span>", row, re.S)
        o = re.search(r"<h1>(.*?)</h1>", row, re.S)
        cells = [strip_html(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        # cells: [#, ref, title+org, description, opened, closes, place]
        title = strip_html(t.group(1)) if t else ""
        title = re.sub(r"\s*\(\d+\)\s*$", "", title).lstrip(".?� -").strip()
        opened = cells[4] if len(cells) > 4 else ""
        try:
            published = datetime.strptime(opened, "%a %b %d %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            published = None
        items.append({
            "id": f"{src.get('id_prefix', name)}:{jc}",   # same id_prefix on several windows of one site: one alert per ad
            "source": name,
            "title": title,
            "org": strip_html(o.group(1)).lstrip("?� ").strip() if o else "",
            "place": cells[6] if len(cells) > 6 else "",
            "kind": "",
            "closing": cells[5] if len(cells) > 5 else "",
            "link": src["link_template"].format(rid=rid, ac=ac, jc=jc, ec=ec),
            "published": published,
            "body": cells[3] if len(cells) > 3 else "",
        })
    return items


# ---------- company sources: hiring-system feeds ----------

def read_lever(name, src, get):
    data = json.loads(get(f"https://api.lever.co/v0/postings/{src['company']}?mode=json"))
    return [new_item(name, src, id=f"lever:{j['id']}", title=j.get("text", ""), link=j.get("hostedUrl", ""),
                     place=(j.get("categories") or {}).get("location", ""),
                     kind=(j.get("categories") or {}).get("commitment", ""),
                     published=epoch_ms(j.get("createdAt")), body=j.get("descriptionPlain", ""))
            for j in data]


def read_workable(name, src, get):
    data = json.loads(get(f"https://apply.workable.com/api/v1/widget/accounts/{src['company']}"))
    return [new_item(name, src, id=f"workable:{j.get('shortcode') or j.get('url')}", title=j.get("title", ""),
                     link=j.get("url") or j.get("shortlink", ""),
                     place=", ".join(x for x in (j.get("city"), j.get("country")) if x),
                     kind=j.get("employment_type", ""), published=iso(j.get("published_on")))
            for j in data.get("jobs", [])]


def read_smartrecruiters(name, src, get):
    url = f"https://api.smartrecruiters.com/v1/companies/{src['company']}/postings?limit=100"
    if src.get("country"):
        url += f"&country={src['country']}"
    data = json.loads(get(url))
    out = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        out.append(new_item(name, src, id=f"sr:{j['id']}", title=j.get("name", ""),
                            link=f"https://jobs.smartrecruiters.com/{src['company']}/{j['id']}",
                            place=", ".join(x for x in (loc.get("city"), (loc.get("country") or "").upper()) if x),
                            kind=(j.get("typeOfEmployment") or {}).get("label", ""),
                            published=iso(j.get("releasedDate"))))
    return out


def read_workday(name, src, get):
    host, tenant, site = src["host"], src["tenant"], src["site"]
    base = src.get("link_base", f"https://{host}/{site}")   # myworkdaysite.com hosts use /recruiting/<tenant>/<site>
    posts, offset = [], 0
    while True:  # Workday pages 20 at a time
        body = {"limit": 20, "offset": offset, "searchText": src.get("search", ""), "appliedFacets": src.get("facets", {})}
        data = json.loads(get(f"https://{host}/wday/cxs/{tenant}/{site}/jobs", method="POST", json_body=body))
        page = data.get("jobPostings", [])
        posts += page
        offset += 20
        if len(page) < 20 or offset >= min(int(data.get("total") or 0), int(src.get("max", 100))):
            break
    return [new_item(name, src, id=f"wd:{j.get('externalPath')}", title=j.get("title", ""),
                     link=f"{base}{j.get('externalPath', '')}", place=j.get("locationsText", ""))
            for j in posts]


def dig(obj, path):
    """'data.jobs.0.title' -> value; '' -> obj. Lists of strings are joined."""
    for part in [p for p in (path or "").split(".") if p]:
        if isinstance(obj, list):
            obj = obj[int(part)] if part.isdigit() and int(part) < len(obj) else None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    return obj


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).lstrip("-")


def fill(template, row):
    """'https://x/jobs/{id}/{title|slug}' with values from the row (dot paths allowed)."""
    def one(m):
        path, _, how = m.group(1).partition("|")
        val = dig(row, path)
        val = "" if val is None else val
        return slugify(val) if how == "slug" else str(val)
    return re.sub(r"\{([^}]+)\}", one, template)


def embedded_json(page, how):
    """Job data that a page carries inside itself: Next.js, Inertia, or a hidden input."""
    text = page.decode("utf-8", "replace") if isinstance(page, bytes) else page
    if how == "next":
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
        return json.loads(m.group(1)) if m else {}
    if how == "inertia":
        m = re.search(r'data-page="([^"]+)"', text)
        return json.loads(html.unescape(m.group(1))) if m else {}
    if how.startswith("input:"):
        m = re.search(rf'<input[^>]*\bid="{re.escape(how[6:])}"[^>]*>', text) or \
            re.search(rf'<input[^>]*\bvalue="[^"]*"[^>]*\bid="{re.escape(how[6:])}"', text)
        v = m and re.search(r'value="([^"]*)"', m.group(0))
        return json.loads(html.unescape(v.group(1))) if v else []
    if how.startswith("var:"):        # a script that sets a variable, e.g. "var:window.initialData"
        m = re.search(re.escape(how[4:]) + r"\s*=\s*", text)
        return json.JSONDecoder().raw_decode(text[m.end():])[0] if m else {}
    raise ValueError(f"unknown embedded kind {how}")


def read_json(name, src, get):
    """Any JSON job feed. Config: url, method, body, items (path to the list), title, id,
    link (field path) or link_template, place (path or template), published (path), kind (path),
    org_field (path to each job's company, for boards with many employers), closing_field (path),
    board (true for a job board, so the company-page title rule doesn't apply)."""
    raw = get(src["url"], method=src.get("method", "GET"), json_body=src.get("body"))
    data = embedded_json(raw, src["embedded"]) if src.get("embedded") else json.loads(raw)
    rows = dig(data, src.get("items", "")) or []
    if isinstance(rows, dict):
        rows = list(rows.values())
    out = []
    for r in rows:
        title = dig(r, src.get("title", "title"))
        if not title:
            continue
        link = fill(src["link_template"], r) if src.get("link_template") else dig(r, src.get("link", "url")) or ""
        link = urljoin(src["url"], str(link)) if link else src.get("page", src["url"])
        place = src.get("place_field") and (fill(src["place_field"], r) if "{" in src["place_field"]
                                            else dig(r, src["place_field"]))
        if isinstance(place, list):
            place = ", ".join(str(x.get("name", x) if isinstance(x, dict) else x) for x in place)
        rid = dig(r, src.get("id", "id")) or link or title
        out.append(new_item(name, src, id=f"json:{name}:{rid}", title=strip_html(str(title)), link=link,
                            place=str(place or ""), kind=str(dig(r, src["kind"]) or "") if src.get("kind") else "",
                            published=iso(dig(r, src["published"])) if src.get("published") else None,
                            body=strip_html(str(dig(r, src["body_field"]) or ""))[:3000] if src.get("body_field") else "",
                            org=strip_html(str(dig(r, src["org_field"]) or "")) if src.get("org_field") else "",
                            closing=str(dig(r, src["closing_field"]) or "")[:10] if src.get("closing_field") else "",
                            company=not src.get("board")))
    return out


def read_recruiterbox(name, src, get):
    data = json.loads(get(f"https://jsapi.recruiterbox.com/v1/openings?client_name={src['company']}&limit=100"))
    out = []
    for j in data.get("objects", []):
        loc = j.get("location") or {}
        out.append(new_item(name, src, id=f"rbox:{j['id']}", title=j.get("title", ""),
                            link=j.get("hosted_url", ""),
                            place=", ".join(x for x in (loc.get("city"), loc.get("state"), loc.get("country")) if x),
                            kind=(j.get("position_type") or "").replace("_", " "),
                            body=strip_html(j.get("description", ""))))
    return out


def read_greenhouse(name, src, get):
    data = json.loads(get(f"https://boards-api.greenhouse.io/v1/boards/{src['company']}/jobs?content=true"))
    return [new_item(name, src, id=f"gh:{j['id']}", title=j.get("title", ""), link=j.get("absolute_url", ""),
                     place=(j.get("location") or {}).get("name", ""),
                     published=iso(j.get("first_published") or j.get("updated_at")),   # first_published: re-listed evergreen posts stay old
                     body=strip_html(html.unescape(j.get("content") or ""))[:3000], org=j.get("company_name") or "")
            for j in data.get("jobs", [])]


def read_ashby(name, src, get):
    data = json.loads(get(f"https://api.ashbyhq.com/posting-api/job-board/{src['company']}"))
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        places = [j.get("location") or ""] + [s.get("location") or "" for s in j.get("secondaryLocations") or []]
        out.append(new_item(name, src, id=f"ashby:{j['id']}", title=j.get("title", ""),
                            link=j.get("jobUrl") or j.get("applyUrl", ""), place="; ".join(p for p in places if p),
                            kind=re.sub(r"(?<=[a-z])(?=[A-Z])", "-", j.get("employmentType") or ""),   # FullTime -> Full-Time
                            published=iso(j.get("publishedAt")), body=(j.get("descriptionPlain") or "")[:3000]))
    return out


# ---------- job boards with an API: Sri Lanka (XpressJobs) and remote work ----------

def read_xpressjobs(name, src, get):
    """XpressJobs (xpress.jobs): the newest posts in every category, from the site's own search API."""
    q = {"page": 1, "pageSize": int(src.get("max", 100)), "sortBy": "JobId DESC"}
    if src.get("search"):
        q["keyword"] = src["search"]
    out = []
    for j in json.loads(get("https://xpress.jobs/api/jobs/searchJobs?" + urlencode(q))) or []:
        title, org = (j.get("jobTitle") or "").strip(), (j.get("organizationName") or "").strip()
        if not title or not j.get("jobId"):
            continue
        place = re.sub(r"\s+", " ", j.get("locations") or "").strip(" ,")
        if j.get("remote"):
            place = f"{place} · work from home/hybrid" if place else "Work from home/hybrid"
        out.append(new_item(name, src, id=f"xpress:{j['jobId']}", title=title,
                            link=f"https://xpress.jobs/jobs/view/{j['jobId']}/{slugify(title + '-' + org).strip('-')}",
                            place=place, kind=j.get("jobType") or "", body=strip_html(j.get("overview") or ""),
                            closing=str(j.get("expiryDateOnWebsite") or "")[:10], org=org, company=False))
    return out


def countries_place(names, home="Sri Lanka", show=3):
    """[] -> 'Worldwide'; a long list that includes home -> 'Sri Lanka + 39 more countries'."""
    names = [n for n in names or [] if isinstance(n, str) and n]
    if not names:
        return "Worldwide"
    if len(names) <= show:
        return ", ".join(names)
    if home in names:
        return f"{home} + {len(names) - 1} more countries"
    return f"{', '.join(names[:show])} + {len(names) - show} more"


def read_himalayas(name, src, get):
    """Himalayas remote-job search. "country" (default LK) keeps only jobs open to people living there,
    worldwide ones included. Link and source are Himalayas', as their API terms ask."""
    q = {"q": src.get("search", ""), "country": src.get("country", "LK"), "sort": "recent"}
    if src.get("hide_ai_training", True):
        q["ai_training"] = "hide"      # data-labelling / AI-tutoring gigs
    for k in ("seniority", "employment_type"):
        if src.get(k):
            q[k] = src[k]
    data = json.loads(get("https://himalayas.app/jobs/api/search?" + urlencode(q)))
    out = []
    for j in data.get("jobs", []):
        kind = " · ".join(x for x in (j.get("employmentType") or "", "/".join(j.get("seniority") or [])) if x)
        out.append(new_item(name, src, id=f"him:{j.get('guid') or j.get('applicationLink')}", title=j.get("title", ""),
                            link=j.get("applicationLink") or j.get("guid", ""),
                            place=countries_place(j.get("locationRestrictions"), src.get("home", "Sri Lanka")),
                            kind=kind, published=epoch_s(j.get("pubDate")),
                            body=strip_html(f"{j.get('excerpt') or ''} {j.get('description') or ''}")[:3000],
                            org=j.get("companyName") or "", company=False))
    return out


def read_jobicy(name, src, get):
    """Jobicy remote jobs from the last 7 days. geo / industry / tag narrow it (jobicy.com/api/jobs?get=locations)."""
    q = {"count": int(src.get("max", 100)), "geo": src.get("geo", "anywhere,apac"),
         "industry": src.get("industry", "data-science,engineering")}
    q = {k: v for k, v in q.items() if v != ""}   # "industry": "" = every industry
    if src.get("tag"):
        q["tag"] = src["tag"]
    data = json.loads(get("https://jobicy.com/api/jobs?" + urlencode(q)))
    out = []
    for j in data.get("jobs", []):
        kind = " · ".join(x for x in (", ".join(j.get("jobType") or []), j.get("jobLevel") or "") if x and x != "Any")
        out.append(new_item(name, src, id=f"jobicy:{j['id']}", title=html.unescape(j.get("jobTitle") or ""),
                            link=j.get("url", ""), place=re.sub(r"\s*,\s*", ", ", j.get("jobGeo") or ""), kind=kind,
                            published=iso(j.get("pubDate")),
                            body=strip_html(f"{j.get('jobExcerpt') or ''} {j.get('jobDescription') or ''}")[:3000],
                            org=html.unescape(j.get("companyName") or ""), company=False))
    return out


def read_remoteok(name, src, get):
    """Remote OK's public feed: the newest ~100 jobs (the first element is their legal notice)."""
    data = json.loads(get("https://remoteok.com/api" + (f"?tag={src['tag']}" if src.get("tag") else "")))
    return [new_item(name, src, id=f"rok:{j['id']}", title=html.unescape(j.get("position") or ""),
                     link=j.get("url") or f"https://remoteok.com/remote-jobs/{j['id']}", place=j.get("location") or "",
                     published=iso(j.get("date")), body=strip_html(j.get("description") or "")[:3000],
                     org=html.unescape(j.get("company") or ""), company=False)
            for j in data if isinstance(j, dict) and j.get("id") and j.get("position")]


def read_remotive(name, src, get):
    """Remotive's public feed: a small sample, 24 hours late. They ask for at most 4 visits a day."""
    q = {k: src[k] for k in ("category", "search") if src.get(k)}
    data = json.loads(get("https://remotive.com/api/remote-jobs" + (f"?{urlencode(q)}" if q else "")))
    return [new_item(name, src, id=f"remotive:{j['id']}", title=html.unescape(j.get("title") or ""), link=j.get("url", ""),
                     place=j.get("candidate_required_location") or "", kind=(j.get("job_type") or "").replace("_", " "),
                     published=iso(j.get("publication_date")), body=strip_html(j.get("description") or "")[:3000],
                     org=j.get("company_name") or "", company=False)
            for j in data.get("jobs", [])]


# ---------- company sources: careers pages ----------

GENERIC_TEXT = re.compile(r"^(read more|view more|view|more|apply|apply now|find out more|more details|details|"
                          r"learn more|see more|view job|view details)?$", re.I)


def page_jobpostings(page):
    """schema.org JobPosting objects embedded as JSON-LD (what Google for Jobs reads)."""
    found = []
    for m in re.finditer(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            stack = [json.loads(m.group(1).strip())]
        except ValueError:
            continue
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack += x
            elif isinstance(x, dict):
                t = x.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    found.append(x)
                stack += [v for v in x.values() if isinstance(v, (list, dict))]
    return found


def read_jsonld(name, src, get):
    page = get(src["url"]).decode("utf-8", errors="replace")
    out = []
    for j in page_jobpostings(page):
        loc = j.get("jobLocation") or {}
        loc = loc[0] if isinstance(loc, list) and loc else loc
        addr = (loc.get("address") or {}) if isinstance(loc, dict) else {}
        place = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressCountry")) if isinstance(x, str) and x)
        link = j.get("url") or src["url"]
        out.append(new_item(name, src, id=f"ld:{link}#{j.get('title', '')}", title=strip_html(j.get("title", "")),
                            link=link, place=place, kind=str(j.get("employmentType") or ""),
                            published=iso(j.get("datePosted")), body=strip_html(j.get("description", ""))[:3000],
                            closing=str(j.get("validThrough") or "")[:10]))
    return out


def read_links(name, src, get):
    """Job links on a careers page, picked out by a URL pattern from the config."""
    page = get(src["url"]).decode("utf-8", errors="replace")
    pattern = re.compile(src["pattern"], re.I)
    cut = re.compile(src["title_cut"], re.I) if src.get("title_cut") else None
    by_link = {}
    for m in re.finditer(r"<a\b[^>]*?href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page, re.S | re.I):
        href = urljoin(src["url"], html.unescape(m.group(1)).strip())
        if not pattern.search(href):
            continue
        u = urlparse(href)
        link = urlunparse(u._replace(query="", fragment="")) if src.get("drop_query", True) else href
        text = strip_html(m.group(2))
        if not text:                    # a card whose whole area is one empty link: its label names the job
            label = re.search(r"""\b(?:aria-label|title)=["']([^"']+)["']""", m.group(0)[:m.group(0).find(">") + 1], re.I)
            text = html.unescape(label.group(1)).strip() if label else ""
        if cut and text:
            text = cut.split(text)[0].strip(" -–|·")
        prev = by_link.get(link, "")
        if len(text) > len(prev) and not GENERIC_TEXT.match(text):
            by_link[link] = text
        else:
            by_link.setdefault(link, prev)
    out = []
    for link, text in by_link.items():
        title = slug_title(link) if src.get("title_from") == "slug" or not text or GENERIC_TEXT.match(text) else text
        if src.get("title_strip"):
            title = re.sub(src["title_strip"], "", title, flags=re.I).strip()
        out.append(new_item(name, src, id=f"link:{link}", title=title, link=link,
                            body=text if src.get("title_from") == "slug" else ""))
    return out


def read_rooster(name, src, get):
    """Every company's careers page on Rooster (rooster.jobs), `batch` companies per request. Companies are
    numbered from 1 and new ones join at the end, so it reads on until two batches in a row are unused."""
    url = src.get("url", "https://api.rooster.jobs/integration/graphql")
    size = int(src.get("batch", 100))
    out, start, unused = [], 1, 0
    while unused < 2 and start <= int(src.get("max_id", 20000)):
        fields = " ".join(f"c{i}: fetchOneCompanyPublic(id: {i}) {{ name activeJobs {{ id title location jobType }} }}"
                          for i in range(start, start + size))
        data = json.loads(get(url, method="POST", json_body={"query": "{ " + fields + " }"})).get("data") or {}
        found = [c for c in data.values() if c]
        unused = 0 if found else unused + 1
        for c in found:
            for j in c.get("activeJobs") or []:
                if j.get("title") and j.get("id"):
                    out.append(new_item(name, src, id=f"rooster:{j['id']}", title=j["title"],
                                        link=f"https://boards.rooster.jobs/jobs/{j['id']}",
                                        place=j.get("location") or "", kind=j.get("jobType") or "",
                                        org=(c.get("name") or "").strip(), company=False))
        start += size
    return out


READERS = {"rss": read_rss, "table": read_table, "lever": read_lever, "workable": read_workable,
           "smartrecruiters": read_smartrecruiters, "workday": read_workday, "recruiterbox": read_recruiterbox, "json": read_json,
           "jsonld": read_jsonld, "links": read_links, "greenhouse": read_greenhouse, "ashby": read_ashby,
           "xpressjobs": read_xpressjobs, "himalayas": read_himalayas, "jobicy": read_jobicy, "remoteok": read_remoteok,
           "remotive": read_remotive, "rooster": read_rooster}
COMPANY_TYPES = {"lever", "workable", "smartrecruiters", "workday", "recruiterbox", "json", "jsonld", "links",
                 "greenhouse", "ashby"}


def due(name, src, now_min, step=30):
    """Is this window due this run? `step` is how often runs happen ("run_every_min", matching the
    workflow's cron). Slower windows are staggered so they don't all go at once."""
    every = int(src.get("every_min", 60 if src["type"] in COMPANY_TYPES or src.get("company") else step))
    if every <= step:
        return True
    offset = (int(fingerprint(name), 16) % max(1, every // step)) * step
    return (now_min - offset) % every < step


# Remote windows ("remote": true) keep a post only if its place opens it to where you live...
DEFAULT_REMOTE_PLACES = ["worldwide", "anywhere", "global", "globally", "asia", "apac", "asia pacific", "asia-pacific",
                         "south asia"]   # add your own country in the config's remote_places
# ...and its title doesn't tie it to somewhere else ("Data Engineer (US)"). ALL-CAPS entries match only in capitals.
DEFAULT_REMOTE_TITLE_BLOCK = [
    "US", "USA", "U.S.", "UK", "EU", "EMEA", "LATAM", "AMER", "NA", "EST", "PST", "CET",
    "united states", "america", "americas", "canada", "europe", "european", "united kingdom", "germany", "france",
    "spain", "portugal", "netherlands", "poland", "ireland", "italy", "sweden", "switzerland", "brazil", "mexico",
    "argentina", "colombia", "australia", "new zealand", "india", "pakistan", "bangladesh", "philippines", "indonesia",
    "vietnam", "thailand", "malaysia", "singapore", "japan", "korea", "china", "taiwan", "hong kong", "uae", "dubai",
    "saudi", "israel", "turkey", "egypt", "nigeria", "kenya", "south africa"]


def open_to_you(item, cfg):
    """For remote windows: is this post open to someone living in Sri Lanka (or wherever remote_places says)?"""
    ok = cfg.get("remote_places") or DEFAULT_REMOTE_PLACES
    if not names_any(item["place"], ok):          # "USA Only", "Europe", "Philippines", or nothing said: skip
        return False
    title = item["title"]
    return not names_any(title, cfg.get("remote_title_block") or DEFAULT_REMOTE_TITLE_BLOCK) or bool(names_any(title, ok))


def location_ok(item, src, cfg=None):
    if src.get("remote") and not open_to_you(item, cfg or {}):
        return False
    want = src.get("location_any")
    if not want:
        return True
    place = "" if item["place"] == src.get("place") else item["place"]  # ignore the config's default place
    if src.get("location_strict"):    # the job's own location field only (an ad's text can mention home office)
        return bool(contains_any(place, want))
    hay = " ".join([place, item["title"], item["body"][:400], re.sub(r"[-_/]", " ", item["link"])])
    return bool(contains_any(hay, want))


# ---------- filtering ----------

ROLE_WORDS = ["analyst", "analysts", "engineer", "engineers", "scientist", "scientists", "developer", "developers",
              "intern", "interns", "internship", "trainee", "trainees", "associate", "executive", "specialist",
              "consultant", "officer", "programmer", "researcher", "statistician", "apprentice", "graduate", "fresher",
              "architect", "manager", "lead", "head", "director"]


def matches(item, cfg):
    title = item["title"]
    if not contains_any(title, cfg["title_include"]):
        return False, []
    # a source can be narrowed to some of the wanted titles (e.g. remote boards: software roles only)
    src = (cfg.get("sources") or {}).get(item.get("source")) or {}
    only = src.get("title_any") or (cfg.get("remote_title_any") if src.get("remote") else None)
    if only and not contains_any(title, only):
        return False, []
    # company pages list every department, so their titles must also name tech work
    if item.get("company") and cfg.get("company_title_require") and \
            not contains_any(title, cfg["company_title_require"]):
        return False, []
    if contains_any(title, cfg.get("title_exclude", [])):
        return False, []
    # For "A / B" or "A | B" titles, keep it if any option is wanted and not too senior. With several options,
    # the wanted one must name a role itself, so "AI / ML Engineering Lead" or "Manager - Data / Governance Team"
    # aren't saved by the bare "AI" or "Governance Team" part.
    options = [a for a in re.split(r"\s[/|]\s|\s*\|\s*", title) if a.strip()]
    if not any(contains_any(a, cfg["title_include"]) and
               not contains_any(a, cfg.get("seniority_exclude", [])) and
               (len(options) == 1 or contains_any(a, cfg.get("role_words") or ROLE_WORDS))
               for a in options):
        return False, []
    if contains_any(item["body"], cfg.get("body_exclude", [])):
        return False, []
    places = cfg.get("allowed_locations") or []
    if places and item["place"] and not contains_any(item["place"], places):
        return False, []
    max_age = cfg.get("max_age_days")
    if max_age and item["published"]:
        if (datetime.now(timezone.utc) - item["published"]).days > max_age:
            return False, []
    return True, contains_any(item["body"], cfg.get("tech_keywords", []))


# ---------- notifiers ----------

# Which jobs to open first: early-career software engineering and sustainability roles get ⭐⭐⭐.
# Overridable with "rank": {"junior": [...], "focus": [...], "core": [...], "down": [...]} in the config.
DEFAULT_RANK = {
    # early-career wording
    "junior": ["junior", "jr", "associate", "graduate", "graduates", "fresher", "freshers", "entry level",
               "entry-level", "new grad", "early career", "executive", "officer", "coordinator"],
    # the two directions: software engineering and sustainability
    "focus": ["software engineer", "software engineers", "software developer", "software development",
              "sustainability", "sustainable", "esg", "full stack", "full-stack", "fullstack", "backend", "back-end",
              "environmental", "environment", "climate", "carbon", "net zero"],
    # closely related work
    "core": ["developer", "developers", "programmer", "frontend", "front-end", "front end", "mobile", "web",
             "engineer", "engineers", "react", "flutter", "java", "python", "node", ".net", "php", "ehs", "hse",
             "she", "ohs", "safety", "occupational health", "health and safety", "health & safety", "energy",
             "renewable", "csr", "social impact", "green", "waste", "water", "conservation", "biodiversity"],
    # wording on jobs that are usually something else: support work, overseas postings, short contracts
    "down": ["support", "technician", "assistant", "uae", "dubai", "qatar", "saudi", "ksa", "oman", "kuwait",
             "bahrain", "maldives", "abroad", "overseas", "night shift", "senior", "wordpress", "part time",
             "part-time", "contract basis", "consultant"],
}


def stars(item, cfg):
    rank = {**DEFAULT_RANK, **{k: v for k, v in (cfg.get("rank") or {}).items() if k in DEFAULT_RANK}}
    title = item["title"]
    if contains_any(title, rank["down"]):
        return 1
    builds = contains_any(title, rank["focus"]) or contains_any(title, rank["core"])
    if builds and contains_any(title, rank["junior"]):
        return 3
    return 2 if builds else 1


def same_post_key(title, org):
    """The same advert tends to come round again (re-posted, or on two boards): same title at the same place."""
    org = re.sub(r"\b(pvt|private|ltd|limited|plc|inc|llc|co|company|sri lanka|lanka)\b", " ", (org or "").lower())
    org = re.sub(r"[^a-z0-9]+", "", org)
    title = re.sub(r"\s+-\s+colombo\s*\d*\s*$", "", (title or "").lower())
    title = re.sub(r"[^a-z0-9]+", "", title)
    return f"{title}|{org}" if title and org else ""


def closes_on(text):
    """'Sat Nov 21 2026' or '2026-11-21' -> date, else None."""
    text = (text or "").strip()
    for fmt, n in (("%a %b %d %Y", None), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(text[:n] if n else text, fmt).date()
        except ValueError:
            pass
    return None


def message_lines(item, tags, label, bold):
    lines = [
        f"{'⭐' * item.get('stars', 1)} {bold(item['title'])}",
        f"🏢 {item['org']}",
        f"📍 {item['place'] or '—'}" + (f"  ·  {item['kind']}" if item["kind"] else ""),
    ]
    if tags:
        lines.append(f"🧰 {', '.join(tags)}")
    if item["closing"]:
        lines.append(f"⏳ Closes {item['closing']}")
    elif item["published"]:
        lines.append(f"🕒 {(item['published'] + LOCAL_TZ).strftime('%a %d %b, %I:%M %p')}")
    lines.append(f"🌐 {label}")
    if item.get("_again"):
        lines.append(f"🔁 Posted again (first sent {(item['_again'] + LOCAL_TZ).strftime('%d %b')})")
    if item.get("_reason"):
        lines.append(("❓ Not sure: " if item.get("_fit") == "maybe" else "💡 ") + item["_reason"])
    return lines


# ---------- how messages look in Telegram ----------

FIT_WORDS = {3: "Top match", 2: "Good match", 1: "Worth a look"}
BOARD_TYPES = {"rss", "table", "xpressjobs", "himalayas", "jobicy", "remoteok", "remotive", "rooster"}
# capitals that titles taken from a page address ("ai-engineer-at-x") have lost
SLUG_CAPS = {w.lower(): w for w in ("AI", "ML", "LLM", "LLMs", "BI", "AWS", "GCP", "SQL", "ETL", "ELT", "NLP", "QA",
                                    "UI", "UX", "API", "APIs", "RAG", "MLOps", "DevOps", "IoT", "ERP", "SAP", "CRM",
                                    "BPO", "KPO", "IT", "HR", "SEO", "BFSI", "PHP", "iOS", "GenAI", "PLC")}
SMALL_WORDS = {"of", "and", "for", "in", "the", "to", "with", "on", "or"}
MAX_TAGS = 6


def tidy_slug_title(text):
    words = text.split()
    return " ".join(SLUG_CAPS.get(w.lower()) or (w.lower() if i and w.lower() in SMALL_WORDS else w)
                    for i, w in enumerate(words))


def shown_title_org(item, src, label):
    """Title and company as a person should read them. Boards that only give a page address
    (ITPro.lk: 'Data Scientist At Tecciance') are split into title and company."""
    title, org = (item.get("title") or "").strip(), (item.get("org") or "").strip()
    if src.get("title_from") == "slug":
        if (not org or org == label) and " At " in title:
            title, org = title.rsplit(" At ", 1)
        title = tidy_slug_title(title)
        if org and org != label:
            org = tidy_slug_title(org)
    return title, ("" if org == label else org)


def hashtag(word):
    """'power bi' -> '#power_bi', so tapping it in Telegram lists every alert with that skill."""
    tag = re.sub(r"[^0-9a-z]+", "_", (word or "").lower()).strip("_")
    return f"#{tag}" if tag and not tag.isdigit() else ""


def plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def posted_ago(when):
    if not when:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if (when.hour, when.minute, when.second) == (0, 0, 0):   # the site only gave a date
        days = (local_now().date() - (when + LOCAL_TZ).date()).days
        return "" if days < 0 else "posted today" if days == 0 else "posted yesterday" if days == 1 \
            else f"posted {days} days ago"
    mins = int((datetime.now(timezone.utc) - when).total_seconds() // 60)
    if mins < 0:
        return ""
    if mins < 2:
        return "posted just now"
    if mins < 60:
        return f"posted {mins} min ago"
    if mins < 48 * 60:
        return f"posted {mins // 60} h ago"
    return f"posted {mins // 1440} days ago"


def closing_line(item):
    """'🔥 Closes tomorrow (Sun 13 Dec)' / '⏳ Closes Mon 21 Dec · in 9 days', or None. Returns HTML."""
    day = item.get("_closes") or closes_on(item.get("closing"))
    if not day:
        return f"⏳ Closes {html.escape(item['closing'])}" if item.get("closing") else None
    left = (day - local_now().date()).days
    when = day.strftime("%a %d %b")
    if left < 0:
        return None
    if left == 0:
        return f"🔥 Closes <b>today</b> ({when})"
    if left == 1:
        return f"🔥 Closes <b>tomorrow</b> ({when})"
    return f"{'🔥' if left <= 3 else '⏳'} Closes {when} · in {left} days"


def telegram_card(item, tags, label, cfg, intro=None):
    """One job alert as Telegram HTML."""
    e = html.escape
    src = (cfg or {}).get("sources", {}).get(item.get("source"), {})
    st = max(1, min(3, int(item.get("stars") or 1)))
    title, org = shown_title_org(item, src, label)
    lines = [f"<i>{e(intro)}</i>", ""] if intro else []
    lines += [f"{'⭐' * st} <b>{FIT_WORDS[st]}</b>  ·  {'🌍 Remote' if src.get('remote') else '🇱🇰 Sri Lanka'}",
              f"<b>{e(title)}</b>"]
    facts = [f"🏢 {e(org)}"] if org else []
    where = [x for x in (item.get("place"), item.get("kind")) if x]
    if where:
        facts.append("📍 " + " · ".join(e(x) for x in where))
    closing = closing_line(item)
    if closing:
        facts.append(closing)
    if facts:
        lines.append("<blockquote>" + "\n".join(facts) + "</blockquote>")
    tag_words = list(dict.fromkeys(t for t in (hashtag(x) for x in tags) if t))[:MAX_TAGS]
    if tag_words:
        lines.append("🧰 " + " ".join(tag_words))
    if item.get("_reason"):
        lines.append(("❓ <i>Not sure: " if item.get("_fit") == "maybe" else "💡 <i>") + e(item["_reason"]) + "</i>")
    if item.get("_again"):
        lines.append(f"🔁 Posted again · first sent {(item['_again'] + LOCAL_TZ):%d %b}")
    lines.append("<i>" + " · ".join(x for x in (f"via {e(label)}", posted_ago(item.get("published"))) if x) + "</i>")
    return "\n".join(lines)


def link_ok(url):
    p = urlparse(url or "")
    return p.scheme in ("http", "https") and bool(p.netloc) and not re.search(r"\s", url) and len(url) <= 1000


def is_board(src):
    """Job sites (many employers) as opposed to one company's careers page. A source split into sections
    ("ITPro.lk · AI & data") is a job site too."""
    return src["type"] in BOARD_TYPES or bool(src.get("board")) or " · " in src.get("label", "")


def telegram_text(token, chat, text, markup=None):
    """Send HTML text to every chat id in TELEGRAM_CHAT_ID ("111,222"). True if any got it."""
    ok_any = False
    for i, cid in enumerate(c.strip() for c in chat.split(",") if c.strip()):
        body = {"chat_id": cid, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup:
            body["reply_markup"] = markup
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=20)
        if r.ok:
            ok_any = True
        else:  # recipient number only, never the id: logs are public
            print(f"  telegram recipient {i + 1}: HTTP {r.status_code}", file=sys.stderr)
        SEND_LOG.append((i + 1, r.status_code, "" if r.ok else (r.json().get("description", "")[:80] if r.headers.get(
            "content-type", "").startswith("application/json") else "")))
    return ok_any


SEND_LOG = []   # (recipient number, status, Telegram's reason) for this run; kept in the database for diagnosis


def roll_call(cfg):
    """Tell you which windows koi is watching (names come only from the secret config)."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        sys.exit("roll call needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    e = html.escape
    groups = {k: {} for k in ("lk_board", "remote_board", "lk_company", "remote_company")}
    counts = dict.fromkeys(groups, 0)
    paused = []
    for name, src in cfg.get("sources", {}).items():
        label = src.get("label", name)
        if not src.get("enabled", True):
            paused.append(label)
            continue
        key = ("remote_" if src.get("remote") else "lk_") + ("board" if is_board(src) else "company")
        site, _, section = label.partition(" · ")
        site = re.sub(r"\s*\((colombo|remote|sri lanka)\)\s*$", "", site, flags=re.I)
        groups[key].setdefault(site, []).append(section)
        counts[key] += 1
    total = sum(counts.values())
    start, end = (int(h) for h in cfg.get("quiet_hours", [1, 6]))
    when = "day and night" if start == end else f"resting {start}–{end} o'clock"
    lines = ["🎏 <b>koi is on watch</b>",
             f"Checking <b>{total} places</b> every {int(cfg.get('run_every_min', 30))} minutes, {when}."]
    titles = {"lk_board": "🇱🇰 <b>Sri Lanka job sites</b>", "remote_board": "🌍 <b>Remote job sites</b>",
              "lk_company": "🏢 <b>Companies in Sri Lanka</b>", "remote_company": "🌐 <b>Remote-first companies</b>"}
    for key, title in titles.items():
        if not groups[key]:
            continue
        sites = groups[key].items() if key.endswith("board") else sorted(groups[key].items(), key=lambda s: s[0].lower())
        rows = [f"<b>{e(site)}</b> — " + " · ".join(e(s) for s in sections) if any(sections) else e(site)
                for site, sections in sites]
        lines += ["", f"{title} · {counts[key]}", "<blockquote expandable>" + "\n".join(rows) + "</blockquote>"]
    if paused:
        lines += ["", "⏸ <i>Paused: " + ", ".join(e(p) for p in paused) + "</i>"]
    ok = telegram_text(token, chat, "\n".join(lines))
    print(f"roll call: {total} places, sent={ok}")


# ---------- health: warn when a window breaks, daily check-in ----------

def notify(text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    return bool(token and chat) and telegram_text(token, chat, text)


def local_now():
    return datetime.now(timezone.utc) + LOCAL_TZ


def update_health(cfg, labels, results, stats, send=True):
    """results: {name: (n_items or None, exc_name or None)} for windows checked this run."""
    h = load_json(HEALTH_PATH, {})
    src_state, days = h.setdefault("src", {}), h.setdefault("days", {})
    now = local_now()
    today, stamp = now.strftime("%Y-%m-%d"), now.strftime("%a %d %b, %I:%M %p")
    warn_after = int(cfg.get("warn_after", 6))
    stale_days = int(cfg.get("stale_days", 7))
    sources = cfg.get("sources", {})
    e = html.escape
    msgs = []
    # Site warnings stay out of Telegram unless switched on in the config. The state below is
    # still kept either way, so switching them back on doesn't bring a burst of old news.
    site_news = bool(cfg.get("site_warnings", False))     # ⚠️ not working / ✅ back / 🤔 no openings
    checkin = bool(cfg.get("daily_checkin", True))        # ☀️ yesterday's numbers each morning

    for name, (n, err) in results.items():
        src = sources[name]
        st = src_state.setdefault(fingerprint(f"health:{name}"), {})
        label = e(labels[name])
        is_company = src["type"] in COMPANY_TYPES or src.get("company")
        empty_is_broken = src.get("expect_items", not is_company)
        if err is None and n == 0 and empty_is_broken:
            err = "empty page"
        limit = int(src.get("warn_after") or (warn_after if is_company else cfg.get("board_warn_after", 2)))
        if not src.get("warn_after") and re.search(r"\b(403|429)\b", err or ""):
            # refused: some of GitHub's servers get turned away and others don't, so give it about an hour
            limit = max(limit, int(cfg.get("refused_warn_after", 6)))
        if err is not None:
            st["f"] = st.get("f", 0) + 1
            st.setdefault("since", stamp)
            st["why"] = err
            if st["f"] >= limit and not st.get("w"):
                site_news and msgs.append(f"⚠️ <b>{label} isn't working</b>\n"
                            f"{st['f']} checks in a row failed, since {st['since']}.\n"
                            f"<i>Reason: {e(err)}</i>\n\n"
                            f"No jobs will come from it until it recovers. The site may be down or may have "
                            f"changed its layout. You'll get a ✅ when it's back.")
                st["w"] = 1
            continue
        if st.get("w") and site_news:
            msgs.append(f"✅ <b>{label} is back</b>\nWorking again after {plural(st['f'], 'failed check')}.")
        for k in ("f", "since", "why", "w"):
            st.pop(k, None)
        if n:
            st["ok"] = today
            st.pop("sw", None)
        elif is_company and st.get("ok") and not st.get("sw"):
            quiet = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(st["ok"], "%Y-%m-%d")).days
            if quiet >= stale_days:
                site_news and msgs.append(f"🤔 <b>{label}</b> has had no openings for {quiet} days.\n"
                            f"<i>They may just not be hiring right now, or the page may have changed.</i>")
                st["sw"] = 1

    d = days.setdefault(today, {"runs": 0, "checks": 0, "errors": 0, "new": 0, "sent": 0})
    d["runs"] += 1
    for k in ("checks", "errors", "new", "sent"):
        d[k] += stats.get(k, 0)

    # yesterday's check-in, once, after summary_hour local time
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if now.hour >= int(cfg.get("summary_hour", 8)) and h.get("reported") != yesterday:
        y = days.get(yesterday)
        if y and checkin:
            names = [n for n, s in sources.items() if s.get("enabled", True)]
            # the ones you were warned about that haven't come back yet
            broken = [labels.get(n, n) for n in names if src_state.get(fingerprint(f"health:{n}"), {}).get("w")]
            day = datetime.strptime(yesterday, "%Y-%m-%d").strftime("%a %d %b")
            lines = ["☀️ <b>Good morning!</b>", f"Here's how yesterday went ({day}):", "",
                     f"📬 <b>{plural(y['sent'], 'job')}</b> sent to you" if y["sent"]
                     else "📭 No new matching jobs yesterday",
                     f"👀 {plural(y['new'], 'new post')} checked",
                     f"🔁 {plural(y['runs'], 'run')} · {plural(y['checks'], 'site check')}"]
            if y["errors"]:
                lines.append(f"🧱 {plural(y['errors'], 'failed check')} <i>(one-off hiccups are normal)</i>")
            lines.append(f"⚠️ Not working right now: {', '.join(e(b) for b in broken)}" if broken
                         else f"✅ All {len(names)} sources working")
            msgs.append("\n".join(lines))
        h["reported"] = yesterday
    for k in sorted(days)[:-3]:
        del days[k]

    # forget windows that were removed from the config
    live = {fingerprint(f"health:{n}") for n in sources}
    for k in [k for k in src_state if k not in live]:
        del src_state[k]

    if send:
        for m in msgs:
            notify(m)
            time.sleep(1)
    HEALTH_PATH.write_text(json.dumps(h, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return len(msgs)


# ---------- taps: buttons under each alert ----------
# Tapping a button is picked up on the next run, stored
# in the database, and the message is edited to show what was picked. Button words come
# from "buttons" in the config: {"done": "...", "pass": "..."}.

VERDICTS = ("done", "pass")
DEFAULT_BUTTONS = {"done": "✅ Done", "pass": "⏭ Pass"}


def tap_buttons(fp, cfg):
    words = {**DEFAULT_BUTTONS, **(cfg.get("buttons") or {})}
    return {"inline_keyboard": [[{"text": words[v], "callback_data": f"{v[0]}:{fp}"} for v in VERDICTS]]}


def tap_status(fp, verdict, cfg, when):
    words = {**DEFAULT_BUTTONS, **(cfg.get("buttons") or {})}
    rows = [[{"text": f"{words[verdict]} · {when}  (tap to undo)", "callback_data": f"u:{fp}"}]]
    if verdict == "done":   # same as the listener: how did it go?
        rows.append([{"text": w, "callback_data": f"s:{k}:{fp}"} for k, w in STATUS_WORDS.items()])
    return {"inline_keyboard": rows}


def tg(token, method, **body):
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=body, timeout=20)
        return r.json() if r.ok else None
    except requests.RequestException:
        return None


def collect_taps(cfg):
    """Read button taps since the last run, store them, and update the messages."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        return 0
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not db:  # leave the taps waiting at Telegram until the database is back
        return 0
    n = 0
    try:
        if (db.note("webhook") or {}).get("on"):
            return 0  # the listener answers taps the moment they happen
        offset = db.note("tg_offset") or 0
        res = tg(token, "getUpdates", offset=offset, timeout=0, allowed_updates=["callback_query"])
        updates = (res or {}).get("result", [])
        people = cfg.get("people") or {}
        for u in updates:
            offset = max(offset, u["update_id"] + 1)
            q = u.get("callback_query")
            if not q or ":" not in (q.get("data") or ""):
                continue
            bits = q["data"].split(":")
            kind, fp = bits[0], bits[-1]
            msg = q.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            who = people.get(chat_id) or (q.get("from") or {}).get("first_name") or chat_id
            markup = None
            if kind == "u":
                db.untap(fp, who)
                markup, note = tap_buttons(fp, cfg), "Undone"
            elif kind == "s" and len(bits) == 3:   # how an application went (same codes as the listener)
                code = bits[1]
                status = {"i": "interview", "o": "offer", "r": "rejected", "w": "waiting"}.get(code)
                if not status:
                    continue
                now_status = db.set_status(fp, who, status)
                note = ("Not in your applications" if now_status is None else
                        "OK. I'll ask again in a while." if status == "waiting" else
                        "Back to applied" if now_status == "applied" else f"Marked: {now_status}")
            else:
                verdict = next((v for v in VERDICTS if v[0] == kind), None)
                if not verdict:
                    continue
                at = datetime.now(timezone.utc)  # taps carry no time; this is within 5 min of it
                if db.tap(fp, who, verdict):
                    markup = tap_status(fp, verdict, cfg, (at + LOCAL_TZ).strftime("%a %d %b, %I:%M %p"))
                    note = "Saved"
                else:
                    note = "Not found in the database"
            if msg and markup:
                tg(token, "editMessageReplyMarkup", chat_id=chat_id, message_id=msg["message_id"],
                   reply_markup=markup)
            tg(token, "answerCallbackQuery", callback_query_id=q["id"], text=note)  # may have expired: fine
            n += 1
        if updates:
            db.note("tg_offset", offset)
            # tell Telegram these are handled, so they aren't sent again
            tg(token, "getUpdates", offset=offset, timeout=0, allowed_updates=["callback_query"])
    except Exception as exc:
        print(f"taps: failed ({type(exc).__name__})", file=sys.stderr)
    finally:
        db.close()
    if n:
        print(f"taps: {n} tap(s) stored")
    return n


GREETINGS = {
    "browser": {"User-Agent": USER_AGENT, "Accept-Language": "en"},
    "browser_full": {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9",
                     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                     "Accept-Encoding": "gzip, deflate", "Upgrade-Insecure-Requests": "1"},
    "feed_reader": {"User-Agent": "Mozilla/5.0 (compatible; Feedly/1.0; +http://www.feedly.com/fetcher.html)",
                    "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8"},
    "feedparser": {"User-Agent": "UniversalFeedParser/6.0 +https://github.com/kurtmckee/feedparser",
                   "Accept": "application/atom+xml,application/rdf+xml,application/rss+xml,application/xml"},
    "plain": {},
}


def knock(cfg, name):
    """Diagnose a shut window: try a few greetings and URL variants, keep only status codes."""
    from urllib.parse import urlsplit, urlunsplit
    url = cfg["sources"][name]["url"]
    parts = urlsplit(url)
    host = parts.netloc
    alt_host = host[4:] if host.startswith("www.") else "www." + host
    urls = {"as_is": url, "other_host": urlunsplit(parts._replace(netloc=alt_host)),
            "home": urlunsplit(parts._replace(path="/", query=""))}
    out = {}
    for un, u in urls.items():
        for gn, g in GREETINGS.items():
            try:
                r = requests.get(u, headers=g, timeout=20)
                server = r.headers.get("server", "")[:20]
                out[f"{un}/{gn}"] = f"{r.status_code} {server} {len(r.content)}b"
            except requests.RequestException as exc:
                out[f"{un}/{gn}"] = type(exc).__name__
    for i, relay in enumerate(load_relay(), 1):   # and each relay
        try:
            r = via_relay(relay, url)
            head = re.sub(r"\s+", " ", r.text[:60])
            out[f"relay{i}"] = f"{r.status_code} upstream={r.headers.get('X-Upstream-Status', '?')} {len(r.content)}b {head}"
        except requests.RequestException as exc:
            out[f"relay{i}"] = type(exc).__name__
    db = Database.open(os.getenv("KOI_DB_URL"))
    if db:
        db.note(f"knock:{name}", out)
        db.close()
    print(f"knock {name}: {len(out)} tries stored")


def try_windows():
    """Run the readers on candidate windows stored privately in the database; store what they return."""
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not db:
        sys.exit(f"needs the database ({Database.last_problem})")
    cands = db.note("candidates") or {}
    relay = load_relay()

    def one(pair):
        name, src = pair
        try:
            found = [x for x in READERS[src["type"]](name, src, lambda u, **kw: fetch_or_relay(u, relay, **kw))
                     if location_ok(x, src)]
            return name, {"n": len(found), "sample": [[x["title"], x["place"], x["link"], str(x["published"] or "")]
                                                      for x in found[:10]]}
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return name, {"error": f"{type(exc).__name__} {code or ''} {str(exc)[:200]}"}

    with ThreadPoolExecutor(8) as pool:
        out = dict(pool.map(one, cands.items()))
    db.note("candidates_result", {"at": datetime.now(timezone.utc).isoformat(), "results": out})
    db.close()
    print(f"tried {len(out)} windows")


def health_check(cfg):
    """Visit every enabled window once and report how each one is doing. Sends no alerts, remembers nothing."""
    relay = load_relay()
    sources = [(n, s) for n, s in cfg.get("sources", {}).items() if s.get("enabled", True)]

    def check(pair):
        name, src = pair
        used_relay = []

        def getter(url, **kw):
            return fetch_or_relay(url, relay, used=used_relay, **kw)

        t0 = time.time()
        try:
            found = [x for x in READERS[src["type"]](name, src, getter) if location_ok(x, src, cfg)]
            err = None
        except Exception as exc:
            found, err = None, type(exc).__name__
            code = getattr(getattr(exc, "response", None), "status_code", None)
            if code:
                err += f" {code}"
        return name, src, found, err, (used_relay[-1] if used_relay else 0), time.time() - t0

    with ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(check, sources))

    e = html.escape
    broken, empty, ok = [], [], []
    for name, src, found, err, via, secs in rows:
        label = e(src.get("label", name))
        extra = f" (via relay {via})" if via else ""
        is_company = src["type"] in COMPANY_TYPES or src.get("company")
        if err:
            broken.append(f"❌ <b>{label}</b>: {e(err)}{extra}")
        elif not found and not is_company:
            broken.append(f"❌ <b>{label}</b>: page loaded but 0 posts (layout may have changed){extra}")
        elif not found:
            empty.append(f"➖ {label}{extra}")
        else:
            ok.append(f"✅ {label} · {plural(len(found), 'post')} · {secs:.1f}s{extra}")
    when = local_now().strftime("%a %d %b, %I:%M %p")
    lines = [f"🩺 <b>Health check</b> · {when}",
             f"✅ {len(ok)} working   ➖ {len(empty)} empty   ❌ {len(broken)} broken"]
    if broken:
        lines += ["", "<b>Not working</b>"] + broken
    if empty:
        lines += ["", "<b>No openings right now</b> <i>(normal for companies)</i>",
                  "<blockquote expandable>" + "\n".join(empty) + "</blockquote>"]
    if ok:
        lines += ["", "<b>Working</b>", "<blockquote expandable>" + "\n".join(ok) + "</blockquote>"]
    notify("\n".join(lines))
    db = Database.open(os.getenv("KOI_DB_URL"))
    if db:
        db.note("health_check", {"at": datetime.now(timezone.utc).isoformat(),
                                   "rows": [{"window": n, "items": None if f is None else len(f), "error": er,
                                             "relay": v, "secs": round(t, 1)} for n, _, f, er, v, t in rows]})
        db.close()
    print(f"health check: {len(ok)} ok, {len(empty)} empty, {len(broken)} broken")


def scheduled_health_check(cfg):
    """Send the full health report at the configured local hours (default 8 am and 8 pm), once each."""
    hours = sorted(int(h) for h in cfg.get("health_report_hours", [8, 20]))
    now = local_now()
    due = [h for h in hours if 0 <= now.hour - h < 2]   # within two hours of a report time
    if not due:
        return
    slot = f"{now:%Y-%m-%d}T{due[-1]:02d}"
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not db:
        return
    try:
        if db.note("health_report_slot") == slot:
            return
        db.note("health_report_slot", slot)   # claim the slot first, so a failure can't repeat it every run
    finally:
        db.close()
    health_check(cfg)


# ---------- listener: Telegram talks to an always-on function instead of waiting for runs ----------

def webhook_secret():
    import secrets
    return secrets.token_hex(24)


def set_webhook(cfg, on):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not (token and db):
        sys.exit("needs the Telegram token and the database")
    try:
        db.note("people", cfg.get("people") or {})
        db.note("buttons", {**DEFAULT_BUTTONS, **(cfg.get("buttons") or {})})
        check = {}
        if on:
            url = (db.note("listener") or {}).get("url")
            if not url:
                sys.exit("no listener url in the database")
            secret = webhook_secret()
            db.note("webhook", {"on": False, "secret": secret, "at": datetime.now(timezone.utc).isoformat()})
            try:  # can the listener answer Telegram? (its own copy of the bot token must work)
                check = requests.get(url, params={"check": secret}, timeout=30).json()
            except Exception as exc:
                check = {"error": type(exc).__name__}
            if not check.get("token_ok"):
                db.note("webhook_info", {"ok": False, "check": check})
                tg(token, "deleteWebhook", drop_pending_updates=False)  # fall back to polling
                db.note("webhook", {"on": False, "secret": secret, "at": datetime.now(timezone.utc).isoformat()})
                print(f"webhook not switched: the listener can't use its bot token ({check})")
                return
            res = tg(token, "setWebhook", url=url, secret_token=secret,
                     allowed_updates=["callback_query", "message"], drop_pending_updates=False)
        else:
            res = tg(token, "deleteWebhook", drop_pending_updates=False)
        ok = bool(res and res.get("ok"))
        if ok:
            prev = db.note("webhook") or {}
            db.note("webhook", {**prev, "on": on, "at": datetime.now(timezone.utc).isoformat()})
        time.sleep(3)
        info = tg(token, "getWebhookInfo") or {}
        r = info.get("result", {})
        db.note("webhook_info", {"ok": ok, "check": check, "pending": r.get("pending_update_count"),
                                   "last_error": r.get("last_error_message"), "url_set": bool(r.get("url"))})
        print(f"webhook {'on' if on else 'off'}: ok={ok} pending={r.get('pending_update_count')} "
              f"last_error={'yes' if r.get('last_error_message') else 'no'}")
    finally:
        db.close()


# ---------- the oracle: summaries of applied jobs, and a second opinion on unsure jobs ----------

def page_text(raw):
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    text = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header)\b.*?</\1>", " ", text)
    return strip_html(text)


def ad_images(raw, base):
    """Big-looking images on an ad page (topjobs ads are often a single picture)."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    srcs = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', text, re.I)
    keep = [urljoin(base, s) for s in srcs
            if not re.search(r"(logo|icon|sprite|banner|facebook|twitter|linkedin|whatsapp|pixel|\.svg)", s, re.I)]
    return keep[:3]


SUMMARY_SCHEMA = {"type": "OBJECT", "properties": {
    "company": {"type": "STRING"}, "role": {"type": "STRING"},
    "skills": {"type": "ARRAY", "items": {"type": "STRING"}}, "closing": {"type": "STRING"}},
    "required": ["company", "role", "skills", "closing"]}


def summarise_applications(cfg):
    """For jobs someone tapped Applied on: read the ad and keep a short summary for interview day."""
    if not os.getenv("GEMINI_API_KEY"):
        return 0
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not db:
        return 0
    relays = load_relay()
    chats = {name: chat for chat, name in (cfg.get("people") or {}).items()}
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    done = 0
    try:
        for app in db.pending_applications(limit=3):
            raw, text, images = b"", "", []
            try:
                raw = fetch_or_relay(app["link"], relays)
                text = page_text(raw)[:15000]
                if len(text) < 600:  # probably a picture ad: let the oracle read the picture
                    for u in ad_images(raw, app["link"]):
                        try:
                            data = fetch_or_relay(u, relays)
                            if len(data) > 15000:
                                mime = "image/png" if data[:4] == b"\x89PNG" else \
                                    "image/gif" if data[:3] == b"GIF" else "image/jpeg"
                                images.append((mime, data))
                        except Exception:
                            pass
            except Exception as exc:
                print(f"summary: ad unavailable ({type(exc).__name__})", file=sys.stderr)
            if not text and not images:
                state = db.retry_later(app["id"])
                continue
            prompt = (
                "Below is a job advertisement" + (" (its text, and an image of the ad)" if images else "") + ".\n"
                f"Job title: {app['title']}\nCompany: {app['org'] or 'unknown'}\n\n"
                "Write, in plain English, using ONLY what the ad says (never invent facts):\n"
                "company: 1-3 sentences about the company (what it does, where). If the ad says little, say only "
                "what it does say.\n"
                "role: 3-5 sentences on the role: what the person will do, and what the ad asks for (education, "
                "experience, skills, internship length, work mode).\n"
                "skills: up to 8 short skill names the ad asks for.\n"
                "closing: the closing date exactly as written in the ad, or an empty string.\n\n"
                f"AD TEXT:\n{text or '(no text; read the image)'}")
            res = oracle.ask(prompt, SUMMARY_SCHEMA, images=images, timeout=40)
            if not res or not (res.get("role") or "").strip():
                state = db.retry_later(app["id"])
                if state == "failed":
                    db.save_summary(app["id"], "failed", raw_text=text or None)
                continue
            db.save_summary(app["id"], "done", raw_text=text or None,
                              company=(res.get("company") or "").strip()[:1500],
                              role=(res.get("role") or "").strip()[:3000],
                              skills=[str(x)[:60] for x in (res.get("skills") or [])][:8],
                              closing=(res.get("closing") or "").strip()[:80] or None)
            done += 1
            chat = chats.get(app["who"])
            if token and chat:
                e = html.escape
                telegram_text(token, chat, f"📝 Saved a summary of <b>{e(app['title'])}</b> at {e(app['org'] or '—')}."
                                           f"\nSend /job {e((app['org'] or app['title']).split()[0])} to read it.")
    finally:
        db.close()
    if done:
        print(f"summaries: {done} saved")
    return done


OPINION_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "i": {"type": "INTEGER"}, "fit": {"type": "STRING", "enum": ["strong", "maybe", "no"]},
    "stars": {"type": "INTEGER"}, "reason": {"type": "STRING"}}, "required": ["i", "fit", "stars", "reason"]}}

# The real profile and star wording live in the config ("profile", "oracle_stars"); these are fallbacks.
DEFAULT_PROFILE = ("someone looking for early-career openings that fit the words in title_include. Not interested in "
                   "senior or lead roles, or in anything that only shares a word with them.")
DEFAULT_ORACLE_STARS = "3 = exactly the preferred direction, 2 = closely related, 1 = loosely related"


def unsure(item, cfg):
    """Missed by the keywords, but not ruled out by anything else: worth a second opinion."""
    title = item["title"]
    if not title or contains_any(title, cfg.get("title_exclude", [])):
        return False
    # boards that carry every kind of job (XpressJobs) would flood the oracle: only ask about tech-ish titles
    need = cfg.get("oracle_title_require")
    if need and not contains_any(title, need):
        return False
    options = [a for a in re.split(r"\s[/|]\s|\s*\|\s*", title) if a.strip()]
    if all(contains_any(a, cfg.get("seniority_exclude", [])) for a in options):
        return False
    if contains_any(item["body"], cfg.get("body_exclude", [])):
        return False
    places = cfg.get("allowed_locations") or []
    if places and item["place"] and not contains_any(item["place"], places):
        return False
    max_age = cfg.get("max_age_days")
    if max_age and item["published"] and (datetime.now(timezone.utc) - item["published"]).days > max_age:
        return False
    return True


def second_opinion(items, cfg, labels):
    """Ask the oracle about jobs the keywords weren't sure of. Returns {fp: (fit, stars, reason)}."""
    if not items or not os.getenv("GEMINI_API_KEY"):
        return {}
    items = items[:int(cfg.get("oracle_max", 30))]
    examples = ""
    db = Database.open(os.getenv("KOI_DB_URL"))
    if db:
        try:
            past = db.recent_choices(12)
            took = [f"- {t} ({o})" for v, t, o in past if v == "done"]
            left = [f"- {t} ({o})" for v, t, o in past if v == "pass"]
            if took:
                examples += "\nJobs they APPLIED to recently:\n" + "\n".join(took)
            if left:
                examples += "\nJobs they SKIPPED recently:\n" + "\n".join(left)
        except Exception:
            pass
        finally:
            db.close()
    listing = "\n".join(
        f"{i}. {x['title']} | {x['org'] or '?'} | {x['place'] or '?'} | via {labels.get(x['source'], x['source'])}"
        + (f" | {x['body'][:300]}" if x.get("body") else "") for i, x in enumerate(items))
    prompt = (f"You screen job posts for {cfg.get('profile') or DEFAULT_PROFILE}\n{examples}\n\n"
              "For each post below decide fit: 'strong' (clearly a match), 'maybe' (could be, worth a look), "
              f"or 'no'. Give stars 1-3 ({cfg.get('oracle_stars') or DEFAULT_ORACLE_STARS}) "
              "and a reason of at most 12 words.\n\nPOSTS:\n" + listing)
    res = oracle.ask(prompt, OPINION_SCHEMA, timeout=10)
    out = {}
    for r in res or []:
        try:
            x = items[int(r["i"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        out[x["_fp"]] = (r.get("fit", "no"), max(1, min(3, int(r.get("stars") or 1))),
                         (r.get("reason") or "").strip()[:140])
    return out


STATUS_WORDS = {"i": "🎤 Interview", "o": "🎉 Offer", "r": "❌ Rejected"}


def follow_ups(cfg):
    """Once an evening: ask how older applications went, and point out sent jobs that close tomorrow."""
    now = local_now()
    if now.hour < int(cfg.get("follow_up_hour", 18)):
        return
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    db = Database.open(os.getenv("KOI_DB_URL"))
    if not (token and db):
        return
    e = html.escape
    try:
        slot = f"{now:%Y-%m-%d}"
        if db.note("follow_up_slot") == slot:
            return
        db.note("follow_up_slot", slot)   # claim first, so a failure can't repeat it every run
        chats = {name: chat for chat, name in (cfg.get("people") or {}).items()}

        asked = []
        for app in db.quiet_applications(int(cfg.get("nudge_after_days", 10)), per_person=int(cfg.get("nudges_per_day", 3))):
            chat = chats.get(app["who"])
            if not chat:
                continue
            days = (datetime.now(timezone.utc) - app["applied_at"]).days
            keys = [[{"text": w, "callback_data": f"s:{k}:{app['fp']}"} for k, w in STATUS_WORDS.items()],
                    [{"text": "⏳ Still waiting", "callback_data": f"s:w:{app['fp']}"}]]
            if telegram_text(token, chat, f"📮 You applied to <b>{e(app['title'])}</b> at {e(app['org'] or '—')} "
                                          f"{days} days ago.\nAny news?", {"inline_keyboard": keys}):
                asked.append(app["id"])
        db.nudged(asked)

        closing = {}
        for row in db.closing_on((now + timedelta(days=1)).date()):
            closing.setdefault(row["who"], []).append(row)
        for who, rows in closing.items():
            chat = chats.get(who)
            if not chat:
                continue
            lines = [f"⏳ <b>Closing tomorrow</b> ({len(rows)} you haven't answered)"]
            lines += [f'• <a href="{e(r["link"] or "")}">{e(r["title"])}</a> – {e(r["org"] or "—")}' for r in rows[:8]]
            telegram_text(token, chat, "\n".join(lines))
        if asked or closing:
            print(f"follow-ups: {len(asked)} asked, {sum(len(v) for v in closing.values())} closing")
    except Exception as exc:
        print(f"follow-ups: failed ({type(exc).__name__})", file=sys.stderr)
    finally:
        db.close()


LOOK = 2   # raise this when the alert layout changes: the next run shows one example, once


def sample_job():
    """A made-up job for test alerts: (item, tags, label)."""
    stamp = datetime.now(timezone.utc)
    closes = (local_now() + timedelta(days=5)).date()
    item = {"id": f"practice:{stamp.isoformat()}", "source": "practice", "title": "Associate Software Engineer",
            "org": "Example Company (Pvt) Ltd", "place": "Colombo", "kind": "Full-time",
            "closing": closes.isoformat(), "_closes": closes, "link": "https://www.topjobs.lk/",
            "published": stamp - timedelta(minutes=25), "body": "", "stars": 3}
    return item, ["java", "react", "aws", "git"], "koi test"


def practice_alert(cfg):
    """One made-up alert, to see how alerts look. With the database, its buttons can be tried too."""
    item, tags, label = sample_job()
    db = Database.open(os.getenv("KOI_DB_URL"))
    if db:
        item["_fp"] = fingerprint(item["id"])
        item.update(_liked=True, _stars=3, _tags=tags, _sent=item["published"])
        db.record({"practice": ("Practice", "practice")}, {}, [item], {})
        db.close()
    ok = send_telegram(item, tags, label, cfg, intro="🧪 Test alert: a made-up job, to show how alerts look")
    print(f"practice alert sent={ok}")


def show_new_look(items, cfg, labels):
    """Once per new layout: say so, and show one job that's open right now in it."""
    best = None
    for x in items:
        if x.get("_sent") or x["source"] not in labels:
            continue
        ok, tags = matches(x, cfg)
        if ok:
            st = stars(x, cfg)
            key = (st, x.get("published") or datetime.min.replace(tzinfo=timezone.utc))
            if best is None or key > best[0]:
                best = (key, x, tags, st)
    if not notify("✨ <b>koi has a new look!</b>\nJob alerts now look like the one below. Tap <b>View &amp; "
                  "apply</b> to open the ad, or a #tag to see every alert with that skill."):
        return False
    time.sleep(1)
    if best:
        _, x, tags, st = best
        x = {k: v for k, v in x.items() if k != "_fp"}   # an example only: no buttons to store taps for
        x["stars"] = st
        send_telegram(x, tags, labels[x["source"]], cfg,
                      intro="Example: a job that's open right now (you may have seen it before)")
    else:
        item, tags, label = sample_job()
        send_telegram(item, tags, label, cfg, intro="Example: a made-up job")
    return True


def send_telegram(item, tags, label, cfg=None, intro=None):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    text = telegram_card(item, tags, label, cfg or {}, intro)
    link = item.get("link") or ""
    rows = [[{"text": "🔗 View & apply", "url": link}]] if link_ok(link) else []
    if os.getenv("KOI_DB_URL") and item.get("_fp"):
        rows += tap_buttons(item["_fp"], cfg or {})["inline_keyboard"]
    if rows and telegram_text(token, chat, text, {"inline_keyboard": rows}):
        return True
    # no usable button (or Telegram refused it): put the link in the text instead
    if link_ok(link):
        text += f'\n🔗 <a href="{html.escape(link)}">View &amp; apply</a>'
    return telegram_text(token, chat, text)


def send_discord(item, tags, label):
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        return False
    embed = {
        "title": item["title"][:250],
        "url": item["link"],
        "description": "\n".join(message_lines(item, tags, label, lambda s: s)[1:])[:2000],
        "color": 0x2B7FFF,
    }
    payload = {"username": "koi", "embeds": [embed]}
    r = requests.post(url, json=payload, timeout=20)
    if r.status_code == 429:
        time.sleep(float(r.json().get("retry_after", 2)))
        r = requests.post(url, json=payload, timeout=20)
    if not r.ok:
        print(f"  discord: HTTP {r.status_code}", file=sys.stderr)
    return r.ok


def send_whatsapp(item, tags, label):
    phone, key = os.getenv("WHATSAPP_PHONE"), os.getenv("WHATSAPP_APIKEY")
    if not (phone and key):
        return False
    lines = message_lines(item, tags, label, lambda s: f"*{s}*") + [f"🔗 {item['link']}"]
    r = requests.get(
        "https://api.callmebot.com/whatsapp.php",
        params={"phone": phone, "text": "\n".join(lines), "apikey": key},
        timeout=20,
    )
    ok = r.ok and "error" not in r.text.lower()[:300]
    if not ok:
        print(f"  whatsapp: HTTP {r.status_code}", file=sys.stderr)
    return ok


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--file", action="append", default=[], metavar="NAME=PATH")
    ap.add_argument("--all", action="store_true", help="check every source now, ignoring intervals")
    ap.add_argument("--roll-call", action="store_true", help="send the list of watched places to Telegram and stop")
    ap.add_argument("--test-alert", action="store_true", help="send one practice alert with buttons and stop")
    ap.add_argument("--try-windows", action="store_true",
                    help="test candidate windows kept in the database (note 'candidates'); results go back to the database")
    ap.add_argument("--webhook", choices=["on", "off"], help="switch instant Telegram buttons on or off")
    ap.add_argument("--health-check", action="store_true",
                    help="visit every window now, send a health report to Telegram, change nothing else")
    ap.add_argument("--knock", metavar="NAME", help="try a window with different greetings; store status codes in the database")
    args = ap.parse_args()
    files = dict(f.split("=", 1) for f in args.file)
    verbose = args.verbose or args.dry_run

    cfg = load_config()
    if args.roll_call:
        roll_call(cfg)
        return
    if args.test_alert:
        practice_alert(cfg)
        return
    if args.knock:
        knock(cfg, args.knock)
        return
    if args.health_check:
        health_check(cfg)
        return
    if args.webhook:
        set_webhook(cfg, args.webhook == "on")
        return
    if args.try_windows:
        try_windows()
        return
    if not (args.dry_run or args.seed):
        collect_taps(cfg)
    start, end = (int(h) for h in cfg.get("quiet_hours", [1, 6]))
    if start != end and not (args.all or files) and start <= local_now().hour < end:
        print("quiet hours: resting")
        return
    labels, now_min = {}, int(time.time() // 60)
    jobs = []
    for i, (name, src) in enumerate(cfg.get("sources", {}).items(), 1):
        if not src.get("enabled", True):
            continue
        labels[name] = src.get("label", name)
        if args.all or name in files or due(name, src, now_min, int(cfg.get("run_every_min", 30))):
            jobs.append((i, name, src))

    relay = load_relay()

    def run(job):
        i, name, src = job
        local = files.get(name)
        getter = (lambda url, **kw: fetch(local)) if local else (lambda url, **kw: fetch_or_relay(url, relay, **kw))
        try:
            return i, name, [x for x in READERS[src["type"]](name, src, getter) if location_ok(x, src, cfg)], None
        except Exception as exc:  # one broken source shouldn't stop the others
            return i, name, None, exc

    items, failures, ok_sources, results = [], 0, [], {}
    with ThreadPoolExecutor(8) as pool:
        for i, name, found, exc in sorted(pool.map(run, jobs), key=lambda r: r[0]):
            if exc is not None:
                failures += 1
                # only the exception type: messages can contain the URL
                why = type(exc).__name__
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if code:  # e.g. "HTTPError 403": the status code is safe to show
                    why += f" {code}"
                print(f"window {i}: failed ({why})", file=sys.stderr)
                results[name] = (None, why)
                continue
            print(f"window {i}: {len(found)} items")
            results[name] = (len(found), None)
            ok_sources.append(name)
            items += found
    stats = {"checks": len(jobs), "errors": failures}
    for item in items:
        item["_fp"] = fingerprint(item["id"])
        item["_closes"] = closes_on(item.get("closing"))
        if len(item["place"] or "") > 100:   # long country lists from remote boards (already filtered above)
            item["place"] = item["place"][:97].rstrip(" ,;") + "…"
    windows = {n: (labels[n], s["type"]) for n, s in cfg.get("sources", {}).items() if n in labels}

    def remember(stored_items):
        db = Database.open(os.getenv("KOI_DB_URL"))
        if db:
            db.record(windows, results, stored_items, stats)
            db.close()
        # leave a one-word note in health.json so problems are visible without logs
        h = load_json(HEALTH_PATH, {})
        h["db"] = Database.last_problem or "ok"
        HEALTH_PATH.write_text(json.dumps(h, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    if jobs and not ok_sources:
        if not args.dry_run:
            update_health(cfg, labels, results, stats)
            remember([])
        sys.exit("All windows failed.")

    channels = [n for n, on in (
        ("telegram", os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")),
        ("discord", os.getenv("DISCORD_WEBHOOK_URL")),
        ("whatsapp", os.getenv("WHATSAPP_PHONE") and os.getenv("WHATSAPP_APIKEY")),
    ) if on]
    if not channels and not (args.dry_run or args.seed):
        sys.exit("No notifier configured (see README).")

    seen = load_json(SEEN_PATH, [])
    # migrate any old plain-text ids to fingerprints
    seen = [s if re.fullmatch(r"[0-9a-f]{20}", s) else fingerprint(s) for s in seen]
    seen_set = set(seen)

    # A source seen for the first time is learned silently, so adding a company never floods you.
    new_fps = []
    # ("seeded2": every source was re-learned once after the memory grew from 5,000 posts to 50,000)
    fresh = {n for n in ok_sources if fingerprint(f"seeded2:{n}") not in seen_set}
    for n in fresh:
        new_fps.append(fingerprint(f"seeded2:{n}"))
        seen_set.add(new_fps[-1])
    learned = 0
    for item in items:
        if item["source"] in fresh:
            fp = fingerprint(item["id"])
            if fp not in seen_set:
                seen_set.add(fp); new_fps.append(fp); learned += 1
    if fresh:
        print(f"{len(fresh)} new window(s): remembered {learned} items quietly")

    items.sort(key=lambda x: x["published"] or datetime.min.replace(tzinfo=timezone.utc))
    sent, matched, fresh_posts, repeats = 0, 0, 0, 0
    maybes = []
    told = None   # same-post key -> (windows it came from, when first sent); fetched only if something matches
    db_told = False   # True when the database supplied the recently sent posts

    def already_told(item):
        """True when this very post already went out from another window (two boards carry the same advert,
        or one site lists it under several categories). A re-post in the same window still goes out, marked
        as seen before (that part needs the database)."""
        nonlocal told, db_told
        days = int(cfg.get("repeat_days", 21))
        if told is None:
            told = {}
            lf = Database.open(os.getenv("KOI_DB_URL")) if days else None
            if lf:
                try:
                    for t, o, w, at in sorted(lf.recently_sent(days), key=lambda r: r[3]):
                        told.setdefault(same_post_key(t, o), (set(), at))[0].add(w)
                    db_told = True
                except Exception as exc:
                    print(f"repeats: not checked ({type(exc).__name__})", file=sys.stderr)
                finally:
                    lf.close()
            told.pop("", None)
        key = same_post_key(item["title"], item["org"])
        if not key or not days:
            return False
        before = told.get(key)
        if before is None:
            # without the database, seen.json keeps a fingerprint of every post sent (see post_sent below)
            if not db_told and fingerprint(f"post:{key}") in seen_set:
                told[key] = ({""}, None)
                return True
            told[key] = ({item["source"]}, datetime.now(timezone.utc))
            return False
        if item["source"] in before[0]:
            item["_again"] = before[1]
            return False
        before[0].add(item["source"])
        return True

    def post_sent(item):
        """Remember a sent post by title + organisation (a fingerprint, like every other memory)."""
        key = same_post_key(item["title"], item["org"])
        if key:
            new_fps.append(fingerprint(f"post:{key}"))
            seen_set.add(new_fps[-1])

    for item in items:
        fp = fingerprint(item["id"])
        if fp in seen_set:
            continue
        seen_set.add(fp)
        fresh_posts += 1
        ok, tags = matches(item, cfg)
        item["_liked"] = ok
        if not ok and not args.seed and unsure(item, cfg):
            maybes.append(item)
        if args.seed or not ok:
            new_fps.append(fp)
            continue
        matched += 1
        item["stars"] = stars(item, cfg)
        item["_stars"], item["_tags"] = item["stars"], tags
        if verbose:
            print(f"  MATCH {'*' * item['stars']} [{labels[item['source']]}] {item['title']} - {item['org']} [{item['place'] or '-'}] {', '.join(tags)}")
        if args.dry_run:
            continue
        if already_told(item):   # the same post again (re-posted, or on another board): stay quiet
            new_fps.append(fp)
            repeats += 1
            continue
        label = labels[item["source"]]
        if any([send_telegram(item, tags, label, cfg), send_discord(item, tags, label), send_whatsapp(item, tags, label)]):
            new_fps.append(fp)
            post_sent(item)
            sent += 1
            item["_sent"] = datetime.now(timezone.utc)
            time.sleep(1)
        # if every channel failed, leave it unseen so the next run retries

    # second opinion on the ones the keywords weren't sure about (clear matches above went out already)
    opinions = second_opinion(maybes, cfg, labels) if maybes else {}
    for item in maybes:
        fit, st, reason = opinions.get(item["_fp"], ("no", 1, ""))
        if fit == "no":
            continue
        item.update(_liked=True, stars=st, _stars=st, _fit=fit, _reason=reason, _tags=[])
        matched += 1
        if verbose:
            print(f"  ORACLE {fit} {'*' * st} [{labels[item['source']]}] {item['title']} - {item['org']}")
        if args.dry_run:
            continue
        if already_told(item):
            repeats += 1
            continue
        label = labels[item["source"]]
        if any([send_telegram(item, [], label, cfg), send_discord(item, [], label), send_whatsapp(item, [], label)]):
            post_sent(item)
            sent += 1
            item["_sent"] = datetime.now(timezone.utc)
            time.sleep(1)
    if repeats:
        print(f"repeats: {repeats} kept quiet")
    if opinions:
        print(f"oracle: {len(maybes)} asked, {sum(1 for f, _, _ in opinions.values() if f != 'no')} kept")

    if args.dry_run:
        print(f"[dry run] {len(items)} items, {matched} would be sent.")
        return
    if SEND_LOG:
        lf = Database.open(os.getenv("KOI_DB_URL"))
        if lf:
            try:
                lf.note("send_log", {"at": datetime.now(timezone.utc).isoformat(),
                                     "recipients": len([c for c in (os.getenv("TELEGRAM_CHAT_ID") or "").split(",") if c.strip()]),
                                     "results": SEND_LOG[-12:]})
            except Exception:
                pass
            lf.close()
    # oldest first, but anything still listed (and each source's own marker) moves to the end, so trimming
    # only ever forgets posts that sites have taken down
    listed = {fingerprint(i["id"]) for i in items} | {fingerprint(f"seeded2:{n}") for n in ok_sources}
    keep = [f for f in seen if f not in listed] + [f for f in seen if f in listed] + new_fps
    SEEN_PATH.write_text(json.dumps(keep[-SEEN_LIMIT:], indent=0) + "\n", encoding="utf-8")
    stats.update(new=fresh_posts, sent=sent)
    notes = update_health(cfg, labels, results, stats, send=not args.seed)
    if notes:
        print(f"{notes} health note(s)")
    if not args.seed and os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
        h = load_json(HEALTH_PATH, {})
        if h.get("look") != LOOK and show_new_look(items, cfg, labels):
            h["look"] = LOOK
            HEALTH_PATH.write_text(json.dumps(h, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            print("new look shown")
    remember(items)
    if opinions:
        db = Database.open(os.getenv("KOI_DB_URL"))
        if db:
            try:
                db.save_opinions([(fp, f, st, rs) for fp, (f, st, rs) in opinions.items()])
            except Exception as exc:
                print(f"oracle: opinions not saved ({type(exc).__name__})", file=sys.stderr)
            finally:
                db.close()
    if not args.seed:
        scheduled_health_check(cfg)
        summarise_applications(cfg)
        follow_ups(cfg)
    if args.seed:
        print(f"Remembered {len(new_fps)} items.")
    else:
        print(f"{len(items)} items checked, {sent} ping(s) sent.")


if __name__ == "__main__":
    main()
