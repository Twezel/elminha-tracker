import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests

ROOT_DIR = Path(__file__).resolve().parent
PAGES_FILE = ROOT_DIR / "pages.txt"
STATE_FILE = ROOT_DIR / "state.json"

MAX_SEEN_IDS = 2000
MAX_PENDING_POSTS = 50
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGES_PER_POST = 2
SHORT_TEXT_VISION_THRESHOLD = 80
DEFAULT_ACTOR_ID = "laptime~facebook-posts-scraper"
DEFAULT_CHAT_ID = "@Elminha_Tracker"
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
ALGERIA_TZ = timezone(timedelta(hours=1))

ALGERIAN_MONTH_DISPLAY: dict[int, str] = {
    1: "جانفي",
    2: "فيفري",
    3: "مارس",
    4: "أفريل",
    5: "ماي",
    6: "جوان",
    7: "جويلية",
    8: "أوت",
    9: "سبتمبر",
    10: "أكتوبر",
    11: "نوفمبر",
    12: "ديسمبر",
}

SCHOLARSHIP_KEYWORDS = (
    "منحة",
    "المنحة",
    "المنح الجامعية",
    "مخلفات",
    "بورس",
    "لابورس",
    "bourse",
    "bourses",
)

DISBURSEMENT_KEYWORDS = (
    "صب",
    "صبت",
    "تصب",
    "دفع",
    "تحويل",
    "حساباتكم",
    "حسابات",
    "مخلفات",
    "رزنامة",
    "موعد",
    "تاريخ",
    "versée",
    "versement",
    "virement",
)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def get_target_year_month(override: str = "") -> tuple[int, int]:
    """Return (year, month) from YYYY-MM override or current date in Algeria (UTC+1)."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", override.strip())
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12:
            return year, month
    now_dz = datetime.now(ALGERIA_TZ)
    return now_dz.year, now_dz.month


def normalize_page_url(url: str) -> str:
    """Resolve Facebook mobile /share/ page links to clean page URLs accepted by Apify."""
    if "facebook.com/share/" not in url or "facebook.com/share/p/" in url:
        return url
    current = url
    try:
        for _ in range(5):
            resp = requests.head(current, allow_redirects=False, timeout=15)
            location = resp.headers.get("Location")
            if not location:
                break
            parsed = urlparse(location)
            qs = parse_qs(parsed.query)
            if parsed.path == "/profile.php" and "id" in qs:
                return f"https://www.facebook.com/profile.php?{urlencode({'id': qs['id'][0]})}"
            match_people = re.search(r"/people/[^/]+/(\d+)", parsed.path)
            if match_people:
                return f"https://www.facebook.com/profile.php?id={match_people.group(1)}"
            current = location
            if "facebook.com/share/" not in current:
                clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                return clean.rstrip("/")
    except requests.RequestException as exc:
        print(f"Could not resolve share URL {url}: {exc}", flush=True)
    return url


def _parse_pages_lines(raw_lines: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    pending_label = ""
    pending_always = False
    pending_cookies = False

    for line in raw_lines:
        cleaned = line.strip()
        if not cleaned:
            pending_label = ""
            pending_always = False
            pending_cookies = False
            continue
        if cleaned.startswith("#"):
            comment_body = cleaned.lstrip("#").strip()
            if "@always" in comment_body.lower():
                pending_always = True
            if "@cookies" in comment_body.lower():
                pending_cookies = True
            label_clean = re.sub(
                r"@(?:always|cookies)\b", "", comment_body, flags=re.IGNORECASE
            ).strip()
            if label_clean and not label_clean.startswith("---"):
                pending_label = label_clean
            continue

        inline_always = "@always" in cleaned.lower()
        inline_cookies = "@cookies" in cleaned.lower()
        url_part = re.split(r"\s+#", cleaned, maxsplit=1)[0].strip()
        if not url_part:
            continue
        entries.append(
            {
                "url": normalize_page_url(url_part),
                "always": bool(pending_always or inline_always),
                "cookies": bool(pending_cookies or inline_cookies),
                "label": pending_label,
            }
        )
        pending_label = ""
        pending_always = False
        pending_cookies = False
    return entries


def load_pages_config() -> list[dict[str, Any]]:
    file_entries = (
        _parse_pages_lines(PAGES_FILE.read_text(encoding="utf-8").splitlines())
        if PAGES_FILE.exists()
        else []
    )
    override = os.getenv("PAGES_OVERRIDE", "").strip()
    if not override:
        return file_entries

    meta_by_id = {
        _page_identity(entry["url"]): entry
        for entry in file_entries
        if _page_identity(entry["url"])
    }
    override_entries = _parse_pages_lines(re.split(r"[\n,]+", override))
    for entry in override_entries:
        matched = meta_by_id.get(_page_identity(entry["url"]))
        if matched:
            if not entry["label"]:
                entry["label"] = matched["label"]
            if not entry["always"]:
                entry["always"] = matched["always"]
            if not entry["cookies"]:
                entry["cookies"] = matched.get("cookies", False)
    return override_entries


def load_pages() -> list[str]:
    return [entry["url"] for entry in load_pages_config()]


def _empty_state() -> dict[str, Any]:
    return {
        "initialized": False,
        "seen_ids": [],
        "sent_ids": [],
        "monthly_fetched": {},
        "muted_pages": {},
        "pending_posts": [],
        "monthly_summary": {},
        "summary_message_ids": {},
        "sent_alert_keys": {},
    }


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return _empty_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        seen_ids = data.get("seen_ids", [])
        sent_ids = data.get("sent_ids", [])
        monthly_fetched = data.get("monthly_fetched", {})
        muted_pages = data.get("muted_pages", {})
        pending_posts = data.get("pending_posts", [])
        monthly_summary = data.get("monthly_summary", {})
        summary_message_ids = data.get("summary_message_ids", {})
        sent_alert_keys = data.get("sent_alert_keys", {})
        if not isinstance(seen_ids, list):
            seen_ids = []
        if not isinstance(sent_ids, list):
            sent_ids = []
        if not isinstance(monthly_fetched, dict):
            monthly_fetched = {}
        if not isinstance(muted_pages, dict):
            muted_pages = {}
        if not isinstance(pending_posts, list):
            pending_posts = []
        if not isinstance(monthly_summary, dict):
            monthly_summary = {}
        if not isinstance(summary_message_ids, dict):
            summary_message_ids = {}
        if not isinstance(sent_alert_keys, dict):
            sent_alert_keys = {}
        clean_muted: dict[str, list[str]] = {}
        for month_k, urls in muted_pages.items():
            if isinstance(urls, list):
                clean_muted[str(month_k)] = [str(u) for u in urls if str(u).strip()]
        clean_pending = [p for p in pending_posts if isinstance(p, dict) and p.get("id")]
        clean_summary: dict[str, dict[str, str]] = {}
        for month_k, rec in monthly_summary.items():
            if isinstance(rec, dict):
                clean_summary[str(month_k)] = {
                    str(loc): str(dt)
                    for loc, dt in rec.items()
                    if str(loc).strip() and str(dt).strip()
                }
        clean_msg_ids: dict[str, int] = {}
        for month_k, mid in summary_message_ids.items():
            try:
                clean_msg_ids[str(month_k)] = int(mid)
            except (TypeError, ValueError):
                continue
        clean_alert_keys: dict[str, list[str]] = {}
        for month_k, keys in sent_alert_keys.items():
            if isinstance(keys, list):
                clean_alert_keys[str(month_k)] = [str(k) for k in keys if str(k).strip()]
        return {
            "initialized": bool(data.get("initialized", False)),
            "seen_ids": [str(x) for x in seen_ids],
            "sent_ids": [str(x) for x in sent_ids],
            "monthly_fetched": {str(k): int(v) for k, v in monthly_fetched.items()},
            "muted_pages": clean_muted,
            "pending_posts": clean_pending[-MAX_PENDING_POSTS:],
            "monthly_summary": clean_summary,
            "summary_message_ids": clean_msg_ids,
            "sent_alert_keys": clean_alert_keys,
        }
    except (json.JSONDecodeError, OSError, ValueError):
        return _empty_state()


def save_state(state: dict[str, Any]) -> None:
    seen_ids = state.get("seen_ids", [])
    sent_ids = state.get("sent_ids", [])
    pending_posts = state.get("pending_posts", [])
    muted_pages = state.get("muted_pages", {})
    monthly_summary = state.get("monthly_summary", {})
    summary_message_ids = state.get("summary_message_ids", {})
    sent_alert_keys = state.get("sent_alert_keys", {})
    if len(seen_ids) > MAX_SEEN_IDS:
        seen_ids = seen_ids[-MAX_SEEN_IDS:]
    if len(sent_ids) > MAX_SEEN_IDS:
        sent_ids = sent_ids[-MAX_SEEN_IDS:]
    if len(pending_posts) > MAX_PENDING_POSTS:
        pending_posts = pending_posts[-MAX_PENDING_POSTS:]
    # Keep only the 3 most recent months in monthly maps so old months prune automatically.
    if isinstance(muted_pages, dict) and len(muted_pages) > 3:
        recent_keys = sorted(muted_pages.keys())[-3:]
        muted_pages = {k: muted_pages[k] for k in recent_keys}
    if isinstance(monthly_summary, dict) and len(monthly_summary) > 3:
        recent_keys = sorted(monthly_summary.keys())[-3:]
        monthly_summary = {k: monthly_summary[k] for k in recent_keys}
    if isinstance(summary_message_ids, dict) and len(summary_message_ids) > 3:
        recent_keys = sorted(summary_message_ids.keys())[-3:]
        summary_message_ids = {k: summary_message_ids[k] for k in recent_keys}
    if isinstance(sent_alert_keys, dict) and len(sent_alert_keys) > 3:
        recent_keys = sorted(sent_alert_keys.keys())[-3:]
        sent_alert_keys = {k: sent_alert_keys[k] for k in recent_keys}
    payload = {
        "initialized": bool(state.get("initialized", False)),
        "seen_ids": seen_ids,
        "sent_ids": sent_ids,
        "monthly_fetched": state.get("monthly_fetched", {}),
        "muted_pages": muted_pages,
        "pending_posts": pending_posts,
        "monthly_summary": monthly_summary,
        "summary_message_ids": summary_message_ids,
        "sent_alert_keys": sent_alert_keys,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp_path = STATE_FILE.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(STATE_FILE)


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> int | None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=30,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            if not resp.ok:
                raise RuntimeError(
                    f"Telegram API error ({resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram returned ok=false: {data}")
            result = data.get("result")
            if isinstance(result, dict) and result.get("message_id") is not None:
                return int(result["message_id"])
            return None
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            raise
    if last_exc:
        raise last_exc
    return None


def delete_telegram_message(bot_token: str, chat_id: str, message_id: int) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/deleteMessage"
    for attempt in range(2):
        try:
            resp = requests.post(
                url,
                json={"chat_id": chat_id, "message_id": int(message_id)},
                timeout=20,
            )
            if resp.ok and resp.json().get("ok"):
                return True
            if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(2.0)
                continue
            print(
                f"Could not delete previous summary message {message_id} "
                f"({resp.status_code}): {resp.text[:200]}",
                flush=True,
            )
            return False
        except requests.RequestException as exc:
            if attempt == 0:
                time.sleep(2.0)
                continue
            print(f"Error deleting previous summary message {message_id}: {exc}", flush=True)
            return False
    return False


def build_apify_payload(
    actor_path: str,
    pages: list[str],
    results_per_page: int,
    published_after: str,
    only_new: bool = False,
    monitor_name: str = "elminha-tracker",
    max_items: int = 80,
) -> dict[str, Any]:
    if "automly" in actor_path:
        payload: dict[str, Any] = {
            "pages": pages,
            "resultsPerPage": results_per_page,
            "includePageDetails": False,
        }
        if published_after:
            payload["postsPublishedAfter"] = published_after
        return payload

    # Default schema for laptime/facebook-posts-scraper (and compatible Actors)
    payload = {
        "startUrls": pages,
        "maxPostsPerPage": results_per_page,
        "maxItems": max_items,
    }
    if published_after:
        payload["postedAfter"] = published_after
    if only_new:
        payload["onlyNew"] = True
        payload["monitorName"] = monitor_name
    return payload


def fetch_posts_from_apify(
    apify_token: str,
    pages: list[str],
    results_per_page: int,
    actor_id: str = DEFAULT_ACTOR_ID,
    published_after: str = "",
    only_new: bool = False,
    monitor_name: str = "elminha-tracker",
    max_items: int = 80,
) -> list[dict[str, Any]]:
    actor_path = actor_id.replace("/", "~")
    url = f"https://api.apify.com/v2/acts/{actor_path}/run-sync-get-dataset-items"
    headers = {"Authorization": f"Bearer {apify_token}"}

    payload = build_apify_payload(
        actor_path,
        pages,
        results_per_page,
        published_after,
        only_new=only_new,
        monitor_name=monitor_name,
        max_items=max_items,
    )
    resp = None
    for attempt in range(2):
        try:
            resp = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=240,
            )
            if resp.status_code in (429, 502, 503, 504) and attempt == 0:
                time.sleep(3.0)
                continue
            break
        except requests.RequestException:
            if attempt == 0:
                time.sleep(3.0)
                continue
            raise
    assert resp is not None

    # Retry without includePageDetails if the Actor rejects unknown properties.
    if resp.status_code == 400 and "includePageDetails" in resp.text:
        print("Retrying Apify request without includePageDetails...", flush=True)
        payload.pop("includePageDetails", None)
        resp = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=240,
        )

    if not resp.ok:
        raise RuntimeError(
            f"Apify API error ({resp.status_code}): {resp.text[:400]}"
        )

    items = resp.json()
    if not isinstance(items, list):
        raise RuntimeError(f"Unexpected Apify response format: {type(items)}")

    return [
        row
        for row in items
        if isinstance(row, dict)
        and str(row.get("type", "post")).lower() not in {"page", "pageinfo", "profile", "error"}
    ]


def parse_fb_cookies(raw_json: str) -> list[dict[str, Any]]:
    """Parse Facebook cookies from Cookie-Editor JSON array or simple key/value dict."""
    text = raw_json.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []

    same_site_map = {
        "no_restriction": "None",
        "none": "None",
        "lax": "Lax",
        "strict": "Strict",
        "unspecified": "Lax",
    }
    cookies: list[dict[str, Any]] = []

    if isinstance(data, dict):
        for k, v in data.items():
            if k and v is not None:
                cookies.append(
                    {
                        "name": str(k),
                        "value": str(v),
                        "domain": ".facebook.com",
                        "path": "/",
                        "secure": True,
                        "sameSite": "Lax",
                    }
                )
    elif isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = item.get("value")
            if not name or value is None:
                continue
            domain = str(item.get("domain") or ".facebook.com").strip()
            if "facebook.com" not in domain:
                continue
            cookie: dict[str, Any] = {
                "name": name,
                "value": str(value),
                "domain": domain,
                "path": str(item.get("path") or "/"),
                "secure": bool(item.get("secure", True)),
                "httpOnly": bool(item.get("httpOnly", False)),
                "sameSite": same_site_map.get(
                    str(item.get("sameSite") or "Lax").lower(), "Lax"
                ),
            }
            exp = item.get("expirationDate") or item.get("expires")
            if isinstance(exp, (int, float)) and exp > 0:
                cookie["expires"] = float(exp)
            cookies.append(cookie)

    names = {c["name"] for c in cookies}
    if "c_user" not in names or "xs" not in names:
        return []
    return cookies


def _extract_id_from_fb_href(href: str) -> str:
    if not href:
        return ""
    for pattern in (
        r"story_fbid=(\d+)",
        r"/posts/(?:pfbid[\w]+|(\d+))",
        r"/permalink/(\d+)",
        r"fbid=(\d+)",
    ):
        match = re.search(pattern, href)
        if match:
            return match.group(1) or match.group(0).split("/")[-1]
    return ""


def fetch_posts_with_cookies(
    cookies_json: str,
    pages: list[str],
    results_per_page: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch posts from Facebook pages using authenticated secondary-account cookies via Playwright.

    Returns (posts, failed_pages). Any failed page automatically falls back to Apify.
    """
    cookies = parse_fb_cookies(cookies_json)
    if not cookies:
        print(
            "FB_COOKIES_JSON is invalid or missing c_user/xs; falling back to Apify.",
            flush=True,
        )
        return [], list(pages)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "Playwright is not installed; falling back to Apify for cookie pages.",
            flush=True,
        )
        return [], list(pages)

    all_posts: list[dict[str, Any]] = []
    failed_pages: list[str] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    extract_js = """
    (limit) => {
      const commentRe = /^(comment|reply|commentaire|r[eé]ponse|تعليق|رد)/i;
      let candidates = Array.from(document.querySelectorAll('div[aria-posinset]'));
      if (candidates.length === 0) {
        candidates = Array.from(document.querySelectorAll('div[role="article"]'));
      }
      const results = [];
      const seen = new Set();
      for (const art of candidates) {
        if (results.length >= limit) break;
        const label = (art.getAttribute('aria-label') || '').trim();
        if (commentRe.test(label)) continue;
        if (art.parentElement && art.parentElement.closest('div[aria-posinset]')) continue;

        let postUrl = '';
        const links = Array.from(art.querySelectorAll('a[href]'));
        for (const a of links) {
          if (a.closest('[aria-label^="Comment"], [aria-label^="Reply"], [aria-label^="تعليق"], [aria-label^="Commentaire"]')) continue;
          const href = a.href || '';
          if (
            href.includes('/posts/') ||
            href.includes('story_fbid=') ||
            href.includes('pfbid') ||
            href.includes('/permalink/') ||
            href.includes('/photo') ||
            href.includes('/videos/')
          ) {
            postUrl = href.split('&__cft__')[0].split('?__cft__')[0];
            break;
          }
        }

        const isInsideComment = (el) => {
          let cur = el;
          while (cur && cur !== art) {
            const al = (cur.getAttribute && cur.getAttribute('aria-label')) || '';
            if (commentRe.test(al)) return true;
            if (cur.tagName === 'FORM') return true;
            cur = cur.parentElement;
          }
          return false;
        };

        // Collect message text including colored-background posts, excluding comments
        const textParts = [];
        const addText = (raw) => {
          const t = (raw || '').trim();
          if (!t) return;
          for (let i = 0; i < textParts.length; i++) {
            if (textParts[i] === t || textParts[i].includes(t)) return;
            if (t.includes(textParts[i])) {
              textParts[i] = t;
              return;
            }
          }
          textParts.push(t);
        };
        const msgNodes = art.querySelectorAll('[data-ad-preview="message"], [data-ad-comet-preview="message"]');
        if (msgNodes.length > 0) {
          for (const n of msgNodes) {
            if (isInsideComment(n)) continue;
            addText(n.innerText);
          }
        }
        if (textParts.length === 0) {
          const dirNodes = art.querySelectorAll('div[dir="auto"]');
          for (const n of dirNodes) {
            if (isInsideComment(n) || n.closest('[role="button"]')) continue;
            const t = (n.innerText || '').trim();
            if (t.length >= 15) addText(t);
          }
        }
        const text = textParts.join('\\n').trim();

        const imgs = [];
        for (const img of art.querySelectorAll('img[src]')) {
          if (isInsideComment(img)) continue;
          const src = img.src || '';
          const w = img.naturalWidth || img.width || 0;
          const h = img.naturalHeight || img.height || 0;
          if (src.includes('scontent') && (w >= 150 || h >= 150) && !imgs.includes(src)) {
            imgs.push(src);
          }
        }

        if (!text && imgs.length === 0) continue;
        const key = postUrl || text.slice(0, 100);
        if (seen.has(key)) continue;
        seen.add(key);

        results.push({
          url: postUrl,
          text: text,
          imageUrls: imgs.slice(0, 2),
        });
      }
      return results;
    }
    """

    # Force Arabic locale so Facebook does not auto-translate Arabic posts into English.
    cookies = [c for c in cookies if c["name"] != "locale"]
    cookies.append(
        {
            "name": "locale",
            "value": "ar_AR",
            "domain": ".facebook.com",
            "path": "/",
            "secure": True,
            "sameSite": "Lax",
        }
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1366, "height": 900},
                locale="ar-DZ",
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            context.add_cookies(cookies)
            page = context.new_page()

            for idx, page_url in enumerate(pages):
                if idx > 0:
                    time.sleep(2.0)
                try:
                    page.goto(page_url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(2500)

                    current_url = page.url.lower()
                    if any(flag in current_url for flag in ("/login", "/checkpoint", "/recover")):
                        print(
                            f"FB_COOKIES_EXPIRED: Redirected to {page.url} on {page_url}; "
                            "falling back to Apify.",
                            flush=True,
                        )
                        failed_pages.extend(pages[idx:])
                        break

                    if page.locator('input[name="email"]').count() > 0:
                        print(
                            f"FB_COOKIES_EXPIRED: Login form detected on {page_url}; "
                            "falling back to Apify.",
                            flush=True,
                        )
                        failed_pages.extend(pages[idx:])
                        break

                    # Extract incrementally starting at scrollY=0 so Facebook's
                    # virtualized feed never unmounts the newest top posts.
                    raw_rows: list[dict[str, Any]] = []
                    seen_row_keys: set[str] = set()
                    scrolls = max(2, min(4, results_per_page))
                    for step in range(scrolls + 1):
                        if step > 0:
                            page.evaluate("window.scrollBy(0, 900)")
                            page.wait_for_timeout(1200)

                        # Expand "See more" buttons if visible
                        for btn_text in ("عرض المزيد", "Voir plus", "See more"):
                            btns = page.locator(f'div[role="button"]:has-text("{btn_text}")')
                            count = min(btns.count(), 4)
                            for b_idx in range(count):
                                try:
                                    btns.nth(b_idx).click(timeout=800)
                                except Exception:
                                    pass

                        batch = page.evaluate(extract_js, results_per_page)
                        for row in batch:
                            rkey = str(row.get("url") or "").strip() or str(row.get("text") or "")[:100]
                            if rkey and rkey not in seen_row_keys:
                                seen_row_keys.add(rkey)
                                raw_rows.append(row)
                                if len(raw_rows) >= results_per_page:
                                    break
                        if len(raw_rows) >= results_per_page:
                            break

                    if not raw_rows:
                        print(
                            f"Cookie scraper returned 0 posts for {page_url}; falling back to Apify.",
                            flush=True,
                        )
                        failed_pages.append(page_url)
                        continue

                    for row in raw_rows:
                        href = str(row.get("url") or "").strip()
                        pid = _extract_id_from_fb_href(href)
                        if not pid:
                            # Deterministic short fallback ID from page + text
                            snippet_key = re.sub(r"\s+", " ", str(row.get("text") or "")).strip()[:80]
                            if not snippet_key:
                                continue
                            digest = hashlib.sha256(
                                f"{page_url}|{snippet_key}".encode("utf-8")
                            ).hexdigest()[:16]
                            pid = f"ck_{digest}"
                        all_posts.append(
                            {
                                "id": pid,
                                "url": href or page_url,
                                "text": str(row.get("text") or "").strip(),
                                "imageUrls": row.get("imageUrls") or [],
                                "createdAt": now_iso,
                                "inputUrl": page_url,
                                "pageUrl": page_url,
                                "type": "post",
                            }
                        )
                    print(
                        f"Cookie scraper fetched {len(raw_rows)} post(s) from {page_url}.",
                        flush=True,
                    )
                except Exception as exc:
                    print(
                        f"Cookie scraper error on {page_url}: {exc}; falling back to Apify.",
                        flush=True,
                    )
                    failed_pages.append(page_url)

            browser.close()
    except Exception as exc:
        print(f"Cookie scraper failed to start: {exc}; falling back to Apify.", flush=True)
        return [], list(pages)

    return all_posts, failed_pages


def extract_post_created_at(post: dict[str, Any]) -> str:
    for key in ("createdAt", "time"):
        val = post.get(key)
        if val:
            return str(val).strip()
    ts = post.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        # Handle milliseconds timestamps gracefully
        if ts > 1e12:
            ts = ts / 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return ""


def _append_unique_text(parts: list[str], value: Any) -> None:
    text = str(value or "").strip()
    if text and text not in "\n".join(parts):
        parts.append(text)


def extract_post_text(post: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("text", "message", "caption", "linkTitle", "linkDescription"):
        _append_unique_text(parts, post.get(key))

    shared = post.get("sharedPost")
    if isinstance(shared, dict):
        for key in ("text", "message", "caption"):
            _append_unique_text(parts, shared.get(key))

    _append_unique_text(parts, post.get("sharedPostText"))

    attachments = post.get("attachments")
    if isinstance(attachments, list):
        for att in attachments:
            if isinstance(att, dict):
                for key in ("title", "description", "text", "caption"):
                    _append_unique_text(parts, att.get(key))

    media = post.get("media")
    if isinstance(media, list):
        for item in media:
            if isinstance(item, dict):
                for key in ("ocrText", "accessibility_caption", "caption", "alt"):
                    _append_unique_text(parts, item.get(key))

    return "\n\n".join(parts).strip()


def _page_identity(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    if parsed.path.rstrip("/") == "/profile.php" and "id" in qs and qs["id"]:
        return f"id:{qs['id'][0].strip()}"
    match_people = re.search(r"/people/[^/]+/(\d+)", parsed.path)
    if match_people:
        return f"id:{match_people.group(1)}"
    segments = [seg for seg in parsed.path.split("/") if seg]
    if segments:
        first = segments[0].lower()
        if first not in {"watch", "reel", "reels", "story.php", "permalink.php", "photo", "photo.php", "share"}:
            return f"slug:{first}"
    return ""


def match_post_to_page(
    post: dict[str, Any], page_entries: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if not page_entries:
        return None
    by_identity: dict[str, dict[str, Any]] = {}
    for entry in page_entries:
        ident = _page_identity(entry["url"])
        if ident:
            by_identity[ident] = entry

    candidate_urls: list[str] = []
    for key in ("inputUrl", "pageUrl", "facebookUrl", "authorUrl", "url"):
        val = post.get(key)
        if isinstance(val, str) and val.strip():
            candidate_urls.append(val.strip())
    for nested_key in ("user", "author", "page"):
        nested = post.get(nested_key)
        if isinstance(nested, dict):
            for sub_key in ("url", "profileUrl", "link"):
                val = nested.get(sub_key)
                if isinstance(val, str) and val.strip():
                    candidate_urls.append(val.strip())
            if nested.get("id"):
                ident = f"id:{str(nested['id']).strip()}"
                if ident in by_identity:
                    return by_identity[ident]

    for id_key in ("pageId", "authorId", "userId"):
        val = post.get(id_key)
        if val:
            ident = f"id:{str(val).strip()}"
            if ident in by_identity:
                return by_identity[ident]

    for url in candidate_urls:
        ident = _page_identity(url)
        if ident and ident in by_identity:
            return by_identity[ident]
    return None


def extract_post_image_urls(post: dict[str, Any]) -> list[str]:
    urls: list[str] = []

    def add_url(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        u = candidate.strip()
        if not u.startswith(("http://", "https://")):
            return
        parsed = urlparse(u)
        host = parsed.netloc.lower()
        lower_path = parsed.path.lower()
        if lower_path.endswith((".mp4", ".mov", ".webm", ".m3u8")):
            return
        # Skip Facebook HTML page links (e.g. /photo/?fbid=...) so they don't crowd out real image CDN URLs.
        if host.endswith("facebook.com") and not lower_path.endswith(
            (".jpg", ".jpeg", ".png", ".webp", ".gif")
        ):
            return
        if u not in urls:
            urls.append(u)

    for key in ("media_urls", "imageUrls", "images"):
        val = post.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    add_url(item)
                elif isinstance(item, dict):
                    for sub in ("url", "uri", "src", "thumbnail", "photo"):
                        add_url(item.get(sub))

    add_url(post.get("thumbnailUrl"))

    media = post.get("media")
    if isinstance(media, list):
        for item in media:
            if isinstance(item, str):
                add_url(item)
            elif isinstance(item, dict):
                media_type = str(item.get("type") or item.get("__typename") or "").lower()
                if "video" in media_type:
                    add_url(item.get("thumbnail"))
                    continue
                for sub in ("thumbnail", "photo", "image", "url", "uri", "src"):
                    val = item.get(sub)
                    if isinstance(val, dict):
                        add_url(val.get("uri") or val.get("url"))
                    else:
                        add_url(val)

    return urls[:MAX_IMAGES_PER_POST]


def download_image_as_inline_part(url: str) -> dict[str, Any] | None:
    for attempt in range(2):
        try:
            resp = requests.get(
                url,
                timeout=15,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if not resp.ok:
                if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(1.5)
                    continue
                return None
            content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                return None
            raw = resp.content
            if not raw or len(raw) > MAX_IMAGE_BYTES:
                return None
            return {
                "inlineData": {
                    "mimeType": content_type,
                    "data": base64.b64encode(raw).decode("ascii"),
                }
            }
        except requests.RequestException:
            if attempt == 0:
                time.sleep(1.5)
                continue
            return None
    return None


def extract_post_id(post: dict[str, Any]) -> str:
    for key in ("id", "postId"):
        val = post.get(key)
        if val:
            return str(val).strip()
    url = str(post.get("url") or "").strip()
    if url:
        match_fbid = re.search(r"story_fbid=(\d+)", url)
        if match_fbid:
            return match_fbid.group(1)
        return url
    return ""


def parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            return None
        try:
            obj = json.loads(match.group(0))
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None


def clean_alert_text(raw: str) -> str:
    """Strip URLs, extra blank lines, and duplicate leading alert emojis."""
    text = re.sub(r"https?://\S+", "", raw).strip()
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    lines[0] = re.sub(r"^[\s🚨]+", "", lines[0]).strip()
    lines = [line for line in lines if line]
    return "\n".join(lines).strip()


def format_alert_message(alert_text: str) -> str:
    cleaned = clean_alert_text(alert_text)
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    first = lines[0]
    if ":" in first:
        loc_part, rest = first.split(":", 1)
        loc_clean = loc_part.strip()
        if loc_clean and "مديرية الخدمات الجامعية" not in loc_clean:
            loc_clean = re.sub(r"^(?:طلبة|طالبات|ولاية|الخدمات الجامعية)\s+", "", loc_clean).strip()
            if loc_clean:
                lines[0] = f"مديرية الخدمات الجامعية {loc_clean} : {rest.strip()}"
    return f"🚨 {'\n'.join(lines)}"


def _norm_ar(text: str) -> str:
    s = re.sub(r"[\(\)\[\]\-–—_،,.:/]+", " ", str(text or "")).strip().lower()
    s = re.sub(r"[أإآ]", "ا", s)
    s = s.replace("ة", "ه").replace("ى", "ي")
    s = re.sub(r"\bعاصمه\b", "جزائر", s)
    s = re.sub(r"\bالعاصمه\b", "جزائر", s)
    tokens = [re.sub(r"^ال", "", tok) for tok in s.split() if tok]
    return " ".join(tokens)


ALGERIAN_WILAYAS: tuple[str, ...] = (
    "أدرار", "الشلف", "الأغواط", "أم البواقي", "باتنة", "بجاية", "بسكرة", "بشار",
    "البليدة", "البويرة", "تمنراست", "تبسة", "تلمسان", "تيارت", "تيزي وزو",
    "الجزائر", "الجلفة", "جيجل", "سطيف", "سعيدة", "سكيكدة", "سيدي بلعباس",
    "عنابة", "قالمة", "قسنطينة", "المدية", "مستغانم", "المسيلة", "معسكر",
    "ورقلة", "وهران", "البيض", "إليزي", "برج بوعريريج", "بومرداس", "الطارف",
    "تندوف", "تيسمسيلت", "الوادي", "خنشلة", "سوق أهراس", "تيبازة", "ميلة",
    "عين الدفلى", "النعامة", "عين تموشنت", "غرداية", "غليزان", "تيميمون",
    "برج باجي مختار", "أولاد جلال", "بني عباس", "عين صالح", "عين قزام",
    "تقرت", "جانت", "المغير", "المنيعة",
    # Common spelling variants used in Algerian posts
    "تامنراست", "تامنغست", "تمنغست", "توبيرت", "توقرت", "عين تيموشنت",
    "قالمه", "غردايه", "عنابه", "قسنطينه", "بلعباس", "برج بوعريرج",
    "وادي سوف", "سوف", "دالي ابراهيم", "خروبة", "باب الزوار", "الجزائر العاصمة",
)
_ALGERIAN_WILAYAS_NORM: tuple[str, ...] = tuple(
    w for w in (_norm_ar(name) for name in ALGERIAN_WILAYAS) if w
)


def has_valid_algerian_wilaya(location_text: str) -> bool:
    """Return True only if location_text contains a real Algerian wilaya name."""
    norm = _norm_ar(location_text)
    if not norm:
        return False
    padded = f" {norm} "
    return any(f" {w} " in padded for w in _ALGERIAN_WILAYAS_NORM)


def _format_ddmmyyyy(created_at: str) -> str:
    if created_at:
        try:
            iso = created_at.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(ALGERIA_TZ).strftime("%d/%m/%Y")
        except ValueError:
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", created_at)
            if m:
                return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return datetime.now(ALGERIA_TZ).strftime("%d/%m/%Y")


def _extract_date_str(text: str) -> str:
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(text or ""))
    if not m:
        return ""
    return f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}"


def _describe_disbursement(alert_text: str, date_str: str, target_month: int = 0) -> str:
    """Build a concise Arabic summary of what was disbursed + date for the monthly summary."""
    norm = _norm_ar(alert_text)
    mentioned: list[int] = []
    for m_num, m_name in ALGERIAN_MONTH_DISPLAY.items():
        if _norm_ar(m_name) in norm:
            mentioned.append(m_num)

    has_arrears = any(k in norm for k in ("مخلفات", "بقايا", "متاخرات"))
    has_three_months = any(
        k in norm for k in ("اشهر ثلاث", "ثلاثه اشهر", "ثلاث اشهر", "3 اشهر", "ثلاثي")
    )

    if target_month and target_month in mentioned:
        cur_name = ALGERIAN_MONTH_DISPLAY[target_month]
        others = [ALGERIAN_MONTH_DISPLAY[m] for m in mentioned if m != target_month]
        if others:
            what = f"تم صب منحة {cur_name} ومخلفات ({'/'.join(others)})"
        elif has_arrears:
            what = f"تم صب منحة {cur_name} مع المخلفات"
        else:
            what = f"تم صب منحة {cur_name}"
    elif has_three_months:
        what = "تم صب منحة 3 أشهر"
    elif mentioned:
        names = [ALGERIAN_MONTH_DISPLAY[m] for m in mentioned]
        if has_arrears or len(names) > 1:
            what = f"تم صب مخلفات ({'/'.join(names)})"
        else:
            what = f"تم صب منحة {names[0]}"
    elif has_arrears:
        what = "تم صب المخلفات"
    else:
        what = "تم الصب"

    return f"{what} بتاريخ {date_str}" if date_str else what


def extract_summary_entry(
    alert_text: str,
    created_at: str,
    tracked_labels: list[str],
    fallback_label: str = "",
    target_month: int = 0,
) -> tuple[str, str]:
    """Extract canonical (location_label, descriptive_disbursement_with_date) from an alert."""
    cleaned = clean_alert_text(alert_text)
    first_line = cleaned.splitlines()[0] if cleaned else ""
    raw_loc = ""
    if ":" in first_line:
        raw_loc = first_line.split(":", 1)[0].strip()
    raw_loc = re.sub(
        r"^(?:طلبة|طالبات|ولاية|مديرية الخدمات الجامعية|مديرية|إقامة|اقامة)\s+",
        "",
        raw_loc,
    ).strip()
    if not raw_loc:
        raw_loc = fallback_label.strip()

    # Match to a canonical tracked label from pages.txt when possible.
    canonical = raw_loc
    norm_loc = _norm_ar(raw_loc)
    if norm_loc and tracked_labels:
        for lbl in tracked_labels:
            if _norm_ar(lbl) == norm_loc:
                canonical = lbl
                break
        else:
            # Partial match if single unique tracked label matches the normalized tokens
            loc_tokens = set(norm_loc.split())
            matches = [
                lbl
                for lbl in tracked_labels
                if loc_tokens and set(_norm_ar(lbl).split()).issubset(loc_tokens)
            ]
            if len(matches) == 1:
                canonical = matches[0]
            else:
                matches_rev = [
                    lbl
                    for lbl in tracked_labels
                    if loc_tokens and loc_tokens.issubset(set(_norm_ar(lbl).split()))
                ]
                if len(matches_rev) == 1:
                    canonical = matches_rev[0]

    date_str = _extract_date_str(cleaned) or _format_ddmmyyyy(created_at)
    summary_val = _describe_disbursement(cleaned, date_str, target_month=target_month)
    return canonical, summary_val


def extract_alert_dedup_keys(
    alert_text: str,
    loc_key: str,
    date_str: str,
) -> list[str]:
    """Generate normalized deduplication keys to block duplicate alerts across different pages."""
    keys: list[str] = []
    norm_loc = _norm_ar(loc_key) if loc_key else ""
    norm_text = _norm_ar(alert_text)
    pure_date = _extract_date_str(date_str) or date_str

    if norm_loc and pure_date:
        keys.append(f"loc_date:{norm_loc}|{pure_date}")

    if norm_loc:
        for month_num, month_name in ALGERIAN_MONTH_DISPLAY.items():
            if _norm_ar(month_name) in norm_text:
                keys.append(f"loc_month:{norm_loc}|{month_num:02d}")

    if norm_text:
        keys.append(f"text:{norm_text[:120]}")

    return keys


def build_summary_message(
    target_year: int,
    target_month: int,
    tracked_labels: list[str],
    month_records: dict[str, str],
    newly_added: list[str],
) -> str:
    """Build the full monthly disbursement summary with newly added wilayas at the bottom."""
    month_label = ALGERIAN_MONTH_DISPLAY[target_month]
    header = f"📊 ملخص صب المنحة الجامعية — {month_label} {target_year}"

    new_ordered: list[str] = []
    for key in newly_added:
        if key and key in month_records and key not in new_ordered:
            new_ordered.append(key)
    new_set = set(new_ordered)

    lines: list[str] = [header, ""]
    seen_labels: set[str] = set()

    # 1. All tracked DOU labels from pages.txt (except newly added ones, which go at the bottom)
    for lbl in tracked_labels:
        if not lbl or lbl in seen_labels:
            continue
        seen_labels.add(lbl)
        if lbl in new_set:
            continue
        if lbl in month_records:
            val = month_records[lbl]
            icon = "✅" if _extract_date_str(val) else "⏳"
            lines.append(f"{icon} {lbl} : {val}")
        else:
            lines.append(f"⏳ {lbl} : لم تتم بعد")

    # 2. Any additional disbursed wilayas not listed in pages.txt (e.g., from general pages)
    for lbl, dt in month_records.items():
        if lbl in seen_labels or lbl in new_set:
            continue
        seen_labels.add(lbl)
        icon = "✅" if _extract_date_str(dt) else "⏳"
        lines.append(f"{icon} {lbl} : {dt}")

    # 3. Newly disbursed wilaya(s) highlighted at the bottom
    if new_ordered:
        lines.append("")
        for lbl in new_ordered:
            lines.append(f"🆕 {lbl} : {month_records[lbl]}")

    msg = "\n".join(lines).strip()
    if len(msg) > 4000:
        msg = msg[:3997].rstrip() + "..."
    return msg


def analyze_with_gemini(
    api_key: str,
    post_text: str,
    created_at: str,
    target_year: int,
    target_month: int,
    image_parts: list[dict[str, Any]] | None = None,
    page_label: str = "",
) -> tuple[list[str], bool] | None:
    today_dz = datetime.now(ALGERIA_TZ).strftime("%Y-%m-%d")
    month_label = ALGERIAN_MONTH_DISPLAY[target_month]

    page_hint = f"الصفحة الناشرة: {page_label}\n" if page_label else ""
    vision_note = (
        "ملاحظة: مرفق مع هذا المنشور صورة/صور لبيان رسمي؛ اقرأ النص داخل الصورة بدقة واستخرج منه خبر صب المنحة إن وجد.\n"
        if image_parts
        else ""
    )

    prompt = (
        "أنت محرر تنبيهات قناة تيليغرام لأخبار صب المنح الجامعية في الجزائر.\n"
        f"تاريخ اليوم: {today_dz}\n"
        f"الشهر الحالي: {month_label} {target_year}\n"
        f"{page_hint}"
        f"تاريخ نشر المنشور: {created_at or 'غير معروف'}\n"
        f"{vision_note}\n"
        "نص المنشور:\n"
        f"{(post_text or '(منشور مصوّر بدون نص)')[:4000]}\n\n"
        "المطلوب: أجب بصيغة JSON فقط بهذا الشكل:\n"
        '{"alerts": ["السطر الأول للتنبيه", ...], "current_month_disbursed": false}\n\n'
        "أمثلة على الأسلوب المطلوب بالضبط:\n"
        f'{{"alerts": ["الطارف : تم صب منحة {month_label} بتاريخ 22/{target_month:02d}/{target_year}"], "current_month_disbursed": true}}\n'
        f'{{"alerts": ["طلبة عاصمة وسط : تم صب منحة {month_label} ✅\\nالمخلفات قريبا..."], "current_month_disbursed": true}}\n\n'
        "القواعد الصارمة:\n"
        "1. **شرط صب المنحة فقط:** أرسل التنبيه إذا كان الخبر يتعلق مباشرة بـ **صب المنحة الجامعية** أو **تحويلها للحسابات البريدية (CCP)** أو **إرسال القوائم/الحوالات للخزينة أو البريد** أو **تسوية وضعية المنحة** أو **المخلفات** أو **تاريخ/موعد الصب** في ولاية أو جامعة أو مديرية خدمات جامعية — بغض النظر عن شهر المنحة المذكور (سواء منحة نوفمبر أو ديسمبر أو غيرها أو المخلفات). أي منشور آخر أرجع: {\"alerts\": [], \"current_month_disbursed\": false}\n"
        "2. تجاهل تماماً: منحة المردودية ومنح العمال/الموظفين والأساتذة، الإطعام الجامعي، الإقامة، النقل، الامتحانات، البكالوريا، المقترحات البرلمانية، الأخبار الوزارية العامة، الآراء، التهاني، الإعلانات، النكت، والأسئلة بدون معلومة مؤكدة عن صب منحة الطلبة.\n"
        "3. احتفظ باسم شهر المنحة كما ورد في المنشور بالضبط (مثلاً منحة نوفمبر أو منحة ديسمبر).\n"
        "4. إذا احتوى المنشور الواحد على أكثر من ولاية أو مديرية (مثلاً «عاصمة وسط وشرق» أو قائمة ولايات)، اجعل كل ولاية/مديرية عنصراً منفصلاً داخل alerts.\n"
        "5. **اسم الولاية والمديرية إلزامي:** ابدأ كل تنبيه باسم الولاية الجزائرية (من الولايات الـ 58) والمديرية المحددة بدقة (مثلاً: «وهران (السانية)»، «سيدي بلعباس (وسط)»، «قسنطينة (عين باي)»، «جزائر (غرب)»، «ورقلة») متبوعاً بـ \" : \" ثم الخبر باختصار شديد. **ممنوع تماماً** كتابة عبارة عامة مثل «الخدمات الجامعية :» أو اسم صفحة عامة (مثل Unidz)، وإذا لم يُعرف اسم الولاية الجزائرية بدقة من النص أو الصورة فأرجع قائمة alerts فارغة تماماً: {\"alerts\": [], \"current_month_disbursed\": false}.\n"
        "6. اكتب التاريخ بصيغة DD/MM/YYYY إذا ذُكر أو يمكن حسابه من تاريخ النشر (مثلاً إذا قال اليوم/غداً).\n"
        "7. لا تضع أي روابط، ولا تضع اسم الصفحة، ولا هاشتاغات، ولا عبارة المصدر، ولا رمز 🚨 (البرنامج سيضيفه تلقائياً).\n"
        "8. اجعل كل تنبيه سطراً واحداً أو سطرين قصيرين كحد أقصى.\n"
        f"9. اجعل `current_month_disbursed` تساوي `true` **فقط** إذا أكد المنشور أنه **تم بالفعل صب أو تحويل منحة الشهر الحالي ({month_label} {target_year})** (وليس مجرد وعد قريباً، وليس منحة شهر سابق فقط مثل نوفمبر، وليس مخلفات فقط).\n"
        "10. **لغة رسمية محترمة فقط:** استخدم لغة عربية رسمية واضحة ومختصرة تقتصر على خبر صب المنحة فقط؛ ممنوع تماماً تضمين أي كلمات عامية أو تعليقات جانبية أو ألفاظ خارجة عن السياق."
    )

    user_parts: list[dict[str, Any]] = [{"text": prompt}]
    if image_parts:
        user_parts.extend(image_parts)

    body = {
        "contents": [{"role": "user", "parts": user_parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    for model in GEMINI_MODELS:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        for attempt in range(2):
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=30)
                if resp.status_code in (429, 503):
                    time.sleep(2 ** (attempt + 1))
                    continue
                if not resp.ok:
                    print(
                        f"Gemini {model} failed ({resp.status_code}): {resp.text[:200]}",
                        flush=True,
                    )
                    break
                data = resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    break
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text_out = "".join(str(p.get("text") or "") for p in parts).strip()
                parsed = parse_json_object(text_out)
                if parsed is None:
                    continue
                current_disbursed = bool(parsed.get("current_month_disbursed", False))
                if "alerts" in parsed and isinstance(parsed["alerts"], list):
                    cleaned = [
                        clean_alert_text(str(item))
                        for item in parsed["alerts"]
                        if str(item).strip()
                    ]
                    valid_alerts = [item for item in cleaned if item]
                    return valid_alerts, (current_disbursed and bool(valid_alerts))
                if "is_scholarship" in parsed:
                    if bool(parsed["is_scholarship"]) and str(parsed.get("summary") or "").strip():
                        item = clean_alert_text(str(parsed["summary"]))
                        return ([item] if item else []), False
                    return [], False
            except requests.RequestException as exc:
                print(f"Gemini {model} request error: {exc}", flush=True)
                time.sleep(2)
    return None


def analyze_with_keywords(post_text: str, target_month: int) -> list[str]:
    lowered = post_text.lower()
    if not any(kw.lower() in lowered for kw in SCHOLARSHIP_KEYWORDS):
        return []
    if not any(kw.lower() in lowered for kw in DISBURSEMENT_KEYWORDS):
        return []

    snippet = clean_alert_text(post_text)
    if not snippet:
        return []
    if len(snippet) > 220:
        snippet = snippet[:217].rstrip() + "..."
    return [snippet]


def matches_month(created_at: str, only_month: str) -> bool:
    if not only_month:
        return True
    return created_at.startswith(only_month)


def main() -> int:
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID).strip() or DEFAULT_CHAT_ID
    apify_token = os.getenv("APIFY_TOKEN", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    actor_id = os.getenv("APIFY_ACTOR_ID", DEFAULT_ACTOR_ID).strip() or DEFAULT_ACTOR_ID
    only_month = os.getenv("ONLY_MONTH", "").strip()
    target_month_override = os.getenv("TARGET_MONTH", "").strip() or only_month
    target_year, target_month = get_target_year_month(target_month_override)

    try:
        results_per_page = max(1, min(100, int(os.getenv("POSTS_PER_PAGE", "5"))))
    except ValueError:
        results_per_page = 5

    try:
        lookback_days = max(0, int(os.getenv("LOOKBACK_DAYS", "2")))
    except ValueError:
        lookback_days = 2

    try:
        max_items = max(1, min(500, int(os.getenv("MAX_ITEMS_PER_RUN", "250"))))
    except ValueError:
        max_items = 250

    test_telegram = env_bool("TEST_TELEGRAM", False)
    post_summary_only = env_bool("POST_SUMMARY_ONLY", False)
    seed_first_run = env_bool("SEED_FIRST_RUN", True)
    send_existing = env_bool("SEND_EXISTING", False)
    debug_dump = env_bool("DEBUG_DUMP", False)
    only_new = env_bool("APIFY_ONLY_NEW", True) and not send_existing and not debug_dump
    has_pages_override = bool(os.getenv("PAGES_OVERRIDE", "").strip())

    if not telegram_token and not debug_dump:
        print("ERROR: TELEGRAM_BOT_TOKEN is missing.", file=sys.stderr)
        return 1

    if test_telegram:
        msg = (
            "✅ تجربة ناجحة!\n\n"
            "البوت متصل بالقناة وجاهز لمراقبة أخبار المنح الجامعية."
        )
        send_telegram_message(telegram_token, chat_id, msg)
        print(f"Sent test message to {chat_id}.")
        return 0

    if post_summary_only:
        state = load_state()
        month_key = f"{target_year}-{target_month:02d}"
        all_file_entries = (
            _parse_pages_lines(PAGES_FILE.read_text(encoding="utf-8").splitlines())
            if PAGES_FILE.exists()
            else []
        )
        tracked_labels = [
            entry["label"]
            for entry in all_file_entries
            if not entry["always"] and entry["label"]
        ]
        month_records = state["monthly_summary"].setdefault(month_key, {})

        # Highlight the most recent date's wilaya(s) at the bottom with 🆕
        latest_keys: list[str] = []
        if month_records:
            def _date_sort_key(dt_str: str) -> tuple[int, int, int]:
                m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", dt_str.strip())
                if m:
                    return (int(m.group(3)), int(m.group(2)), int(m.group(1)))
                return (0, 0, 0)

            max_dt = max(_date_sort_key(v) for v in month_records.values())
            if max_dt != (0, 0, 0):
                latest_keys = [
                    k for k, v in month_records.items() if _date_sort_key(v) == max_dt
                ]

        delete_ids_raw = os.getenv("DELETE_MESSAGE_IDS", "").strip()
        if delete_ids_raw:
            for token in re.split(r"[\s,]+", delete_ids_raw):
                if token.isdigit():
                    mid = int(token)
                    if delete_telegram_message(telegram_token, chat_id, mid):
                        print(f"Deleted Telegram message {mid}.")

        old_summary_id = state["summary_message_ids"].get(month_key)
        if old_summary_id:
            if delete_telegram_message(telegram_token, chat_id, old_summary_id):
                print(f"Deleted previous summary message {old_summary_id}.")
            state["summary_message_ids"].pop(month_key, None)

        summary_text = build_summary_message(
            target_year=target_year,
            target_month=target_month,
            tracked_labels=tracked_labels,
            month_records=month_records,
            newly_added=latest_keys,
        )
        new_summary_id = send_telegram_message(telegram_token, chat_id, summary_text)
        if new_summary_id is not None:
            state["summary_message_ids"][month_key] = new_summary_id
            print(f"Published summary message {new_summary_id} for {month_key}.")
        save_state(state)
        return 0

    page_entries = load_pages_config()
    if not page_entries:
        print("No Facebook pages found in pages.txt yet. Nothing to check.")
        return 0

    state = load_state()
    seen_set = set(state["seen_ids"])
    sent_set = set(state["sent_ids"])
    month_key = f"{target_year}-{target_month:02d}"
    muted_for_month = set(state["muted_pages"].get(month_key, []))

    apply_mute_filter = not send_existing and not debug_dump and not has_pages_override
    if apply_mute_filter and muted_for_month:
        active_entries = [
            entry
            for entry in page_entries
            if entry["always"] or entry["url"] not in muted_for_month
        ]
        muted_count = len(page_entries) - len(active_entries)
        if muted_count > 0:
            print(
                f"Muted {muted_count} page(s) for {month_key} (already disbursed); "
                f"checking {len(active_entries)} active page(s)."
            )
    else:
        active_entries = page_entries

    fb_cookies_json = os.getenv("FB_COOKIES_JSON", "").strip()
    cookie_posts: list[dict[str, Any]] = []
    if fb_cookies_json:
        cookie_entries = [
            entry
            for entry in active_entries
            if entry.get("cookies") or (entry["always"] and not send_existing)
        ]
        cookie_id_set = {id(entry) for entry in cookie_entries}
        apify_entries = [entry for entry in active_entries if id(entry) not in cookie_id_set]
    else:
        cookie_entries = []
        apify_entries = list(active_entries)

    if cookie_entries:
        cookie_urls = [entry["url"] for entry in cookie_entries]
        print(
            f"Hybrid mode: scraping {len(cookie_urls)} cookie-enabled page(s) with FB_COOKIES_JSON...",
            flush=True,
        )
        cookie_posts, failed_cookie_pages = fetch_posts_with_cookies(
            cookies_json=fb_cookies_json,
            pages=cookie_urls,
            results_per_page=max(results_per_page, 8),
        )
        if failed_cookie_pages:
            failed_set = set(failed_cookie_pages)
            for entry in cookie_entries:
                if entry["url"] in failed_set:
                    apify_entries.append(entry)

    active_pages = [entry["url"] for entry in apify_entries]

    if re.fullmatch(r"\d{4}-\d{2}", only_month):
        published_after = f"{only_month}-01"
    elif state["initialized"] and not send_existing and lookback_days > 0:
        published_after = (
            datetime.now(ALGERIA_TZ) - timedelta(days=lookback_days)
        ).strftime("%Y-%m-%d")
    else:
        published_after = ""

    fetched_posts: list[dict[str, Any]] = []
    if active_pages:
        if not apify_token:
            print("ERROR: APIFY_TOKEN is missing.", file=sys.stderr)
            return 1
        print(
            f"Actor={actor_id} | onlyNew={only_new} | maxItems={max_items} | "
            f"Target={ALGERIAN_MONTH_DISPLAY[target_month]} {target_year} | "
            f"Fetching latest {results_per_page} posts for {len(active_pages)} page(s)"
            + (f" (since={published_after})" if published_after else "")
            + (f" (month={only_month})" if only_month else "")
            + "..."
        )
        fetched_posts = fetch_posts_from_apify(
            apify_token=apify_token,
            pages=active_pages,
            results_per_page=results_per_page,
            actor_id=actor_id,
            published_after=published_after,
            only_new=only_new,
            monitor_name="elminha-tracker",
            max_items=max_items,
        )
        print(f"Fetched {len(fetched_posts)} post row(s) from Apify.")
    elif not cookie_posts:
        print(f"All pages are muted for {month_key}. Skipping Apify fetch.")

    if not debug_dump:
        state["monthly_fetched"][month_key] = (
            state["monthly_fetched"].get(month_key, 0) + len(fetched_posts)
        )
        est_cost = state["monthly_fetched"][month_key] * 0.00099
        print(
            f"Monthly usage ({month_key}): {state['monthly_fetched'][month_key]} posts "
            f"(~${est_cost:.3f} of $5.00 free credit)."
        )

    # Merge any previously deferred pending_posts (free of Apify cost) with cookie & Apify posts.
    pending_by_id: dict[str, dict[str, Any]] = {
        str(p["id"]): p for p in state.get("pending_posts", []) if p.get("id")
    }
    combined_by_id: dict[str, dict[str, Any]] = {}
    if not debug_dump and not has_pages_override:
        for pid, pdata in pending_by_id.items():
            combined_by_id[pid] = pdata
    for post in cookie_posts + fetched_posts:
        pid = extract_post_id(post)
        if pid:
            combined_by_id[pid] = post

    posts = list(combined_by_id.values())
    if pending_by_id and not debug_dump and not has_pages_override:
        print(f"Queued {len(pending_by_id)} deferred post(s) for retry.")

    # Process oldest-first so alerts arrive in chronological order.
    posts.sort(key=extract_post_created_at)

    if debug_dump:
        for idx, post in enumerate(posts, start=1):
            pid = extract_post_id(post)
            created = extract_post_created_at(post)[:16]
            text = " ".join(extract_post_text(post).split())
            pinned = bool(post.get("isPinned"))
            imgs = extract_post_image_urls(post)
            page_entry = match_post_to_page(post, page_entries)
            page_tag = (page_entry["label"] or page_entry["url"]) if page_entry else "?"
            status = "SENT" if pid in sent_set else ("SEEN" if pid in seen_set else "NEW")
            print(
                f"[{idx:02d}] {status} | pinned={pinned} | {page_tag} | {pid} | {created} | "
                f"imgs={len(imgs)} | {text[:200]}",
                flush=True,
            )
        return 0

    if not state["initialized"] and seed_first_run and not send_existing:
        added = 0
        for post in posts:
            post_id = extract_post_id(post)
            if post_id and post_id not in seen_set:
                seen_set.add(post_id)
                state["seen_ids"].append(post_id)
                added += 1
        state["initialized"] = True
        save_state(state)
        print(f"First run complete: seeded {added} existing post(s) without sending alerts.")
        return 0

    alerts_sent = 0
    posts_checked = 0
    all_file_entries = (
        _parse_pages_lines(PAGES_FILE.read_text(encoding="utf-8").splitlines())
        if PAGES_FILE.exists()
        else []
    )
    tracked_labels = [
        entry["label"]
        for entry in all_file_entries
        if not entry["always"] and entry["label"]
    ]
    newly_disbursed_keys: list[str] = []
    deleted_old_summary = False

    for post in posts:
        post_id = extract_post_id(post)
        if not post_id:
            continue

        is_pending_retry = post_id in pending_by_id

        # In normal mode skip anything already seen (unless it is a pending retry).
        # In backfill/send_existing mode only skip posts we already sent alerts for.
        if send_existing:
            if post_id in sent_set:
                continue
        elif post_id in seen_set and not is_pending_retry:
            continue

        created_at = extract_post_created_at(post)
        if not matches_month(created_at, only_month):
            continue

        posts_checked += 1
        post_text = extract_post_text(post)
        image_urls = extract_post_image_urls(post)
        page_entry = match_post_to_page(post, page_entries)
        page_label = (
            (page_entry["label"] if page_entry else "")
            or str(
                post.get("pageLabel")
                or post.get("pageName")
                or post.get("pageTitle")
                or post.get("authorName")
                or ""
            ).strip()
        )

        if post_text or (image_urls and gemini_key):
            current_month_disbursed = False
            if gemini_key:
                image_parts: list[dict[str, Any]] = []
                if image_urls:
                    for img_url in image_urls:
                        part = download_image_as_inline_part(img_url)
                        if part:
                            image_parts.append(part)
                    if image_parts:
                        print(
                            f"Analyzing post {post_id} with {len(image_parts)} image(s) via Gemini Vision...",
                            flush=True,
                        )
                if not post_text and not image_parts:
                    print(f"Skipped post {post_id} (empty text and unreadable image).")
                    if is_pending_retry:
                        pending_by_id.pop(post_id, None)
                        state["pending_posts"] = list(pending_by_id.values())
                    if post_id not in seen_set:
                        seen_set.add(post_id)
                        state["seen_ids"].append(post_id)
                    save_state(state)
                    continue

                if posts_checked > 1:
                    time.sleep(1.0)
                result = analyze_with_gemini(
                    gemini_key,
                    post_text,
                    created_at,
                    target_year,
                    target_month,
                    image_parts=image_parts or None,
                    page_label=page_label if (page_entry and not page_entry["always"]) else "",
                )
                if result is None:
                    print(
                        f"Deferred post {post_id} ({created_at[:10]}): "
                        "Gemini temporarily unavailable, saved to pending_posts for next run."
                    )
                    pending_by_id[post_id] = {
                        "id": post_id,
                        "text": post_text[:4000],
                        "createdAt": created_at,
                        "pageUrl": page_entry["url"] if page_entry else "",
                        "pageLabel": page_label,
                        "media_urls": image_urls,
                    }
                    state["pending_posts"] = list(pending_by_id.values())
                    save_state(state)
                    continue
                alerts, current_month_disbursed = result
                if is_pending_retry:
                    pending_by_id.pop(post_id, None)
                    state["pending_posts"] = list(pending_by_id.values())
            else:
                alerts = analyze_with_keywords(post_text, target_month)

            if alerts:
                month_records = state["monthly_summary"].setdefault(month_key, {})
                month_alert_keys = state["sent_alert_keys"].setdefault(month_key, [])
                month_alert_key_set = set(month_alert_keys)

                for alert_text in alerts:
                    message = format_alert_message(alert_text)
                    if not message:
                        continue
                    loc_key, summary_val = extract_summary_entry(
                        alert_text,
                        created_at,
                        tracked_labels,
                        fallback_label=page_label if (page_entry and not page_entry["always"]) else "",
                        target_month=target_month,
                    )
                    norm_loc_check = _norm_ar(loc_key)
                    if (
                        not norm_loc_check
                        or not has_valid_algerian_wilaya(loc_key)
                        or any(
                            bad in norm_loc_check
                            for bad in ("unidz", "unit dz", "عامه للمنح", "صفحه عامه", "غير معروف", "غير محدد")
                        )
                    ):
                        print(f"Skipped alert without valid Algerian wilaya for post {post_id}: {message}")
                        continue
                    pure_date = _extract_date_str(summary_val)
                    prev_pure_date = _extract_date_str(month_records.get(loc_key, "")) if loc_key else ""
                    dedup_keys = extract_alert_dedup_keys(alert_text, loc_key, pure_date)
                    is_dup_summary = bool(
                        loc_key and pure_date and prev_pure_date == pure_date
                    )
                    is_dup_key = any(k in month_alert_key_set for k in dedup_keys)
                    if is_dup_summary or is_dup_key:
                        print(f"Skipped duplicate alert for post {post_id}: {message}")
                        continue

                    # Delete the previous summary message only before posting the first non-duplicate alert.
                    old_summary_id = state["summary_message_ids"].get(month_key)
                    if old_summary_id and not deleted_old_summary:
                        if delete_telegram_message(telegram_token, chat_id, old_summary_id):
                            print(f"Deleted previous summary message {old_summary_id}.")
                        state["summary_message_ids"].pop(month_key, None)
                        deleted_old_summary = True
                        save_state(state)

                    send_telegram_message(telegram_token, chat_id, message)
                    alerts_sent += 1
                    print(f"Alert sent for post {post_id}: {message}")
                    for k in dedup_keys:
                        if k not in month_alert_key_set:
                            month_alert_key_set.add(k)
                            month_alert_keys.append(k)
                    if loc_key:
                        month_records[loc_key] = summary_val
                        if loc_key not in newly_disbursed_keys:
                            newly_disbursed_keys.append(loc_key)
                    time.sleep(1.0)
                if post_id not in sent_set:
                    sent_set.add(post_id)
                    state["sent_ids"].append(post_id)

                if (
                    current_month_disbursed
                    and page_entry
                    and not page_entry["always"]
                ):
                    month_muted = state["muted_pages"].setdefault(month_key, [])
                    if page_entry["url"] not in month_muted:
                        month_muted.append(page_entry["url"])
                        print(
                            f"Muted page '{page_label or page_entry['url']}' for {month_key} "
                            "(current month scholarship disbursed; will resume next month)."
                        )
            else:
                print(
                    f"Skipped post {post_id} ({created_at[:10]}): "
                    "not scholarship disbursement."
                )
        else:
            print(f"Skipped post {post_id} (empty text).")

        if post_id not in seen_set:
            seen_set.add(post_id)
            state["seen_ids"].append(post_id)
        save_state(state)

    if alerts_sent > 0 and newly_disbursed_keys:
        month_records = state["monthly_summary"].setdefault(month_key, {})
        summary_text = build_summary_message(
            target_year=target_year,
            target_month=target_month,
            tracked_labels=tracked_labels,
            month_records=month_records,
            newly_added=newly_disbursed_keys,
        )
        new_summary_id = send_telegram_message(telegram_token, chat_id, summary_text)
        if new_summary_id is not None:
            state["summary_message_ids"][month_key] = new_summary_id
            print(f"Published updated summary message {new_summary_id} for {month_key}.")

    if not state["initialized"]:
        state["initialized"] = True
    save_state(state)

    print(f"Done. Posts checked: {posts_checked}, alerts sent: {alerts_sent}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
