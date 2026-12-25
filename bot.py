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
DEFAULT_ACTOR_ID = "laptime~facebook-posts-scraper"
DEFAULT_CHAT_ID = "@Elminha_Tracker"
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
ALGERIA_TZ = timezone(timedelta(hours=1))

MONTH_NAMES: dict[int, tuple[str, ...]] = {
    1: ("جانفي", "يناير", "janvier", "january"),
    2: ("فيفري", "فبراير", "février", "fevrier", "february"),
    3: ("مارس", "mars", "march"),
    4: ("أفريل", "افريل", "أبريل", "ابريل", "avril", "april"),
    5: ("ماي", "مايو", "mai", "may"),
    6: ("جوان", "يونيو", "juin", "june"),
    7: ("جويلية", "يوليو", "juillet", "july"),
    8: ("أوت", "اوت", "أغسطس", "اغسطس", "août", "aout", "august"),
    9: ("سبتمبر", "septembre", "september"),
    10: ("أكتوبر", "اكتوبر", "octobre", "october"),
    11: ("نوفمبر", "novembre", "november"),
    12: ("ديسمبر", "décembre", "decembre", "december"),
}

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
    """Resolve Facebook mobile /share/ links to clean page URLs accepted by Apify."""
    if "facebook.com/share/" not in url:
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


def load_pages() -> list[str]:
    override = os.getenv("PAGES_OVERRIDE", "").strip()
    if override:
        raw_lines = re.split(r"[\n,]+", override)
    else:
        if not PAGES_FILE.exists():
            return []
        raw_lines = PAGES_FILE.read_text(encoding="utf-8").splitlines()

    pages: list[str] = []
    for line in raw_lines:
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        pages.append(normalize_page_url(cleaned))
    return pages


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"initialized": False, "seen_ids": [], "sent_ids": [], "monthly_fetched": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        seen_ids = data.get("seen_ids", [])
        sent_ids = data.get("sent_ids", [])
        monthly_fetched = data.get("monthly_fetched", {})
        if not isinstance(seen_ids, list):
            seen_ids = []
        if not isinstance(sent_ids, list):
            sent_ids = []
        if not isinstance(monthly_fetched, dict):
            monthly_fetched = {}
        return {
            "initialized": bool(data.get("initialized", False)),
            "seen_ids": [str(x) for x in seen_ids],
            "sent_ids": [str(x) for x in sent_ids],
            "monthly_fetched": {str(k): int(v) for k, v in monthly_fetched.items()},
        }
    except (json.JSONDecodeError, OSError, ValueError):
        return {"initialized": False, "seen_ids": [], "sent_ids": [], "monthly_fetched": {}}


def save_state(state: dict[str, Any]) -> None:
    seen_ids = state.get("seen_ids", [])
    sent_ids = state.get("sent_ids", [])
    if len(seen_ids) > MAX_SEEN_IDS:
        seen_ids = seen_ids[-MAX_SEEN_IDS:]
    if len(sent_ids) > MAX_SEEN_IDS:
        sent_ids = sent_ids[-MAX_SEEN_IDS:]
    payload = {
        "initialized": bool(state.get("initialized", False)),
        "seen_ids": seen_ids,
        "sent_ids": sent_ids,
        "monthly_fetched": state.get("monthly_fetched", {}),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp_path = STATE_FILE.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(STATE_FILE)


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        },
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(
            f"Telegram API error ({resp.status_code}): {resp.text[:300]}"
        )
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram returned ok=false: {data}")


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
    resp = requests.post(
        url,
        headers=headers,
        json=payload,
        timeout=240,
    )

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
        if isinstance(row, dict) and row.get("type", "post") == "post"
    ]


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


def extract_post_text(post: dict[str, Any]) -> str:
    parts: list[str] = []
    main_text = str(post.get("text") or "").strip()
    if main_text:
        parts.append(main_text)

    shared = post.get("sharedPost")
    if isinstance(shared, dict):
        shared_text = str(shared.get("text") or "").strip()
        if shared_text and shared_text not in main_text:
            parts.append(shared_text)

    shared_flat = str(post.get("sharedPostText") or "").strip()
    if shared_flat and shared_flat not in "\n".join(parts):
        parts.append(shared_flat)

    return "\n\n".join(parts).strip()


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
    return f"🚨 {cleaned}"


def analyze_with_gemini(
    api_key: str,
    post_text: str,
    created_at: str,
    target_year: int,
    target_month: int,
) -> list[str] | None:
    today_dz = datetime.now(ALGERIA_TZ).strftime("%Y-%m-%d")
    month_label = ALGERIAN_MONTH_DISPLAY[target_month]
    accepted_names = " / ".join(MONTH_NAMES[target_month])

    prompt = (
        "أنت محرر تنبيهات قناة تيليغرام لأخبار المنح الجامعية في الجزائر.\n"
        f"تاريخ اليوم: {today_dz}\n"
        f"الشهر المستهدف حالياً: {month_label} {target_year} ({accepted_names})\n"
        f"تاريخ نشر المنشور: {created_at or 'غير معروف'}\n\n"
        "نص المنشور:\n"
        f"{post_text[:4000]}\n\n"
        "المطلوب: أجب بصيغة JSON فقط بهذا الشكل:\n"
        '{"alerts": ["السطر الأول للتنبيه", ...]}\n\n'
        "أمثلة على الأسلوب المطلوب بالضبط:\n"
        f'{{"alerts": ["الطارف : تم صب منحة {month_label} بتاريخ 22/{target_month:02d}/{target_year}"]}}\n'
        f'{{"alerts": ["طلبة عاصمة وسط : تم صب منحة {month_label} ✅\\nالمخلفات قريبا..."]}}\n\n'
        "القواعد الصارمة:\n"
        f"1. **شرط الشهر الحالي (مهم جداً):** أرسل التنبيه فقط إذا كان الخبر عن **منحة شهر {month_label} {target_year}** "
        f"(أو منحة {month_label} مع المخلفات، أو منحة عامة نُشرت هذا الشهر بدون تحديد شهر قديم).\n"
        f"2. **تجاهل الأشهر السابقة:** إذا كان المنشور يخص فقط أشهراً سابقة (مثلاً أكتوبر أو نوفمبر وحدهما دون ذكر {month_label})، "
        "أرجع: {\"alerts\": []}\n"
        "3. **شرط صب المنحة فقط:** أرسل التنبيه فقط إذا كان الخبر يتعلق مباشرة بـ **صب المنحة الجامعية** أو **المخلفات** أو **تاريخ/موعد الصب** في ولاية أو جامعة أو مديرية خدمات جامعية. أي منشور آخر أرجع: {\"alerts\": []}\n"
        "4. تجاهل تماماً: الإطعام الجامعي، الإقامة، النقل، الامتحانات، البكالوريا، المقترحات البرلمانية، الأخبار الوزارية العامة، الآراء، التهاني، الإعلانات، النكت، والأسئلة بدون معلومة مؤكدة عن الصب.\n"
        "5. إذا احتوى المنشور الواحد على أكثر من ولاية أو جامعة (قائمة)، اجعل كل ولاية/خبر عنصراً منفصلاً داخل alerts.\n"
        "6. ابدأ كل تنبيه باسم الولاية أو الجامعة أو الفئة متبوعاً بـ \" : \" ثم الخبر باختصار شديد.\n"
        "7. اكتب التاريخ بصيغة DD/MM/YYYY إذا ذُكر أو يمكن حسابه من تاريخ النشر (مثلاً إذا قال اليوم/غداً).\n"
        "8. لا تضع أي روابط، ولا تضع اسم الصفحة، ولا هاشتاغات، ولا عبارة المصدر، ولا رمز 🚨 (البرنامج سيضيفه تلقائياً).\n"
        "9. اجعل كل تنبيه سطراً واحداً أو سطرين قصيرين كحد أقصى."
    )

    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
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
                if "alerts" in parsed and isinstance(parsed["alerts"], list):
                    cleaned = [
                        clean_alert_text(str(item))
                        for item in parsed["alerts"]
                        if str(item).strip()
                    ]
                    return [item for item in cleaned if item]
                if "is_scholarship" in parsed:
                    if bool(parsed["is_scholarship"]) and str(parsed.get("summary") or "").strip():
                        item = clean_alert_text(str(parsed["summary"]))
                        return [item] if item else []
                    return []
            except requests.RequestException as exc:
                print(f"Gemini {model} request error: {exc}", flush=True)
                time.sleep(2)
    return None


def _mentions_month_name(lowered_text: str, name: str) -> bool:
    token = name.lower()
    if token.isascii() or re.search(r"[a-z]", token):
        return bool(re.search(rf"(?<!\w){re.escape(token)}(?!\w)", lowered_text))
    return token in lowered_text


def analyze_with_keywords(post_text: str, target_month: int) -> list[str]:
    lowered = post_text.lower()
    if not any(kw.lower() in lowered for kw in SCHOLARSHIP_KEYWORDS):
        return []
    if not any(kw.lower() in lowered for kw in DISBURSEMENT_KEYWORDS):
        return []

    target_names = MONTH_NAMES[target_month]
    mentions_target = any(_mentions_month_name(lowered, name) for name in target_names)
    mentions_other = any(
        _mentions_month_name(lowered, name)
        for m, names in MONTH_NAMES.items()
        if m != target_month
        for name in names
    )
    # Skip posts that mention only previous/other months without the current month.
    if mentions_other and not mentions_target:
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
        results_per_page = max(1, min(100, int(os.getenv("POSTS_PER_PAGE", "3"))))
    except ValueError:
        results_per_page = 3

    try:
        lookback_days = max(0, int(os.getenv("LOOKBACK_DAYS", "2")))
    except ValueError:
        lookback_days = 2

    try:
        max_items = max(1, min(500, int(os.getenv("MAX_ITEMS_PER_RUN", "80"))))
    except ValueError:
        max_items = 80

    test_telegram = env_bool("TEST_TELEGRAM", False)
    seed_first_run = env_bool("SEED_FIRST_RUN", True)
    send_existing = env_bool("SEND_EXISTING", False)
    debug_dump = env_bool("DEBUG_DUMP", False)
    only_new = env_bool("APIFY_ONLY_NEW", True) and not send_existing and not debug_dump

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

    if not apify_token:
        print("ERROR: APIFY_TOKEN is missing.", file=sys.stderr)
        return 1

    pages = load_pages()
    if not pages:
        print("No Facebook pages found in pages.txt yet. Nothing to check.")
        return 0

    state = load_state()
    seen_set = set(state["seen_ids"])
    sent_set = set(state["sent_ids"])

    if re.fullmatch(r"\d{4}-\d{2}", only_month):
        published_after = f"{only_month}-01"
    elif state["initialized"] and not send_existing and lookback_days > 0:
        published_after = (
            datetime.now(ALGERIA_TZ) - timedelta(days=lookback_days)
        ).strftime("%Y-%m-%d")
    else:
        published_after = ""

    print(
        f"Actor={actor_id} | onlyNew={only_new} | maxItems={max_items} | "
        f"Target={ALGERIAN_MONTH_DISPLAY[target_month]} {target_year} | "
        f"Fetching latest {results_per_page} posts for {len(pages)} page(s)"
        + (f" (since={published_after})" if published_after else "")
        + (f" (month={only_month})" if only_month else "")
        + "..."
    )
    posts = fetch_posts_from_apify(
        apify_token=apify_token,
        pages=pages,
        results_per_page=results_per_page,
        actor_id=actor_id,
        published_after=published_after,
        only_new=only_new,
        monitor_name="elminha-tracker",
        max_items=max_items,
    )
    print(f"Fetched {len(posts)} post row(s) from Apify.")

    month_key = f"{target_year}-{target_month:02d}"
    if not debug_dump:
        state["monthly_fetched"][month_key] = (
            state["monthly_fetched"].get(month_key, 0) + len(posts)
        )
        est_cost = state["monthly_fetched"][month_key] * 0.00099
        print(
            f"Monthly usage ({month_key}): {state['monthly_fetched'][month_key]} posts "
            f"(~${est_cost:.3f} of $5.00 free credit)."
        )

    # Process oldest-first so alerts arrive in chronological order.
    posts.sort(key=extract_post_created_at)

    if debug_dump:
        for idx, post in enumerate(posts, start=1):
            pid = extract_post_id(post)
            created = extract_post_created_at(post)[:16]
            text = " ".join(extract_post_text(post).split())
            pinned = bool(post.get("isPinned"))
            media = post.get("media") if isinstance(post.get("media"), list) else []
            status = "SENT" if pid in sent_set else ("SEEN" if pid in seen_set else "NEW")
            print(
                f"[{idx:02d}] {status} | pinned={pinned} | {pid} | {created} | "
                f"media={len(media)} | {text[:220]}",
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

    for post in posts:
        post_id = extract_post_id(post)
        if not post_id:
            continue

        # In normal mode skip anything already seen.
        # In backfill/send_existing mode only skip posts we already sent alerts for.
        if send_existing:
            if post_id in sent_set:
                continue
        elif post_id in seen_set:
            continue

        created_at = extract_post_created_at(post)
        if not matches_month(created_at, only_month):
            continue

        posts_checked += 1
        post_text = extract_post_text(post)

        if post_text:
            if gemini_key:
                alerts = analyze_with_gemini(
                    gemini_key, post_text, created_at, target_year, target_month
                )
                if alerts is None:
                    print(
                        f"Deferred post {post_id} ({created_at[:10]}): "
                        "Gemini temporarily unavailable, will retry next run."
                    )
                    continue
            else:
                alerts = analyze_with_keywords(post_text, target_month)

            if alerts:
                for alert_text in alerts:
                    message = format_alert_message(alert_text)
                    if not message:
                        continue
                    send_telegram_message(telegram_token, chat_id, message)
                    alerts_sent += 1
                    print(f"Alert sent for post {post_id}: {message}")
                    time.sleep(1.0)
                if post_id not in sent_set:
                    sent_set.add(post_id)
                    state["sent_ids"].append(post_id)
            else:
                print(
                    f"Skipped post {post_id} ({created_at[:10]}): "
                    f"not {ALGERIAN_MONTH_DISPLAY[target_month]} scholarship."
                )
        else:
            print(f"Skipped post {post_id} (empty text).")

        if post_id not in seen_set:
            seen_set.add(post_id)
            state["seen_ids"].append(post_id)
        save_state(state)

    if not state["initialized"]:
        state["initialized"] = True
    save_state(state)

    print(f"Done. Posts checked: {posts_checked}, alerts sent: {alerts_sent}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
