#!/usr/bin/env python3
"""
Telegram-бот: графік відключень Прикарпаттяобленерго.

 1) Надсилає графік для твоєї черги, щойно він з'являється або змінюється
    (на сьогодні / на завтра).
 2) За WARN_MIN хвилин (за замовчуванням 30) до кожного відключення
    надсилає попередження.

Дані: https://be-svitlo.oe.if.ua/schedule-by-queue?queue=<черга>
(той самий бекенд, що й на https://svitlo.oe.if.ua/)

Режими: без аргументів - працює постійно; --once - один прохід (cron/GitHub Actions);
--test - надіслати тестове повідомлення.
Лише стандартна бібліотека, Python 3.9+.

Налаштування через змінні середовища:
  TG_TOKEN    токен бота від @BotFather            (обов'язково)
  TG_CHAT_ID  id чату, куди слати                  (обов'язково)
  QUEUE       твоя черга, напр. 1.1, 3.2           (за замовч. 3.2)
  WARN_MIN    за скільки хвилин попереджати        (за замовч. 30)
  POLL_SEC    як часто опитувати сайт, секунд      (за замовч. 120)
  STATE_FILE  де зберігати стан                    (за замовч. ./state.json)
"""
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://be-svitlo.oe.if.ua/schedule-by-queue?queue={queue}"
TZ = ZoneInfo("Europe/Kyiv")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
QUEUE = os.environ.get("QUEUE", "3.2")
WARN_MIN = int(os.environ.get("WARN_MIN", "30"))
POLL_SEC = int(os.environ.get("POLL_SEC", "120"))
STATE_FILE = os.environ.get("STATE_FILE", "state.json")


def log(*a):
    print(datetime.now(TZ).strftime("%F %T"), *a, flush=True)


def http_json(url, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "svitlo-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def send(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    body = urllib.parse.urlencode(
        {"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}
    ).encode()
    http_json(url, data=body)


# ---------- розбір відповіді ----------

def parse_days(payload, queue):
    """-> {date: {"intervals": [(start, end)], "fp": str, "approved": str}}"""
    days = {}
    for item in payload or []:
        date = datetime.strptime(item["eventDate"], "%d.%m.%Y").date()
        raw = (item.get("queues") or {}).get(queue, [])
        intervals = []
        for r in raw:
            h1, m1 = map(int, r["from"].split(":"))
            h2, m2 = map(int, r["to"].split(":"))
            start = datetime(date.year, date.month, date.day, h1, m1, tzinfo=TZ)
            end = datetime(date.year, date.month, date.day, h2, m2, tzinfo=TZ)
            if end <= start:  # "22:00-00:00" -> кінець наступної доби
                end += timedelta(days=1)
            intervals.append((start, end))
        intervals.sort()
        fp = hashlib.sha1(
            json.dumps([[s.isoformat(), e.isoformat()] for s, e in intervals]).encode()
        ).hexdigest()[:12]
        days[date] = {
            "intervals": intervals,
            "fp": fp,
            "approved": item.get("scheduleApprovedSince", ""),
        }
    return days


def merged_outages(days):
    """Усі відключення з усіх днів, зліплені там, де одне закінчується
    рівно коли починається інше (щоб 22:00-00:00 + 00:00-02:00 не давали
    зайвого попередження опівночі)."""
    allv = sorted(iv for d in days.values() for iv in d["intervals"])
    out = []
    for s, e in allv:
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


# ---------- повідомлення ----------

UA_DAYS = ["понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя"]


def fmt_schedule(date, info, today, updated):
    if date == today:
        label = "сьогодні"
    elif date == today + timedelta(days=1):
        label = "завтра"
    else:
        label = ""
    head = "🔄 Графік оновлено" if updated else "🗓 Новий графік"
    title = f"{head}: {date:%d.%m} ({UA_DAYS[date.weekday()]}{', ' + label if label else ''}), черга {QUEUE}"
    if not info["intervals"]:
        return f"{title}\n\n✅ Відключень для вашої черги не заплановано."
    lines = [f"🔌 {s:%H:%M}–{e:%H:%M}" for s, e in info["intervals"]]
    total = sum((e - s).total_seconds() for s, e in info["intervals"]) / 3600
    return f"{title}\n\n" + "\n".join(lines) + f"\n\nРазом без світла: {total:g} год"


def fmt_warning(start, end, mins):
    return (
        f"⚠️ Через {mins} хв ({start:%H:%M}) вимкнуть світло\n"
        f"Орієнтовно до {end:%H:%M} (черга {QUEUE})"
    )


# ---------- стан ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"fp": {}, "warned": []}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------- один цикл ----------

def tick(payload, state, now, notify):
    days = parse_days(payload, QUEUE)
    today = now.date()

    # 1) новий / змінений графік
    for date, info in sorted(days.items()):
        if date < today:
            continue
        key = date.isoformat()
        old = state["fp"].get(key)
        if old == info["fp"]:
            continue
        notify(fmt_schedule(date, info, today, updated=old is not None))
        state["fp"][key] = info["fp"]

    # 2) попередження перед відключенням
    for start, end in merged_outages(days):
        mins = (start - now).total_seconds() / 60
        wid = start.isoformat()
        if 0 < mins <= WARN_MIN and wid not in state["warned"]:
            notify(fmt_warning(start, end, max(1, round(mins))))
            state["warned"].append(wid)

    # прибрати старе зі стану
    cutoff = (now - timedelta(days=3)).date().isoformat()
    state["fp"] = {k: v for k, v in state["fp"].items() if k >= cutoff}
    state["warned"] = [w for w in state["warned"] if w[:10] >= cutoff]


def main():
    if not TG_TOKEN or not TG_CHAT_ID:
        sys.exit("Задай TG_TOKEN і TG_CHAT_ID (див. README.md)")
    if "--test" in sys.argv:
        send(f"✅ Бот працює. Черга {QUEUE}, попередження за {WARN_MIN} хв.")
        return
    state = load_state()
    if "--once" in sys.argv:  # для GitHub Actions / cron: один прохід і вихід
        try:
            payload = http_json(API.format(queue=urllib.parse.quote(QUEUE)))
            tick(payload, state, datetime.now(TZ), send)
        except OSError as e:  # мережа лягла - спробуємо наступного разу
            log("мережева помилка:", repr(e))
        finally:
            save_state(state)
        return
    log(f"старт: черга {QUEUE}, попередження за {WARN_MIN} хв, опитування кожні {POLL_SEC} с")
    while True:
        try:
            payload = http_json(API.format(queue=urllib.parse.quote(QUEUE)))
            tick(payload, state, datetime.now(TZ), send)
            save_state(state)
        except Exception as e:  # мережа / Telegram / сайт — просто пробуємо знову
            log("помилка:", repr(e))
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
