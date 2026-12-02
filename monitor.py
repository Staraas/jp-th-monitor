#!/usr/bin/env python3
"""YouTube RSS -> Telegram монитор (JP/TH трейлеры и реклама).
Секреты берутся из переменных окружения BOT_TOKEN и CHAT_ID.
Запуск без секретов или с DRY_RUN=1 - только печать в консоль."""
import json, os, sys, time, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(HERE, "seen.json")
MAX_AGE_DAYS = 30          # не старше 30 дней
FIRST_RUN_HOURS = 24       # при первом запуске прислать только последние 24 ч
SKIP_SHORTS = True         # True = не присылать вертикальные Shorts; False = присылать
MAX_MSGS_PER_RUN = 25      # защита от спама
MSK = timezone(timedelta(hours=3))
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
DRY = os.environ.get("DRY_RUN") == "1" or not (BOT_TOKEN and CHAT_ID)
MANUAL = os.environ.get("MANUAL", "").lower() == "true"   # ручной запуск -> всегда отчёт


def read_lines(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]


def load_feeds():
    feeds = []
    for line in read_lines("feeds.txt"):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2:
            feeds.append((parts[0], parts[1], (parts[2] if len(parts) > 2 else "filter").lower()))
    return feeds


def load_keywords():
    inc, exc = [], []
    for w in read_lines("keywords.txt"):
        (exc if w.startswith("-") else inc).append(w.lstrip("-").casefold())
    return inc, exc


def fetch(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except Exception as e:
            if i == tries - 1:
                print(f"  ! ошибка загрузки: {e}")
            time.sleep(2)
    return None


def parse(xml_bytes):
    root = ET.fromstring(xml_bytes)
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", default="", namespaces=NS)
        title = e.findtext("a:title", default="", namespaces=NS)
        pub = e.findtext("a:published", default="", namespaces=NS)
        link_el = e.find("a:link", NS)
        link = link_el.get("href") if link_el is not None else f"https://www.youtube.com/watch?v={vid}"
        try:
            dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
        except ValueError:
            continue
        yield vid, title, link, dt


SEND_FAILS = 0


def send(text):
    global SEND_FAILS
    if DRY:
        print("  [DRY] ->", text.replace("\n", " | "))
        return True
    data = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": text}).encode()
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for _ in range(3):
        try:
            with urllib.request.urlopen(url, data=data, timeout=20) as r:
                if json.loads(r.read()).get("ok"):
                    return True
        except urllib.error.HTTPError as e:
            if e.code == 429:          # Telegram просит подождать
                time.sleep(5)
                continue
            print("  ! Telegram:", e.code, e.read()[:200])
            if e.code in (400, 401, 403, 404):
                print("❌ Telegram отклонил запрос: неверный BOT_TOKEN или CHAT_ID в секретах GitHub.")
                sys.exit(1)
            SEND_FAILS += 1
            return False
        except Exception as e:
            print("  ! Telegram:", e)
        time.sleep(2)
    SEND_FAILS += 1
    return False


def main():
    if os.environ.get("GITHUB_ACTIONS") == "true" and not (BOT_TOKEN and CHAT_ID):
        missing = [n for n, v in (("BOT_TOKEN", BOT_TOKEN), ("CHAT_ID", CHAT_ID)) if not v]
        print("❌ ОШИБКА: не найдены секреты: " + ", ".join(missing))
        print("Settings → Secrets and variables → Actions → вкладка Secrets → New repository secret")
        print("Имена должны быть точно: BOT_TOKEN и CHAT_ID (заглавными, без пробелов).")
        sys.exit(1)
    first_run = not os.path.exists(SEEN_FILE)
    state = {} if first_run else json.load(open(SEEN_FILE, encoding="utf-8"))
    if isinstance(state, list):          # старый формат seen.json
        state = {"ids": state, "feeds": []}
    seen = state.get("ids", [])
    known_feeds = set(state.get("feeds", []))
    seen_set = set(seen)
    inc, exc = load_keywords()
    now = datetime.now(timezone.utc)

    to_send, matched_all, ok_feeds, failed = [], [], 0, []
    feeds = load_feeds()
    for name, url, mode in feeds:
        raw = fetch(url)
        if not raw:
            failed.append(name)
            continue
        try:
            items = list(parse(raw))
        except ET.ParseError as e:
            print(f"{name}: ошибка XML {e}")
            failed.append(name)
            continue
        ok_feeds += 1
        new = 0
        is_new_feed = first_run or url not in known_feeds
        max_age = timedelta(hours=FIRST_RUN_HOURS) if is_new_feed else timedelta(days=MAX_AGE_DAYS)
        known_feeds.add(url)
        for vid, title, link, dt in items:
            t = title.casefold()
            ok = (now - dt <= timedelta(days=MAX_AGE_DAYS)
                  and not any(x in t for x in exc)
                  and not (SKIP_SHORTS and ("/shorts/" in link or "#shorts" in t))
                  and (mode == "all" or any(k in t for k in inc)))
            if ok:
                matched_all.append((dt, name, title, link))
            if vid in seen_set:
                continue
            seen.append(vid); seen_set.add(vid)
            if now - dt > max_age or not ok:
                continue
            to_send.append((dt, name, title, link)); new += 1
        print(f"{name}: {len(items)} в ленте, к отправке {new}" + (" (новый канал)" if is_new_feed and not first_run else ""))

    to_send.sort()                       # старые -> новые
    if len(to_send) > MAX_MSGS_PER_RUN:
        print(f"Слишком много ({len(to_send)}), отправляю последние {MAX_MSGS_PER_RUN}")
        to_send = to_send[-MAX_MSGS_PER_RUN:]

    if first_run:
        send(f"✅ Мониторинг JP/TH запущен\nКаналов: {len(feeds)} · проверка каждые 15 мин\n"
             f"Сейчас пришлю подходящие видео за последние {FIRST_RUN_HOURS} ч.")

    for dt, name, title, link in to_send:
        text = f"🎬 {title}\n📺 {name} · 📅 {dt.astimezone(MSK):%d.%m %H:%M} МСК\n{link}"
        send(text)
        time.sleep(1)

    if MANUAL:
        last3 = sorted(matched_all)[-3:][::-1]
        rep = (f"🧪 Ручная проверка\n"
               f"✅ Каналов проверено: {ok_feeds} из {len(feeds)}\n"
               f"🆕 Новых видео сейчас: {len(to_send)}\n"
               f"📦 Подходящих за {MAX_AGE_DAYS} дней: {len(matched_all)}")
        if failed:
            rep += "\n⚠️ Не ответили: " + ", ".join(failed)
        if last3:
            rep += "\n\nПоследние подходящие:"
            for dt, name, title, link in last3:
                rep += f"\n\n• {title[:100]}\n  {name} · {dt.astimezone(MSK):%d.%m %H:%M}\n  {link}"
        send(rep)

    json.dump({"ids": seen[-5000:], "feeds": sorted(known_feeds)},
              open(SEEN_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"Готово. Отправлено: {len(to_send)}. DRY={DRY}")
    if SEND_FAILS:
        print(f"❌ Telegram не принял {SEND_FAILS} сообщ. Проверьте BOT_TOKEN и CHAT_ID в секретах.")
        sys.exit(1)


if __name__ == "__main__":
    main()
