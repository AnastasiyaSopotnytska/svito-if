#!/usr/bin/env python3
"""
Telegram-бот: графік відключень Прикарпаттяобленерго (кілька людей / черг).

 1) Надсилає графік черги, щойно він з'являється або змінюється.
 2) За WARN_MIN хвилин до кожного відключення надсилає попередження.

Кожен одержувач має свою чергу. Дані: https://be-svitlo.oe.if.ua/schedule-by-queue?queue=<черга>
(той самий бекенд, що й на https://svitlo.oe.if.ua/)

Режими: без аргументів - працює постійно; --once - один прохід (cron/GitHub Actions);
--test - надіслати тестове повідомлення всім.
Лише стандартна бібліотека, Python 3.9+.

Змінні середовища:
  TG_TOKEN     токен бота від @BotFather                              (обов'язково)
  SUBSCRIBERS  одержувачі у форматі "chat_id:черга,chat_id:черга",
               напр. "111222333:3.2,444555666:1.1"
  TG_CHAT_ID + QUEUE   те саме для одного одержувача (якщо SUBSCRIBERS не задано)
  WARN_MIN     за скільки хвилин попереджати                          (за замовч. 30)
  POLL_SEC     як часто опитувати сайт, секунд (лише постійний режим) (за замовч. 120)
  STATE_FILE   де зберігати стан                                      (за замовч. ./state.json)
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://be-svitlo.oe.if.ua/schedule-by-queue?queue={queue}"
TZ = ZoneInfo("Europe/Kyiv")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
WARN_MIN = int(os.environ.get("WARN_MIN", "30"))
POLL_SEC = int(os.environ.get("POLL_SEC", "120"))
STATE_FILE = os.environ.get("STATE_FILE", "state.json")


def log(*a):
    print(datetime.now(TZ).strftime("%F %T"), *a, flush=True)


def http_json(url, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "svitlo-bot/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def send(text, chat_id):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    body = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    ).encode()
    http_json(url, data=body)


# ---------- одержувачі ----------

def load_subscribers():
    """-> {черга: [chat_id, ...]}"""
    raw = os.environ.get("SUBSCRIBERS", "").strip()
    if not raw:
        raw = f'{os.environ.get("TG_CHAT_ID", "").strip()}:{os.environ.get("QUEUE", "3.2").strip()}'
    out = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        chat, _, queue = part.rpartition(":")
        chat, queue = chat.strip(), queue.strip()
        if not chat or not re.fullmatch(r"\d\.\d", queue):
            sys.exit(f"Невірний запис у SUBSCRIBERS: '{part}' (треба chat_id:черга, напр. 123456:3.2)")
        out.setdefault(queue, [])
        if chat not in out[queue]:
            out[queue].append(chat)
    return out


def make_notify(chats, sender=send):
    """Надіслати всім чатам черги. Помилка лише якщо не вийшло нікому
    (тоді стан не позначається і наступний прохід спробує знову)."""
    def notify(text):
        ok = 0
        for c in chats:
            try:
                sender(text, c)
                ok += 1
            except Exception as e:
                log(f"не вдалось надіслати {c}:", repr(e))
        if ok == 0:
            raise RuntimeError("повідомлення не надіслано жодному одержувачу")
    return notify


# ---------- розбір відповіді ----------

def parse_days(payload, queue):
    """-> {date: {"intervals": [(start, end)], "fp": str}}"""
    days = {}
    for item in payload or []:
        date = datetime.strptime(item["eventDate"], "%d.%m.%Y").date()
        raw = (item.get("queues") or {}).get(queue, [])
        intervals = []
        for r in raw:
            h1, m1 = map(int, r["from"].split(":"))
            h2, m2 = map(int, r["to"].split(":"))
            start = datetime(date.year, date.month, date.day, tzinfo=TZ) + timedelta(hours=h1, minutes=m1)
            end = datetime(date.year, date.month, date.day, tzinfo=TZ) + timedelta(hours=h2, minutes=m2)
            if end <= start:  # "22:00-00:00" -> кінець наступної доби
                end += timedelta(days=1)
            intervals.append((start, end))
        intervals.sort()
        fp = hashlib.sha1(
            json.dumps([[s.isoformat(), e.isoformat()] for s, e in intervals]).encode()
        ).hexdigest()[:12]
        days[date] = {"intervals": intervals, "fp": fp}
    return days


def merged_outages(days):
    """Відключення з усіх днів, зліплені там, де одне закінчується рівно
    коли починається інше (22:00-00:00 + 00:00-02:00 -> одне)."""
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


def fmt_schedule(date, info, today, updated, queue):
    if date == today:
        label = "сьогодні"
    elif date == today + timedelta(days=1):
        label = "завтра"
    else:
        label = ""
    head = "🔄 Графік оновлено" if updated else "🗓 Новий графік"
    title = f"{head}: {date:%d.%m} ({UA_DAYS[date.weekday()]}{', ' + label if label else ''}), черга {queue}"
    if not info["intervals"]:
        return f"{title}\n\n✅ Відключень для вашої черги не заплановано."
    lines = [f"🔌 {s:%H:%M}–{e:%H:%M}" for s, e in info["intervals"]]
    total = sum((e - s).total_seconds() for s, e in info["intervals"]) / 3600
    return f"{title}\n\n" + "\n".join(lines) + f"\n\nРазом без світла: {total:g} год"


def fmt_warning(start, end, mins, queue):
    return (
        f"⚠️ Через {mins} хв ({start:%H:%M}) вимкнуть світло\n"
        f"Орієнтовно до {end:%H:%M} (черга {queue})"
    )


# ---------- стан (ключі з префіксом черги) ----------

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


# ---------- одна черга, один прохід ----------

def tick(payload, queue, state, now, notify):
    days = parse_days(payload, queue)
    today = now.date()

    # 1) новий / змінений графік
    for date, info in sorted(days.items()):
        if date < today:
            continue
        key = f"{queue}|{date.isoformat()}"
        old = state["fp"].get(key)
        if old == info["fp"]:
            continue
        notify(fmt_schedule(date, info, today, updated=old is not None, queue=queue))
        state["fp"][key] = info["fp"]

    # 2) попередження перед відключенням
    for start, end in merged_outages(days):
        mins = (start - now).total_seconds() / 60
        wid = f"{queue}|{start.isoformat()}"
        if 0 < mins <= WARN_MIN and wid not in state["warned"]:
            notify(fmt_warning(start, end, max(1, round(mins)), queue))
            state["warned"].append(wid)

    # прибрати старе зі стану
    cutoff = (now - timedelta(days=3)).date().isoformat()
    state["fp"] = {k: v for k, v in state["fp"].items() if k.split("|")[-1] >= cutoff}
    state["warned"] = [w for w in state["warned"] if w.split("|")[-1][:10] >= cutoff]


def run_all(subs, state, fetch=None, sender=send):
    """Пройти всі черги. Одна збійна черга не блокує інші.
    Повертає True, якщо були збої (не мережеві), які варто показати."""
    fetch = fetch or (lambda q: http_json(API.format(queue=urllib.parse.quote(q))))
    failed = False
    for queue, chats in subs.items():
        try:
            tick(fetch(queue), queue, state, datetime.now(TZ), make_notify(chats, sender))
        except OSError as e:  # сайт/мережа недоступні - спробуємо наступного разу
            log(f"черга {queue}: мережева помилка:", repr(e))
        except Exception as e:
            log(f"черга {queue}: помилка:", repr(e))
            failed = True
    return failed


def main():
    subs = load_subscribers()
    if not TG_TOKEN or not subs:
        sys.exit("Задай TG_TOKEN і SUBSCRIBERS (або TG_CHAT_ID + QUEUE), див. README.md")
    if "--test" in sys.argv:
        for q, chats in subs.items():
            for c in chats:
                send(f"✅ Бот працює. Черга {q}, попередження за {WARN_MIN} хв.", c)
        return
    state = load_state()
    if "--once" in sys.argv:  # для GitHub Actions / cron: один прохід і вихід
        try:
            failed = run_all(subs, state)
        finally:
            save_state(state)
        sys.exit(1 if failed else 0)
    n = sum(len(v) for v in subs.values())
    log(f"старт: черги {', '.join(subs)}, одержувачів {n}, попередження за {WARN_MIN} хв")
    while True:
        run_all(subs, state)
        save_state(state)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
