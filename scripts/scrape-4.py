"""
Web Summit Vancouver 2026 — full schedule scraper.

Pass 1: walk all 4 days, paginate, collect session URLs + basics.
Pass 2: visit each session → description, image, full speakers w/ photos.
Pass 3: visit each unique speaker page → bio (from meta tags, no browser needed).

Setup (once):
    pip install playwright requests
    playwright install chromium

Run:
    python scrape_websummit.py --skip-details      # listings only
    python scrape_websummit.py --resume --limit 5  # smoke-test enrichment
    python scrape_websummit.py --resume            # finish session enrichment
    python scrape_websummit.py --enrich-speakers   # bios (fast, HTTP only)
    python scrape_websummit.py --headful           # show browser (debug)
"""

import argparse
import hashlib
import html
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from playwright.sync_api import BrowserContext, Page, sync_playwright

# ---------------------------------------------------------------- config ----

DAYS = ["2026-05-11", "2026-05-12", "2026-05-13", "2026-05-14"]
SCHEDULE_URL = "https://vancouver.websummit.com/schedule/date/{day}/"

OUT_JSON = Path("schedule.json")
IMG_DIR = Path("images")
SESSION_IMG_DIR = IMG_DIR / "sessions"
SPEAKER_IMG_DIR = IMG_DIR / "speakers"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

SESSION_LINK_SEL = 'a[href*="/sessions/van26/"]'
PAGINATION_UL = 'ul[aria-label="Pagination"]'
NEXT_BTN = f'{PAGINATION_UL} li:last-child button:not([disabled])'

HIDE_COOKIE_BANNER_JS = """
const css = '#ccc, #ccc-overlay, #ccc-notify, #ccc-module { display:none !important; pointer-events:none !important; visibility:hidden !important; }';
const style = document.createElement('style');
style.textContent = css;
(document.head || document.documentElement).appendChild(style);
"""

TIME_RE = re.compile(
    r"(?P<day>May\s+\d+)\s*[•·]\s*"
    r"(?P<start>\d{1,2}[.:]\d{2}\s*[AP]M)\s*[-–]\s*"
    r"(?P<end>\d{1,2}[.:]\d{2}\s*[AP]M)",
    re.IGNORECASE,
)

TRACK_PREFIXES = [
    "Away from the stage", "Startup Showcase", "Commerce Summit",
    "Startup University", "Centre Stage", "AI Summit", "Marketing Summit",
    "Gaming Summit", "Film Summit", "Corporate Innovation Summit",
    "Fintech Summit", "Government Summit", "Growth Summit",
    "New Energy Summit", "New Media Summit", "Planet Summit",
    "Creative Summit", "New Venture Summit", "Meetup", "Masterclass",
    "Roundtable", "Workshop", "Mentor Hours", "Investor Meetings", "PITCH",
]

# ----------------------------------------------------------------- utils ----


def make_context(p, headless: bool) -> BrowserContext:
    browser = p.chromium.launch(headless=headless)
    ctx = browser.new_context(user_agent=UA)
    ctx.add_init_script(HIDE_COOKIE_BANNER_JS)
    return ctx


def parse_card_text(text: str, href: str, day: str) -> dict | None:
    text = " ".join(text.split())
    track = None
    for prefix in TRACK_PREFIXES:
        if text.startswith(prefix + " "):
            track = prefix
            text = text[len(prefix) + 1 :]
            break
    m = TIME_RE.search(text)
    if not m:
        return None
    title = text[: m.start()].strip()
    start = m.group("start").upper().replace(".", ":")
    end = m.group("end").upper().replace(".", ":")
    after = text[m.end() :].strip()
    parts = re.split(r"\+\d+\s*Speakers|Speakers", after, maxsplit=1)
    stage = parts[0].strip() if parts else after
    speakers_raw = parts[1].strip() if len(parts) > 1 else ""
    m2 = re.search(r"/sessions/van26/([0-9a-f-]{36})/([^/?#]+)", href)
    if not m2:
        return None
    return {
        "id": m2.group(1), "slug": m2.group(2), "day": day,
        "title": title, "track": track, "stage": stage,
        "start": start, "end": end,
        "speakers_raw": speakers_raw, "raw_text": text, "url": href,
    }


def safe_filename(s: str, ext: str = "jpg") -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", s).strip("-").lower()[:100]
    if not s:
        s = hashlib.md5(s.encode()).hexdigest()[:12]
    return f"{s}.{ext}"


def download(url: str, dest: Path) -> bool:
    if not url:
        return False
    if dest.exists() and dest.stat().st_size > 0:
        return True
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        r.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return True
    except Exception as e:
        print(f"  ! download failed: {url} ({e})", file=sys.stderr)
        return False


def ext_from_url(url: str, fallback: str = "jpg") -> str:
    path = urlparse(url).path
    for e in ("jpg", "jpeg", "png", "webp", "gif"):
        if path.lower().endswith("." + e):
            return e
    return fallback


# --------------------------------------------------- pass 1: schedule list --


def click_next_page(page: Page) -> bool:
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(250)
    btn = page.query_selector(NEXT_BTN)
    if not btn:
        ul = page.query_selector(PAGINATION_UL)
        if ul:
            print("  ! pagination present but next disabled (last page)")
        else:
            print(f"  ! no '{PAGINATION_UL}' found")
        return False
    try:
        btn.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    try:
        btn.click(timeout=2000)
        return True
    except Exception:
        try:
            btn.evaluate("el => el.click()")
            return True
        except Exception as e:
            print(f"  ! JS click also failed: {e}")
            return False


def scrape_day(page: Page, day: str) -> list[dict]:
    print(f"\n[{day}] loading schedule…", flush=True)
    page.goto(SCHEDULE_URL.format(day=day),
              wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector(SESSION_LINK_SEL, timeout=15000)
    except Exception:
        print(f"[{day}] no cards loaded", flush=True)
        return []

    sessions: dict[str, dict] = {}
    page_num = 1
    while True:
        try:
            page.wait_for_selector(SESSION_LINK_SEL, timeout=10000)
        except Exception:
            break
        new_count = 0
        for card in page.query_selector_all(SESSION_LINK_SEL):
            href = card.get_attribute("href") or ""
            if "/sessions/van26/" not in href:
                continue
            if not href.startswith("http"):
                href = "https://vancouver.websummit.com" + href
            txt = card.inner_text() or ""
            parsed = parse_card_text(txt, href, day)
            if parsed and parsed["id"] not in sessions:
                sessions[parsed["id"]] = parsed
                new_count += 1
        print(f"[{day}] page {page_num}: +{new_count} new (total {len(sessions)})",
              flush=True)

        try:
            first_card = page.query_selector(SESSION_LINK_SEL)
            url_before = first_card.get_attribute("href") if first_card else None
        except Exception:
            url_before = None

        if not click_next_page(page):
            print(f"[{day}] done at page {page_num}", flush=True)
            break

        for _ in range(25):
            page.wait_for_timeout(200)
            try:
                fc = page.query_selector(SESSION_LINK_SEL)
                url_now = fc.get_attribute("href") if fc else None
                if url_now and url_now != url_before:
                    break
            except Exception:
                pass

        page_num += 1
        if page_num > 60:
            print(f"[{day}] safety cap reached", flush=True)
            break

    return list(sessions.values())


# ------------------------------------------ pass 2: session detail pages ---

EXTRACT_SPEAKERS_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/attendees/van26/"]')) {
    const m = a.getAttribute('href').match(
      /\/attendees\/van26\/([0-9a-f-]{36})\/([^\/?#]+)/
    );
    if (!m) continue;
    const id = m[1], slug = m[2];
    if (seen.has(id)) continue;
    seen.add(id);

    let card = a.parentElement;
    let depth = 0;
    while (card && depth < 6) {
      if (card.querySelector('img')) break;
      card = card.parentElement;
      depth++;
    }
    if (!card) card = a.parentElement;

    const name = (a.innerText || '').trim();
    const cardText = (card.innerText || '').trim();
    const lines = cardText.split('\n').map(s => s.trim()).filter(Boolean);
    const dedup = [];
    for (const l of lines) {
      if (dedup[dedup.length - 1] !== l) dedup.push(l);
    }
    const nameIdx = dedup.findIndex(l => l === name);
    const after = nameIdx >= 0 ? dedup.slice(nameIdx + 1) : dedup;
    const title = after[0] || '';
    const company = after[1] || '';

    let imgUrl = '';
    for (const img of card.querySelectorAll('img')) {
      const src = img.getAttribute('src') || img.getAttribute('data-src') || '';
      if (!src) continue;
      if (/logo|favicon|icon/i.test(src)) continue;
      imgUrl = src.startsWith('//') ? 'https:' + src : src;
      break;
    }
    let href = a.getAttribute('href');
    if (!href.startsWith('http')) href = 'https://vancouver.websummit.com' + href;
    out.push({ id, slug, name, title, company, url: href, image_url: imgUrl });
  }
  return out;
}
"""


def enrich_session(page: Page, sess: dict) -> dict:
    try:
        page.goto(sess["url"], wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        sess["_enrich_error"] = f"goto: {e}"
        return sess
    page.wait_for_timeout(800)

    description = ""
    main = page.query_selector("main") or page.query_selector("article")
    if main:
        try:
            full_text = (main.inner_text() or "").strip()
        except Exception:
            full_text = ""
        if full_text:
            cut = re.split(r"\n\s*Speakers\s*\n", full_text, maxsplit=1)
            body = cut[0]
            cleaned = []
            for line in body.split("\n"):
                line = line.strip()
                if not line:
                    continue
                if line == sess.get("title", "").strip():
                    continue
                if re.search(r"May\s+\d+.*\d+[.:]\d+\s*[AP]M", line):
                    continue
                if "See full schedule" in line:
                    continue
                cleaned.append(line)
            description = " ".join(cleaned).strip()
            if len(description) < 30:
                description = ""
    sess["description"] = description

    hero_url = ""
    for img in page.query_selector_all("main img, article img"):
        src = img.get_attribute("src") or img.get_attribute("data-src") or ""
        if not src:
            continue
        if any(s in src.lower() for s in ("logo", "icon", "favicon")):
            continue
        if "imgix.net" in src and "crop=faces" in src:
            continue
        if src.startswith("//"):
            src = "https:" + src
        hero_url = src
        break
    sess["image_url"] = hero_url
    if hero_url:
        dest = SESSION_IMG_DIR / f"{sess['id']}.{ext_from_url(hero_url)}"
        if download(hero_url, dest):
            sess["image_path"] = str(dest)

    try:
        speakers_data = page.evaluate(EXTRACT_SPEAKERS_JS)
    except Exception as e:
        speakers_data = []
        sess["_speakers_error"] = str(e)

    speakers = []
    for sp in speakers_data:
        if sp.get("image_url"):
            dest = SPEAKER_IMG_DIR / safe_filename(
                sp["slug"], ext_from_url(sp["image_url"]))
            if download(sp["image_url"], dest):
                sp["image_path"] = str(dest)
        speakers.append(sp)
    sess["speakers"] = speakers
    return sess


# ----------------------------------------------- pass 3: speaker bios (HTTP)

# Bio + topic tags come straight from server-rendered meta tags. No browser
# needed — just a simple HTTP GET and a few regexes.
META_OG_DESC = re.compile(
    r'<meta\s+property=["\']og:description["\']\s+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
META_NAME_DESC = re.compile(
    r'<meta\s+name=["\']description["\']\s+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
META_OG_IMAGE = re.compile(
    r'<meta\s+property=["\']og:image["\']\s+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


def fetch_speaker_bio(url: str) -> dict:
    """Return {bio, hires_image_url} for one speaker URL via HTTP."""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
    except Exception as e:
        return {"_bio_error": str(e)}
    text = r.text

    bio = ""
    m = META_OG_DESC.search(text) or META_NAME_DESC.search(text)
    if m:
        bio = html.unescape(m.group(1)).strip()

    hires = ""
    m = META_OG_IMAGE.search(text)
    if m:
        cand = html.unescape(m.group(1)).strip()
        # og:image is often a social-card.png — skip those; we already
        # have a face-cropped headshot from pass 2.
        if "social-card" not in cand:
            hires = cand

    return {"bio": bio, "hires_image_url": hires}


def enrich_speakers_all(sessions: list[dict]) -> None:
    """Pass 3: fetch bio for every unique speaker, attach to each session."""
    # Build unique speaker URL set
    unique: dict[str, str] = {}  # id -> url
    for s in sessions:
        for sp in s.get("speakers", []) or []:
            if sp.get("id") and sp.get("url") and sp["id"] not in unique:
                # Skip if already has bio (resume behavior)
                if sp.get("bio"):
                    continue
                unique[sp["id"]] = sp["url"]

    print(f"\n[pass 3] enriching {len(unique)} unique speakers via HTTP…")
    cache: dict[str, dict] = {}
    for i, (sp_id, url) in enumerate(unique.items(), 1):
        if i % 25 == 0 or i == len(unique):
            print(f"  [{i}/{len(unique)}] {url.rsplit('/', 1)[-1]}", flush=True)
        cache[sp_id] = fetch_speaker_bio(url)
        time.sleep(0.15)  # be polite

    # Patch back into sessions
    patched = 0
    for s in sessions:
        for sp in s.get("speakers", []) or []:
            data = cache.get(sp.get("id"))
            if not data:
                continue
            if data.get("bio"):
                sp["bio"] = data["bio"]
                patched += 1
            if data.get("hires_image_url"):
                sp["hires_image_url"] = data["hires_image_url"]
            if data.get("_bio_error"):
                sp["_bio_error"] = data["_bio_error"]
    print(f"[pass 3] attached bios to {patched} speaker entries")


# --------------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-details", action="store_true")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--enrich-speakers", action="store_true",
                    help="Only run pass 3 — speaker bio enrichment via HTTP")
    args = ap.parse_args()

    for d in (SESSION_IMG_DIR, SPEAKER_IMG_DIR):
        d.mkdir(parents=True, exist_ok=True)
    headless = not args.headful

    # ----- speaker-only mode ------------------------------------------
    if args.enrich_speakers:
        if not OUT_JSON.exists():
            print(f"!! {OUT_JSON} not found — run pass 1 + 2 first")
            sys.exit(1)
        sessions = json.loads(OUT_JSON.read_text())
        print(f"Loaded {len(sessions)} sessions from {OUT_JSON}")
        enrich_speakers_all(sessions)
        OUT_JSON.write_text(json.dumps(sessions, indent=2, ensure_ascii=False))
        print(f"\nDone — {OUT_JSON.resolve()}")
        return

    # ----- pass 1 (or load existing) ---------------------------------
    if args.resume and OUT_JSON.exists():
        sessions = json.loads(OUT_JSON.read_text())
        print(f"Resumed from {OUT_JSON} ({len(sessions)} sessions)")
    else:
        with sync_playwright() as p:
            ctx = make_context(p, headless)
            page = ctx.new_page()
            collected: dict[str, dict] = {}
            for day in DAYS:
                try:
                    for s in scrape_day(page, day):
                        collected[s["id"]] = s
                except Exception as e:
                    print(f"[{day}] ERROR: {e}", file=sys.stderr)
            ctx.browser.close()
        sessions = list(collected.values())
        OUT_JSON.write_text(json.dumps(sessions, indent=2, ensure_ascii=False))
        print(f"\nPass 1 done — {len(sessions)} sessions → {OUT_JSON}")

    if args.skip_details:
        return

    # ----- pass 2: enrich sessions -----------------------------------
    todo = sessions
    if args.resume:
        todo = [s for s in sessions
                if not s.get("speakers") and not s.get("description")]
        print(f"Resume: {len(todo)} sessions need enrichment")
    if args.limit:
        todo = todo[: args.limit]
        print(f"Limit: enriching first {len(todo)}")

    with sync_playwright() as p:
        ctx = make_context(p, headless)
        page = ctx.new_page()
        for i, sess in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {sess['title'][:60]}", flush=True)
            try:
                enrich_session(page, sess)
                n_sp = len(sess.get("speakers", []))
                has_desc = "✓" if sess.get("description") else "✗"
                print(f"     speakers={n_sp} desc={has_desc}", flush=True)
            except Exception as e:
                sess["_enrich_error"] = str(e)
                print(f"  ! {e}", file=sys.stderr)
            if i % 20 == 0:
                OUT_JSON.write_text(
                    json.dumps(sessions, indent=2, ensure_ascii=False))
            time.sleep(0.3)
        ctx.browser.close()

    OUT_JSON.write_text(json.dumps(sessions, indent=2, ensure_ascii=False))
    print(f"\nPass 2 done — {OUT_JSON.resolve()}")
    print(f"Images: {SESSION_IMG_DIR.resolve()} / {SPEAKER_IMG_DIR.resolve()}")
    print("\nNext: python scrape_websummit.py --enrich-speakers")


if __name__ == "__main__":
    main()