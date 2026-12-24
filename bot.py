import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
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
        return {"initialized": False, "seen_ids": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        seen_ids = data.get("seen_ids", [])
        if not isinstance(seen_ids, list):
            seen_ids = []
        return {
            "initialized": bool(data.get("initialized", False)),
            "seen_ids": [str(x) for x in seen_ids],
        }
    except (json.JSONDecodeError, OSError):
        return {"initialized": False, "seen_ids": []}


def save_state(state: dict[str, Any]) -> None:
    seen_ids = state.get("seen_ids", [])
    if len(seen_ids) > MAX_SEEN_IDS:
        seen_ids = seen_ids[-MAX_SEEN_IDS:]
    payload = {
        "initialized": bool(state.get("initialized", False)),
        "seen_ids": seen_ids,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp_path = STATE_FILE.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(STATE_FILE)


def send_telegram_message(bot_token: str, chat_id: str, text_html: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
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
) -> list[dict[str, Any]]:
    actor_path = actor_id.replace("/", "~")
    url = f"https://api.apify.com/v2/acts/{actor_path}/run-sync-get-dataset-items"
    headers = {"Authorization": f"Bearer {apify_token}"}

    payload_with_flag: dict[str, Any] = {
        "pages": pages,
        "resultsPerPage": results_per_page,
        "includePageDetails": False,
    }
    resp = requests.post(
        url,
        headers=headers,
        json=payload_with_flag,
        timeout=240,
    )

    # Retry without includePageDetails if the Actor rejects unknown properties.
    if resp.status_code == 400 and "includePageDetails" in resp.text:
        print("Retrying Apify request without includePageDetails...", flush=True)
        resp = requests.post(
            url,
            headers=headers,
            json={"pages": pages, "resultsPerPage": results_per_page},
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


def analyze_with_gemini(
    api_key: str,
    post_text: str,
    page_name: str,
    created_at: str,
) -> dict[str, Any] | None:
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompt = (
        "أنت مساعد ذكي لمراقبة أخبار المنح الجامعية (خصوصاً في الجزائر).\n"
        f"تاريخ اليوم: {today_utc}\n"
        f"اسم الصفحة: {page_name or 'غير معروف'}\n"
        f"تاريخ نشر المنشور: {created_at or 'غير معروف'}\n\n"
        "نص المنشور:\n"
        f"{post_text[:3000]}\n\n"
        "المطلوب: أجب بصيغة JSON فقط بهذا الشكل:\n"
        '{"is_scholarship": true أو false, "summary": "جملة عربية قصيرة وواضحة جداً"}\n'
        "القواعد:\n"
        "- اجعل is_scholarship=true فقط إذا كان المنشور يخبر عن موعد صدور/صب/فتح تسجيل/تمديد/نتائج منحة جامعية أو بورس.\n"
        "- تجاهل الإعلانات العامة، المنشورات غير المرتبطة بالمنح، التهاني، والأسئلة بدون معلومة.\n"
        "- إذا كان is_scholarship=true، اكتب summary في جملة واحدة مباشرة وواضحة (بحد أقصى 20 كلمة)، "
        'مثال: "ستتوفر منحة غرداية غداً" أو "تم صب المنحة الجامعية لجامعة الجزائر".\n'
        "- إذا استعمل المنشور كلمات مثل «غداً» أو «اليوم»، تأكد من مطابقتها مع تاريخ نشر المنشور وتاريخ اليوم.\n"
        "- إذا كان is_scholarship=false، اترك summary فارغاً."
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
                resp = requests.post(url, headers=headers, json=body, timeout=45)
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
                if parsed is not None and "is_scholarship" in parsed:
                    return {
                        "is_scholarship": bool(parsed["is_scholarship"]),
                        "summary": str(parsed.get("summary") or "").strip(),
                    }
            except requests.RequestException as exc:
                print(f"Gemini {model} request error: {exc}", flush=True)
                time.sleep(2)
    return None


def analyze_with_keywords(post_text: str) -> dict[str, Any]:
    lowered = post_text.lower()
    matched = [kw for kw in SCHOLARSHIP_KEYWORDS if kw.lower() in lowered]
    if not matched:
        return {"is_scholarship": False, "summary": ""}
    snippet = " ".join(post_text.split())
    if len(snippet) > 220:
        snippet = snippet[:217].rstrip() + "..."
    return {"is_scholarship": True, "summary": snippet}


def format_alert_message(summary: str, page_name: str, post_url: str, created_at: str) -> str:
    lines = [f"🎓 <b>{html.escape(summary)}</b>", ""]
    if page_name:
        lines.append(f"📌 الصفحة: {html.escape(page_name)}")
    if created_at:
        lines.append(f"🕒 النشر: {html.escape(created_at[:16].replace('T', ' '))}")
    if post_url:
        safe_url = html.escape(post_url, quote=True)
        lines.append(f'🔗 <a href="{safe_url}">عرض المنشور الأصلي</a>')
    return "\n".join(lines)


def main() -> int:
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID).strip() or DEFAULT_CHAT_ID
    apify_token = os.getenv("APIFY_TOKEN", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    actor_id = os.getenv("APIFY_ACTOR_ID", DEFAULT_ACTOR_ID).strip() or DEFAULT_ACTOR_ID

    try:
        results_per_page = max(1, min(10, int(os.getenv("POSTS_PER_PAGE", "3"))))
    except ValueError:
        results_per_page = 3

    test_telegram = env_bool("TEST_TELEGRAM", False)
    seed_first_run = env_bool("SEED_FIRST_RUN", True)
    send_existing = env_bool("SEND_EXISTING", False)

    if not telegram_token:
        print("ERROR: TELEGRAM_BOT_TOKEN is missing.", file=sys.stderr)
        return 1

    if test_telegram:
        msg = (
            "✅ <b>تجربة ناجحة!</b>\n\n"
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

    print(f"Fetching latest {results_per_page} posts for {len(pages)} page(s)...")
    posts = fetch_posts_from_apify(
        apify_token=apify_token,
        pages=pages,
        results_per_page=results_per_page,
        actor_id=actor_id,
    )
    print(f"Fetched {len(posts)} post row(s) from Apify.")

    # Process oldest-first so alerts arrive in chronological order.
    posts.sort(key=lambda p: str(p.get("createdAt") or ""))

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
    new_posts = 0

    for post in posts:
        post_id = extract_post_id(post)
        if not post_id or post_id in seen_set:
            continue

        new_posts += 1
        post_text = extract_post_text(post)
        page_name = str(post.get("authorName") or post.get("source") or "").strip()
        post_url = str(post.get("url") or "").strip()
        created_at = str(post.get("createdAt") or "").strip()

        if post_text:
            result = None
            if gemini_key:
                result = analyze_with_gemini(gemini_key, post_text, page_name, created_at)
            if result is None:
                result = analyze_with_keywords(post_text)

            if result["is_scholarship"] and result["summary"]:
                message = format_alert_message(
                    summary=result["summary"],
                    page_name=page_name,
                    post_url=post_url,
                    created_at=created_at,
                )
                send_telegram_message(telegram_token, chat_id, message)
                alerts_sent += 1
                print(f"Alert sent for post {post_id}: {result['summary']}")
            else:
                print(f"Skipped non-scholarship post {post_id}.")
        else:
            print(f"Skipped post {post_id} (empty text).")

        # Mark as seen only after processing/sending succeeded so transient errors retry next run.
        seen_set.add(post_id)
        state["seen_ids"].append(post_id)
        save_state(state)

    if not state["initialized"]:
        state["initialized"] = True
    save_state(state)

    print(f"Done. New posts checked: {new_posts}, alerts sent: {alerts_sent}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
