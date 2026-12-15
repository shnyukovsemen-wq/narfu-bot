"""Бот расписания САФУ.

Каждый запуск: скачивает расписание группы, сообщает об изменениях
и один раз в день (вечером) присылает пары на завтра.
Сторонние библиотеки не нужны.
"""
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------- НАСТРОЙКИ ----------
GROUP = "111605"      # номер группы
GROUP_ID = "20984"    # id группы из ссылки на сайте (?timetable&group=20984)

# Твои подгруппы. Если оставить "", бот покажет пары всех подгрупп.
MY_SUBGROUPS = {
    "Иностранный язык": "ВШЭНиГ_№9",
    "Цифровая культура": "111605_ЦК_01",
    "Химия нефти и газа": "",   # "111605_1" или "111605_2"
}

EVENING_HOUR = 18     # после скольки (по Москве) присылать пары на завтра
WATCH_DAYS = 14       # об изменениях на сколько дней вперёд сообщать

# Заголовок пар на день по числу очных пар (дистанционные не считаются).
# {day} заменяется на «Завтра» или «Сегодня».
TITLE_BUSY = "🔥 {day} ебашим 💪"       # 3 пары и больше
TITLE_LIGHT = "😌 {day} на лайте ☕"     # 1–2 пары
TITLE_FREE = "😎 {day} полный чилл 🌴"   # очных пар нет
# -------------------------------

URL = f"https://ruz.narfu.ru/?icalendar&oid={GROUP_ID}&cod={GROUP}"
STATE_FILE = Path(__file__).with_name("state.json")
MSK = timezone(timedelta(hours=3))
DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def download():
    request = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        text = response.read().decode("utf-8")
    if not text.startswith("BEGIN:VCALENDAR"):
        raise RuntimeError("Сайт вернул не расписание (возможно, он сейчас недоступен)")
    return text


def unescape(value):
    return value.replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()


def nice_place(place):
    if place.startswith("в.з.") or "дистанц" in place.lower():
        return "дистанционно"
    match = re.match(r"А-(НСД|Л)([^/]+)/(.+)", place)
    if not match:
        return place
    street = {"НСД": "наб. Северной Двины", "Л": "пр. Ломоносова"}[match[1]]
    return f"ауд. {match[3]}, {street}, {match[2].replace('к', ' корп. ')}"


def parse(text):
    text = re.sub(r"\r?\n[ \t]", "", text)  # склеиваем перенесённые строки
    lessons = []
    for block in text.split("BEGIN:VEVENT")[1:]:
        fields = dict(re.findall(r"^([A-Z]+):(.*?)\r?$", block, re.M))
        start = datetime.strptime(fields["DTSTART"], "%Y%m%dT%H%M%SZ")
        start = start.replace(tzinfo=timezone.utc).astimezone(MSK)
        # номер пары, поток, предмет, вид занятия, преподаватель, аудитория
        info = [unescape(x) for x in fields["DESCRIPTION"].split("\\n")] + [""] * 5
        time = re.search(r"\((.+?)\)", info[0])
        lessons.append({
            "start": start.isoformat(),
            "time": time[1] if time else start.strftime("%H:%M"),
            "stream": info[1].split(":", 1)[-1].strip(),
            "subject": unescape(fields["SUMMARY"]),
            "kind": info[3],
            "teacher": info[4],
            "place": nice_place(unescape(fields.get("LOCATION", ""))),
        })
    unique = {tuple(x.values()): x for x in lessons}  # сайт дублирует события с разными UID
    return sorted(unique.values(), key=lambda x: (x["start"], x["subject"], x["stream"]))


def is_mine(lesson):
    mine = MY_SUBGROUPS.get(lesson["subject"])
    streams = [s.strip() for s in lesson["stream"].split(",")]
    return not mine or mine in streams or GROUP in streams


def when(lesson):
    return datetime.fromisoformat(lesson["start"])


def is_remote(lesson):
    return lesson["place"] == "дистанционно"


def headline(lessons, day_word):
    """Заголовок дня: считаем очные пары, одна пара по времени = одна пара."""
    pairs = len({x["start"] for x in lessons if not is_remote(x)})
    template = TITLE_BUSY if pairs >= 3 else TITLE_LIGHT if pairs else TITLE_FREE
    return template.format(day=day_word)


def show(lesson):
    e = html.escape
    lines = [f"🕐 <b>{e(lesson['time'])}</b>  {e(lesson['subject'])}", f"      {e(lesson['kind'])}"]
    if lesson["place"]:
        lines.append(f"      {'💻' if is_remote(lesson) else '📍'} {e(lesson['place'])}")
    if lesson["teacher"]:
        lines.append(f"      👤 {e(lesson['teacher'])}")
    return "\n".join(lines)


def day_name(day):
    return f"{DAYS[day.weekday()]}, {day:%d.%m}"


def find_changes(old, new, now):
    """Сравнивает два расписания и возвращает список готовых текстов."""
    limit = now + timedelta(days=WATCH_DAYS)

    def index(lessons):
        return {(x["start"], x["subject"], x["stream"]): x
                for x in lessons if is_mine(x) and now < when(x) < limit}

    before, after = index(old), index(new)
    result = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        if a == b:
            continue
        title = "➕ Добавили" if not a else "❌ Убрали" if not b else "✏️ Изменили"
        lesson = b or a
        text = f"{title} ({day_name(when(lesson))})\n{show(lesson)}"
        if a and b:
            was = [a[k] for k in ("time", "kind", "place", "teacher") if a[k] != b[k] and a[k]]
            if was:
                text += f"\n      <i>было: {html.escape('; '.join(was))}</i>"
        result.append(text)
    return result


def send(blocks):
    """Отправляет блоки текста, разбивая слишком длинные сообщения."""
    messages, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) > 3800:
            messages.append(current)
            current = ""
        current += ("\n\n" if current else "") + block
    messages.append(current)
    for text in messages:
        data = urllib.parse.urlencode({
            "chat_id": os.environ["CHAT_ID"].strip(), "text": text, "parse_mode": "HTML",
        }).encode()
        url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/sendMessage"
        try:
            urllib.request.urlopen(url, data, timeout=60).close()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"Telegram ответил ошибкой: {error.read().decode()}") from None


def main(now=None):
    now = now or datetime.now(MSK)
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    old = state.get("lessons", [])
    new = parse(download())
    if old and not new and any(when(x) > now for x in old):
        raise RuntimeError("Сайт вернул пустое расписание, похоже на сбой. Пропускаю.")

    # 1. Изменения
    changes = find_changes(old, new, now) if old else []
    if changes:
        send(["⚠️ <b>Изменения в расписании</b>"] + changes)

    # 2. Пары на день: вечером на завтра, а если вечер пропущен, то утром на сегодня
    evening = now.hour >= EVENING_HOUR
    day = now.date() + timedelta(days=1 if evening else 0)
    if state.get("sent_for", "") < day.isoformat():
        lessons = [x for x in new if is_mine(x) and when(x).date() == day]
        day_before = [x for x in new if is_mine(x) and when(x).date() == day - timedelta(days=1)]
        title = f"<b>{headline(lessons, 'Завтра' if evening else 'Сегодня')}</b>\n{day_name(day)}"
        if lessons or day_before or not state:  # в каникулы не пишем каждый день «полный чилл»
            send([title] + [show(x) for x in lessons])
        state["sent_for"] = day.isoformat()

    state["lessons"] = new
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    print(f"Готово: занятий {len(new)}, изменений {len(changes)}")


if __name__ == "__main__":
    for name in ("BOT_TOKEN", "CHAT_ID"):
        if not os.environ.get(name):
            sys.exit(f"Не задана переменная {name}")
    main()
