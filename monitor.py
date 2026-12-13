"""
Yaponiya elchixonasi (Toshkent) onlayn navbat sahifasini kuzatuvchi bot.

Sahifa o'zgarsa yoki "tizim to'xtatilgan" xabari yo'qolsa, Telegram'ga xabar yuboradi.
Faqat bitta sahifani, kam chastotada o'qiydi. Navbat band qilmaydi, hech narsa yubormaydi.

Ishga tushirish:
    python monitor.py          # doimiy kuzatuv
    python monitor.py --once   # bitta tekshiruv
    python monitor.py --test   # Telegram'ga sinov xabari
"""

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
STATE_FILE = BASE_DIR / "state.json"
SNAPSHOT_DIR = BASE_DIR / "snapshots"
LOG_FILE = BASE_DIR / "monitor.log"

TARGET_URL = "https://uzembassyryouji.rsvsys.jp/"
# Hozirgi "to'xtatilgan" e'lonidagi kalit iboralar (yaponcha, ruscha, o'zbekcha).
SUSPENDED_MARKERS = ["一時停止", "приостановили", "vaqtincha to‘xtatildi"]
MIN_INTERVAL_MINUTES = 5  # elchixona serveriga ortiqcha yuk bermaslik uchun
ERROR_ALERT_AFTER = 6     # ketma-ket shuncha xatodan keyin ogohlantirish
REPORT_HOUR = 9           # kunlik hisobot soati (Toshkent vaqti)


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config() -> dict:
    # Bulutda (GitHub Actions) sozlamalar maxfiy o'zgaruvchilardan olinadi.
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        cfg = {
            "telegram_bot_token": os.environ["TELEGRAM_BOT_TOKEN"].strip(),
            "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            "interval_minutes": os.environ.get("INTERVAL_MINUTES", 10),
        }
    elif CONFIG_FILE.exists():
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    else:
        sys.exit("config.json topilmadi. config.example.json dan nusxa oling va to'ldiring.")
    for key in ("telegram_bot_token", "telegram_chat_id"):
        if not str(cfg.get(key, "")).strip() or "PASTE" in str(cfg.get(key)):
            sys.exit(f"config.json ichida '{key}' to'ldirilmagan.")
    cfg["interval_minutes"] = max(MIN_INTERVAL_MINUTES, int(cfg.get("interval_minutes", 10)))
    return cfg


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            # Buzilgan fayl tekshiruvlarni to'xtatib qo'ymasin
            log(f"state.json buzilgan ({e}), holat noldan boshlanadi.")
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_page() -> str:
    req = urllib.request.Request(
        TARGET_URL,
        headers={"User-Agent": "Mozilla/5.0 (personal appointment-status notifier)"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def page_text(raw_html: str) -> str:
    """HTML dan matnni ajratadi; tokenlar, skriptlar kabi har safar o'zgaradigan qismlarni tashlaydi."""
    body = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw_html)
    body = re.sub(r"(?is)<input[^>]*>", " ", body)  # csrf kabi yashirin maydonlar
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = html.unescape(body)
    return re.sub(r"\s+", " ", body).strip()


DATE_PATTERNS = [
    r"\b20\d{2}[/.-]\d{1,2}[/.-]\d{1,2}\b",          # 2026/12/03, 2026-12-03
    r"\b\d{1,2}[./]\d{1,2}[./]20\d{2}\b",             # 03.12.2026
    r"(?:20\d{2}年)?\d{1,2}月\d{1,2}日(?:\s*[（(][月火水木金土日][)）])?",  # 12月3日（水）
]
TIME_PATTERN = r"(?<![\d:])(?:[01]?\d|2[0-3])[:：][0-5]\d(?:\s*[-~〜－]\s*(?:[01]?\d|2[0-3])[:：][0-5]\d)?(?![\d:])"


def extract_dates_times(text: str, limit: int = 25) -> tuple[list[str], list[str]]:
    """Sahifa matnidan sana va soatlarni (takrorlarsiz, tartib bilan) ajratadi."""
    def uniq(items):
        seen, out = set(), []
        for x in items:
            x = re.sub(r"\s+", "", x)
            if x not in seen:
                seen.add(x)
                out.append(x)
        return out[:limit]
    found = sorted((m.start(), m.group(0)) for p in DATE_PATTERNS for m in re.finditer(p, text))
    dates = uniq(d for _, d in found)  # sahifadagi tartibda
    times = uniq(m.group(0) for m in re.finditer(TIME_PATTERN, text))
    return dates, times


def dates_block(text: str) -> str:
    dates, times = extract_dates_times(text)
    if not dates and not times:
        return ("📅 Sahifada sana/soat ko'rinmadi. Bo'sh vaqtlar akkauntga kirgandan keyin "
                "ko'rinishi mumkin – saytga kirib tekshiring.")
    lines = []
    if dates:
        lines.append("📅 Sahifadagi sanalar: " + ", ".join(dates))
    if times:
        lines.append("🕐 Sahifadagi soatlar: " + ", ".join(times))
    return "\n".join(lines)


def now_tashkent() -> str:
    return datetime.now(timezone(timedelta(hours=5))).strftime("%Y-%m-%d %H:%M")


def send_telegram(cfg: dict, text: str, reply_to: int | None = None) -> bool:
    url = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage"
    fields = {
        "chat_id": cfg["telegram_chat_id"],
        "text": text,
        "disable_web_page_preview": "true",
    }
    if reply_to:
        fields["reply_to_message_id"] = reply_to
    data = urllib.parse.urlencode(fields).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as resp:
            result = json.loads(resp.read())
        if result.get("ok"):
            return True
        log(f"Telegram xatosi: {result}")
    except urllib.error.HTTPError as e:
        log(f"Telegram HTTP xatosi {e.code}: {e.read().decode(errors='replace')}")
    except Exception as e:  # tarmoq xatosi - keyingi safar yana urinadi
        log(f"Telegram'ga yuborib bo'lmadi: {e}")
    return False


def check_once(cfg: dict, state: dict) -> bool:
    """True qaytarsa holatni saqlash mumkin; False - xabar yetkazilmadi, holat saqlanmasin."""
    try:
        raw = fetch_page()
    except Exception as e:
        state["errors"] = state.get("errors", 0) + 1  # xatolar soni saqlanadi
        log(f"Sahifani o'qib bo'lmadi ({state['errors']}-marta): {e}")
        if state["errors"] == ERROR_ALERT_AFTER:
            send_telegram(cfg, f"⚠️ Navbat sayti {ERROR_ALERT_AFTER} marta ketma-ket ochilmadi.\n"
                               f"Oxirgi xato: {e}\n{TARGET_URL}")
        return True  # xatolar soni saqlansin

    if state.get("errors", 0) >= ERROR_ALERT_AFTER:
        send_telegram(cfg, "✅ Navbat sayti yana ochilyapti. Kuzatuv davom etmoqda.")
    state["errors"] = 0

    text = page_text(raw)
    digest = hashlib.sha256(text.encode()).hexdigest()
    suspended = any(m in text for m in SUSPENDED_MARKERS)
    prev_digest = state.get("digest")
    prev_suspended = state.get("suspended")

    delivered = True
    if prev_digest is None:
        log(f"Birinchi tekshiruv. To'xtatilgan: {suspended}. Holat saqlandi.")
        delivered = send_telegram(cfg, "🤖 Kuzatuv boshlandi.\n"
                           f"Hozirgi holat: {'⛔ tizim to‘xtatilgan' if suspended else '🟢 to‘xtatilganlik xabari yo‘q'}\n"
                           f"{TARGET_URL}")
    elif suspended != prev_suspended and not suspended:
        log("MUHIM: to'xtatilganlik xabari yo'qoldi!")
        delivered = send_telegram(cfg, "🚨🚨 NAVBAT TIZIMI OCHILGAN BO'LISHI MUMKIN!\n"
                           "\"Tizim vaqtincha to'xtatilgan\" degan e'lon sahifadan yo'qoldi.\n"
                           f"⏱ Aniqlangan vaqt: {now_tashkent()} (Toshkent)\n"
                           f"Tezda tekshiring: {TARGET_URL}\n\n"
                           f"{dates_block(text)}\n\n"
                           f"Sahifa boshi:\n{text[:1500]}")
    elif suspended != prev_suspended and suspended:
        log("Tizim yana to'xtatildi.")
        delivered = send_telegram(cfg, f"⛔ Navbat tizimi yana to'xtatildi.\n{TARGET_URL}")
    elif digest != prev_digest:
        log("Sahifa matni o'zgardi.")
        delivered = send_telegram(cfg, "🔔 Navbat sahifasida o'zgarish bor.\n"
                           f"To'xtatilgan e'lon hali ham turibdi: {'ha' if suspended else 'yo‘q'}\n"
                           f"⏱ Aniqlangan vaqt: {now_tashkent()} (Toshkent)\n"
                           f"{TARGET_URL}\n\n{dates_block(text)}\n\n"
                           f"Sahifa boshi:\n{text[:1500]}")
    else:
        log(f"O'zgarish yo'q. To'xtatilgan: {suspended}")

    if not delivered:
        log("Xabar yetkazilmadi - holat saqlanmaydi, keyingi tekshiruvda qayta yuboriladi.")
        return False

    if digest != prev_digest:
        SNAPSHOT_DIR.mkdir(exist_ok=True)
        (SNAPSHOT_DIR / f"rsvsys_{datetime.now():%Y%m%d_%H%M%S}.html").write_text(raw, encoding="utf-8")

    # Vaqt saqlanmaydi: holat faqat haqiqiy o'zgarishda o'zgarsin (bulutda ortiqcha commit bo'lmasin).
    state.update(digest=digest, suspended=suspended)
    daily_report(cfg, state, suspended)
    answer_status_commands(cfg, state, suspended)
    return True


def status_line(suspended: bool) -> str:
    return ("⛔ Navbat tizimi hali ham to‘xtatilgan." if suspended
            else "🟢 \"To‘xtatilgan\" e’loni sahifada yo‘q – saytni tekshiring!")


def daily_report(cfg: dict, state: dict, suspended: bool) -> None:
    """Har kuni Toshkent vaqti bilan 9:00 dan keyingi birinchi tekshiruvda 'tirikman' xabari."""
    now = datetime.now(timezone(timedelta(hours=5)))
    today = now.date().isoformat()
    if now.hour < REPORT_HOUR or state.get("last_report") == today:
        return
    if send_telegram(cfg, f"✅ Kunlik hisobot ({now:%d.%m.%Y}): bot ishlayapti.\n"
                          f"{status_line(suspended)}\n"
                          f"Kanalga /holat deb yozsangiz, joriy holatni yuboraman.\n{TARGET_URL}"):
        state["last_report"] = today


def answer_status_commands(cfg: dict, state: dict, suspended: bool) -> None:
    """Kanalga yozilgan /holat buyrug'iga javob beradi (keyingi tekshiruvda)."""
    try:
        params = urllib.parse.urlencode({
            "offset": state.get("tg_offset", 0),
            "timeout": 0,
            "allowed_updates": json.dumps(["channel_post", "message"]),
        })
        url = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/getUpdates?{params}"
        with urllib.request.urlopen(url, timeout=30) as resp:
            updates = json.loads(resp.read()).get("result", [])
    except Exception as e:
        log(f"/holat buyruqlarini o'qib bo'lmadi: {e}")
        return

    target = str(cfg["telegram_chat_id"]).lstrip("@").lower()
    for upd in updates:
        post = upd.get("channel_post") or upd.get("message") or {}
        chat = post.get("chat", {})
        is_our_chat = target in (str(chat.get("id", "")), str(chat.get("username", "")).lower())
        command = post.get("text", "").strip().lower().split("@")[0]
        if is_our_chat and command in ("/holat", "holat", "/status"):
            if not send_telegram(cfg, f"📊 Holat ({now_tashkent()} Toshkent):\n{status_line(suspended)}\n"
                                      f"Bot har 10 daqiqada tekshiryapti.\n{TARGET_URL}",
                                 reply_to=post.get("message_id")):
                return  # offset surilmaydi - keyingi safar yana javob beriladi
        state["tg_offset"] = upd["update_id"] + 1


def main() -> None:
    # Windows konsoli (cp1251) yaponcha/emoji belgilarda yiqilmasligi uchun
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="bitta tekshiruv")
    parser.add_argument("--test", action="store_true", help="Telegram sinov xabari")
    args = parser.parse_args()

    cfg = load_config()
    if args.test:
        send_telegram(cfg, "✅ Sinov: bot ishlayapti va kanalga yoza oladi.")
        log("Sinov xabari yuborildi (agar kanalda ko'rinsa, sozlama to'g'ri).")
        return

    state = load_state()
    if args.once:
        if not check_once(cfg, state):
            sys.exit(1)  # GitHub'da qizil belgi chiqsin, holat saqlanmaydi
        save_state(state)
        return

    log(f"Kuzatuv boshlandi, har {cfg['interval_minutes']} daqiqada tekshiriladi. To'xtatish: Ctrl+C")
    while True:
        if check_once(cfg, state):
            save_state(state)
        else:
            state = load_state()  # yetkazilmagan o'zgarish keyingi safar qayta yuboriladi
        time.sleep(cfg["interval_minutes"] * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Kuzatuv to'xtatildi.")
