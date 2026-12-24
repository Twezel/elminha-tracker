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
DEFAULT_ACTOR_ID = "automly~facebook-page-posts-scraper"
DEFAULT_CHAT_ID = "@Elminha_Tracker"
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")

SCHOLARSHIP_KEYWORDS = (
    "منحة",
    "منح",
    "المنحة",
    "المنح",
    "مخلفات",
    "بورس",
    "bourse",
    "bourses",
    "scholarship",
    "scholarships",
    "candidature",
)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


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
    if not PAGES_FILE.exists():
        return []
    pages: list[str] = []
    for line in PAGES_FILE.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        pages.append(normalize_page_url(cleaned))
    return pages


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"initialized": False, "seen_ids": [], "sent_ids": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        seen_ids = data.get("seen_ids", [])
        sent_ids = data.get("sent_ids", [])
        if not isinstance(seen_ids, list):
            seen_ids = []
        if not isinstance(sent_ids, list):
            sent_ids = []
        return {
            "initialized": bool(data.get("initialized", False)),
            "seen_ids": [str(x) for x in seen_ids],
            "sent_ids": [str(x) for x in sent_ids],
        }
    except (json.JSONDecodeError, OSError):
        return {"initialized": False, "seen_ids": [], "sent_ids": []}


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


def fetch_posts_from_apify(
    apify_token: str,
    pages: list[str],
    results_per_page: int,
    actor_id: str = DEFAULT_ACTOR_ID,
    published_after: str = "",
) -> list[dict[str, Any]]:
    actor_path = actor_id.replace("/", "~")
    url = f"https://api.apify.com/v2/acts/{actor_path}/run-sync-get-dataset-items"
    headers = {"Authorization": f"Bearer {apify_token}"}

    payload: dict[str, Any] = {
        "pages": pages,
        "resultsPerPage": results_per_page,
        "includePageDetails": False,
    }
    if published_after:
        payload["postsPublishedAfter"] = published_after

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

    return [row for row in items if isinstance(row, dict) and row.get("type", "post") == "post"]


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

    return "\n\n".join(parts).strip()


def extract_post_id(post: dict[str, Any]) -> str:
    for key in ("id", "postId", "url"):
        val = post.get(key)
        if val:
            return str(val).strip()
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
) -> list[str] | None:
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompt = (
        "أنت محرر تنبيهات قناة تيليغرام لأخبار المنح الجامعية في الجزائر.\n"
        f"تاريخ اليوم: {today_utc}\n"
        f"تاريخ نشر المنشور: {created_at or 'غير معروف'}\n\n"
        "نص المنشور:\n"
        f"{post_text[:4000]}\n\n"
        "المطلوب: أجب بصيغة JSON فقط بهذا الشكل:\n"
        '{"alerts": ["السطر الأول للتنبيه", ...]}\n\n'
        "أمثلة على الأسلوب المطلوب بالضبط:\n"
        '{"alerts": ["الطارف : تم صب منحة ديسمبر بتاريخ 22/12/2026"]}\n'
        '{"alerts": ["طلبة عاصمة وسط : تم صب منحة ديسمبر ✅\\nالمخلفات قريبا..."]}\n\n'
        "القواعد الصارمة:\n"
        "- إذا لم يكن المنشور عن صدور/صب/تاريخ/مخلفات/تسجيل/نتائج منحة جامعية، أرجع: {\"alerts\": []}\n"
        "- تجاهل التهاني، الإعلانات التجارية، النكت، الأخبار العامة، والأسئلة بدون معلومة.\n"
        "- إذا احتوى المنشور الواحد على أكثر من ولاية أو جامعة (قائمة)، اجعل كل ولاية/خبر عنصراً منفصلاً داخل alerts.\n"
        "- ابدأ كل تنبيه باسم الولاية أو الجامعة أو الفئة متبوعاً بـ \" : \" ثم الخبر باختصار شديد.\n"
        "- اكتب التاريخ بصيغة DD/MM/YYYY إذا ذُكر أو يمكن حسابه من تاريخ النشر (مثلاً إذا قال اليوم/غداً).\n"
        "- لا تضع أي روابط، ولا تضع اسم الصفحة، ولا هاشتاغات، ولا عبارة المصدر، ولا رمز 🚨 (البرنامج سيضيفه تلقائياً).\n"
        "- اجعل كل تنبيه سطراً واحداً أو سطرين قصيرين كحد أقصى."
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
                resp = requests.post(url, headers=headers, json=body, timeout=60)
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


def analyze_with_keywords(post_text: str) -> list[str]:
    lowered = post_text.lower()
    if not any(kw.lower() in lowered for kw in SCHOLARSHIP_KEYWORDS):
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

    try:
        results_per_page = max(1, min(100, int(os.getenv("POSTS_PER_PAGE", "3"))))
    except ValueError:
        results_per_page = 3

    try:
        lookback_days = max(0, int(os.getenv("LOOKBACK_DAYS", "2")))
    except ValueError:
        lookback_days = 2

    test_telegram = env_bool("TEST_TELEGRAM", False)
    seed_first_run = env_bool("SEED_FIRST_RUN", True)
    send_existing = env_bool("SEND_EXISTING", False)
    debug_dump = env_bool("DEBUG_DUMP", False)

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
            datetime.now(timezone.utc) - timedelta(days=lookback_days)
        ).strftime("%Y-%m-%d")
    else:
        published_after = ""

    print(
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
    )
    print(f"Fetched {len(posts)} post row(s) from Apify.")

    # Process oldest-first so alerts arrive in chronological order.
    posts.sort(key=lambda p: str(p.get("createdAt") or ""))

    if debug_dump:
        for idx, post in enumerate(posts, start=1):
            pid = extract_post_id(post)
            created = str(post.get("createdAt") or "")[:16]
            text = " ".join(extract_post_text(post).split())
            media = post.get("media") if isinstance(post.get("media"), list) else []
            m_types = ",".join(str(m.get("type") or "?") for m in media if isinstance(m, dict))
            status = "SENT" if pid in sent_set else ("SEEN" if pid in seen_set else "NEW")
            print(f"[{idx:02d}] {status} | {pid} | {created} | media={len(media)}({m_types}) | {text[:220]}", flush=True)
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

        created_at = str(post.get("createdAt") or "").strip()
        if not matches_month(created_at, only_month):
            continue

        posts_checked += 1
        post_text = extract_post_text(post)

        if post_text:
            alerts = None
            if gemini_key:
                alerts = analyze_with_gemini(gemini_key, post_text, created_at)
            if alerts is None:
                alerts = analyze_with_keywords(post_text)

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
                print(f"Skipped non-scholarship post {post_id} ({created_at[:10]}).")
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
