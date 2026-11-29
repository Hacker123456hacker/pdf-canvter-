#!/usr/bin/env python3
"""Telegram control plane for the Bhakti YouTube publisher."""
import base64
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.github.com"
REPO = os.environ["GITHUB_REPOSITORY"]
BOT = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT = str(os.environ["TELEGRAM_CHAT_ID"])
OWNER_USER_ID = str(os.getenv("TELEGRAM_USER_ID", "")).strip()
GH = os.environ["GITHUB_TOKEN"]
WORKFLOW = "auto-youtube.yml"
STATE_PATH = Path(".telegram-control-state.json")
HISTORY_PATH = Path("topic_history.json")
TZ = ZoneInfo("Asia/Kolkata")
HEADERS = {
    "Authorization": "Bearer " + GH,
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "Bhakti-Telegram-Control",
}


def request_json(url, method="GET", data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as response:
        raw = response.read()
        return json.loads(raw.decode()) if raw else {}


def gh(path, method="GET", data=None):
    h = dict(HEADERS)
    if data is not None:
        h["Content-Type"] = "application/json"
    return request_json(API + path, method, data, h)


def telegram(method, data):
    url = f"https://api.telegram.org/bot{BOT}/{method}"
    return request_json(url, "POST", data, {"Content-Type": "application/json"})


def reply(message):
    telegram("sendMessage", {
        "chat_id": CHAT,
        "text": str(message)[:3900],
        "disable_web_page_preview": True,
    })


def default_state():
    return {
        "offset": 0,
        "paused": False,
        "schedule_times": [],
        "last_schedule_slots": [],
        "duration_seconds": 55,
        "voice": "hi-IN-SwaraNeural",
        "privacy": "public",
        "next_topic": "",
    }


def read_state():
    state = default_state()
    if STATE_PATH.exists():
        try:
            saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                state.update(saved)
        except Exception:
            print("WARNING: Telegram state file unreadable; using safe defaults.")
    state["offset"] = max(0, int(state.get("offset", 0)))
    state["schedule_times"] = sorted(set(state.get("schedule_times") or []))
    state["last_schedule_slots"] = (state.get("last_schedule_slots") or [])[-30:]
    return state


def save_state(state):
    """Persist bot settings/offset to the repository with a conflict retry."""
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path = "/repos/" + REPO + "/contents/" + STATE_PATH.name
    encoded = base64.b64encode(STATE_PATH.read_bytes()).decode()
    for attempt in range(2):
        try:
            old = gh(path)
            sha = old["sha"]
        except Exception:
            sha = None
        payload = {
            "message": "chore: update Telegram control settings",
            "content": encoded,
            "branch": "main",
        }
        if sha:
            payload["sha"] = sha
        try:
            gh(path, "PUT", payload)
            return
        except Exception:
            if attempt:
                raise


def read_history():
    if not HISTORY_PATH.exists():
        return {"topics": [], "music_rotation": {}}
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("history must be an object")
        data.setdefault("topics", [])
        data.setdefault("music_rotation", {})
        return data
    except Exception:
        return {"topics": [], "music_rotation": {}}


def workflow_enabled():
    data = gh(f"/repos/{REPO}/actions/workflows/{WORKFLOW}")
    return data.get("state") == "active"


def run_status():
    data = gh(f"/repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=5")
    runs = data.get("workflow_runs", [])
    if not runs:
        return "📊 अभी तक कोई video workflow run नहीं मिला।"
    latest = runs[0]
    return (
        "📊 Latest video run\n"
        f"Status: {latest.get('status', 'unknown')}\n"
        f"Result: {latest.get('conclusion') or 'running/not finished'}\n"
        f"Run: #{latest.get('run_number')}\n"
        f"Started: {latest.get('run_started_at') or latest.get('created_at')}\n"
        f"Details: {latest.get('html_url')}"
    )


def latest_run():
    data = gh(f"/repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=20")
    runs = data.get("workflow_runs", [])
    if not runs:
        return "अभी कोई video workflow run नहीं मिला।"
    done = next((x for x in runs if x.get("conclusion") == "success"), runs[0])
    return (
        "🎬 Latest available video run\n"
        f"Run: #{done.get('run_number')}\n"
        f"Result: {done.get('conclusion') or done.get('status')}\n"
        f"Started: {done.get('run_started_at') or done.get('created_at')}\n"
        f"Run/artifact: {done.get('html_url')}\n"
        "YouTube URL के लिए workflow success message भी देखें।"
    )


def dispatch_video(state, topic="", trigger="manual"):
    if state.get("paused"):
        raise RuntimeError("Bot paused hai. Pehle /resume bhejein.")
    if not workflow_enabled():
        raise RuntimeError("GitHub video workflow disabled hai. GitHub Actions me auto-youtube workflow enable karein.")
    inputs = {
        "video_type": "bhakti",
        "topic": (topic or "")[:240],
        "duration_seconds": str(max(30, min(60, int(state.get("duration_seconds", 55))))),
        "voice": str(state.get("voice") or "hi-IN-SwaraNeural"),
        "privacy": str(state.get("privacy") or "public"),
    }
    gh(f"/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches", "POST", {
        "ref": "main",
        "inputs": inputs,
    })
    return (
        "🚀 Video generation request sent to GitHub.\n"
        f"Trigger: {trigger}\n"
        f"Topic: {inputs['topic'] or 'AI will choose a fresh topic'}\n"
        f"Duration: {inputs['duration_seconds']} sec | Voice: {inputs['voice']}\n"
        f"Privacy: {inputs['privacy']}\n"
        "कुछ मिनट बाद /status भेजें।"
    )


def parse_times(raw):
    if raw.strip().lower() in {"off", "none", "disable", " बंद", "band"}:
        return []
    parts = [x.strip() for x in raw.split(",") if x.strip()]
    if not parts or len(parts) > 6:
        raise ValueError("एक से छह समय दें, जैसे /schedule 07:30,19:30")
    parsed = []
    for value in parts:
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("समय 24-hour format में दें, जैसे 07:30 या 19:45")
        parsed.append(value)
    return sorted(set(parsed))


def settings_text(state):
    times = ", ".join(state.get("schedule_times") or []) or "बंद"
    topic = state.get("next_topic") or "Auto topic"
    return (
        "⚙️ Current Telegram settings\n"
        f"Video schedule (IST): {times}\n"
        f"Paused: {'हाँ' if state.get('paused') else 'नहीं'}\n"
        f"Duration: {state.get('duration_seconds', 55)} sec\n"
        f"Voice: {state.get('voice', 'hi-IN-SwaraNeural')}\n"
        f"Privacy: {state.get('privacy', 'public')}\n"
        f"Next topic: {topic}\n"
        f"Workflow enabled: {'हाँ' if workflow_enabled() else 'नहीं'}"
    )


def handle(command, state):
    raw = command.strip()
    cmd, _, arg = raw.partition(" ")
    cmd = cmd.lower().split("@")[0]
    arg = arg.strip()

    if cmd in ("/start", "/help"):
        reply(
            "🤖 Bhakti YouTube Control\n\n"
            "🎬 Video\n"
            "/run [topic] — अभी video बनाओ\n"
            "/topic <विषय> — अगली video का topic set करो\n"
            "/duration 30-60 — video duration\n"
            "/voice hi-IN-SwaraNeural — Hindi voice\n"
            "/privacy public|unlisted|private — upload visibility\n\n"
            "⏰ Schedule (India time)\n"
            "/schedule 07:30,19:30 — daily schedule set\n"
            "/schedule off — schedule बंद\n"
            "/schedule — current schedule\n"
            "/pause — automatic/manual runs pause\n"
            "/resume — फिर चालू\n\n"
            "📊 Monitoring\n"
            "/status — latest run\n"
            "/lastvideo — latest successful run/artifact\n"
            "/history — recent used topics\n"
            "/settings — all current settings\n"
            "/help — commands\n\n"
            "केवल configured owner chat/user के commands स्वीकार होंगे।"
        )
    elif cmd == "/settings":
        reply(settings_text(state))
    elif cmd == "/status":
        reply(run_status())
    elif cmd == "/lastvideo":
        reply(latest_run())
    elif cmd == "/history":
        topics = read_history().get("topics", [])[-12:]
        if not topics:
            reply("अभी topic history खाली है।")
        else:
            reply("🗂️ हाल के इस्तेमाल किए गए topics:\n" + "\n".join(f"{i+1}. {x}" for i, x in enumerate(reversed(topics))))
    elif cmd == "/topic":
        if not arg:
            reply("अगला topic: " + (state.get("next_topic") or "AI खुद नया topic चुनेगा।"))
        else:
            state["next_topic"] = arg[:240]
            reply("✅ अगली video का topic set हो गया:\n" + state["next_topic"])
    elif cmd == "/duration":
        if not arg:
            reply("वर्तमान duration: " + str(state.get("duration_seconds", 55)) + " sec\nउदाहरण: /duration 55")
        else:
            value = int(arg)
            if not 30 <= value <= 60:
                raise ValueError("Duration 30 से 60 seconds के बीच होना चाहिए।")
            state["duration_seconds"] = value
            reply(f"✅ Video duration {value} seconds set.")
    elif cmd == "/voice":
        if not arg:
            reply("वर्तमान voice: " + state.get("voice", "hi-IN-SwaraNeural") + "\nउदाहरण: /voice hi-IN-SwaraNeural")
        elif not re.fullmatch(r"[A-Za-z]{2,3}-[A-Za-z]{2,4}-[A-Za-z0-9_-]{2,40}", arg):
            raise ValueError("Voice name सही format में नहीं है। उदाहरण: hi-IN-SwaraNeural")
        else:
            state["voice"] = arg
            reply("✅ Voice set: " + arg)
    elif cmd == "/privacy":
        value = arg.lower()
        if value not in {"public", "unlisted", "private"}:
            reply("वर्तमान privacy: " + state.get("privacy", "public") + "\nउदाहरण: /privacy unlisted")
        else:
            state["privacy"] = value
            reply("✅ Upload privacy set: " + value)
    elif cmd == "/schedule":
        if not arg:
            reply("⏰ Daily schedule (IST): " + (", ".join(state.get("schedule_times") or []) or "बंद") +
                  "\nSet: /schedule 07:30,19:30\nOff: /schedule off")
        else:
            state["schedule_times"] = parse_times(arg)
            state["last_schedule_slots"] = []
            reply("✅ Daily schedule (IST): " + (", ".join(state["schedule_times"]) or "बंद"))
    elif cmd == "/pause":
        state["paused"] = True
        reply("⏸️ Video automation pause कर दिया। Telegram controller चालू रहेगा।")
    elif cmd == "/resume":
        if not workflow_enabled():
            gh(f"/repos/{REPO}/actions/workflows/{WORKFLOW}/enable", "PUT")
        state["paused"] = False
        reply("▶️ Video automation resume हो गया। सेट schedule अगली बार चलेगा।")
    elif cmd == "/run":
        topic = arg or state.get("next_topic", "")
        message = dispatch_video(state, topic, "Telegram manual")
        if state.get("next_topic"):
            state["next_topic"] = ""
        reply(message)
    else:
        reply("यह command उपलब्ध नहीं है। /help भेजें।")


def run_due_schedule(state, now):
    if state.get("paused"):
        return False
    times = state.get("schedule_times") or []
    if not times:
        return False
    dirty = False
    slots = set(state.get("last_schedule_slots") or [])
    for target in times:
        hour, minute = map(int, target.split(":"))
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        slot = now.strftime("%Y-%m-%d") + "@" + target
        age = (now - scheduled).total_seconds()
        if 0 <= age <= 9 * 60 and slot not in slots:
            try:
                topic = state.get("next_topic", "")
                message = dispatch_video(state, topic, "Telegram schedule " + target + " IST")
                if topic:
                    state["next_topic"] = ""
                reply("⏰ Scheduled run started.\n" + message)
                slots.add(slot)
                dirty = True
            except Exception as exc:
                reply("❌ Scheduled run नहीं चला: " + type(exc).__name__ + ". /status और GitHub Actions जाँचें।")
                print("Scheduled dispatch failed:", type(exc).__name__, file=sys.stderr)
                # Mark failed slot too, avoiding repeated dispatch attempts every poll.
                slots.add(slot)
                dirty = True
    state["last_schedule_slots"] = sorted(slots)[-30:]
    return dirty


def main():
    if not BOT or not CHAT or not GH:
        raise SystemExit("Telegram/GitHub control secrets are missing.")
    state = read_state()
    dirty = False
    # This bot uses long-polling; clear a stale webhook to prevent Telegram HTTP 409 conflicts.
    telegram("deleteWebhook", {"drop_pending_updates": False})
    updates = telegram("getUpdates", {
        "offset": state["offset"],
        "timeout": 0,
        "allowed_updates": ["message"],
    }).get("result", [])
    for update in updates:
        state["offset"] = max(state["offset"], int(update.get("update_id", 0)) + 1)
        dirty = True
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        sender_id = str((message.get("from") or {}).get("id", ""))
        text = (message.get("text") or "").strip()
        if chat_id != CHAT or not text.startswith("/"):
            continue
        if OWNER_USER_ID and sender_id != OWNER_USER_ID:
            print("Ignored Telegram command from non-owner sender.")
            continue
        if chat.get("type") == "private" and sender_id != CHAT:
            print("Ignored private-chat command because sender/chat IDs do not match.")
            continue
        if chat.get("type") in {"group", "supergroup"} and not OWNER_USER_ID:
            reply("🔒 Group chat में control सुरक्षित रखने के लिए GitHub secret TELEGRAM_USER_ID set करना जरूरी है।")
            continue
        try:
            handle(text, state)
            dirty = True
        except Exception as exc:
            reply("❌ Command execute नहीं हुआ: " + (str(exc)[:500] if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__) + "\n/help से सही format देखें।")
            print("Command failed:", type(exc).__name__, file=sys.stderr)
            dirty = True

    now = datetime.now(TZ)
    if run_due_schedule(state, now):
        dirty = True
    if dirty:
        save_state(state)


if __name__ == "__main__":
    main()
