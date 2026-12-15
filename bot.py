"""Бот расписания САФУ.

Каждый запуск: скачивает расписание группы, сообщает об изменениях
и один раз в день (вечером) присылает пары на завтра. После полуночи
бот правит это сообщение («Завтра» меняется на «Сегодня»), а когда день
прошёл, удаляет его. Уведомления об изменениях тоже удаляются, когда их
дни прошли (но не позже NOTICE_MAX_HOURS часов).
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


# ---------- ОФОРМЛЕНИЕ ----------
# Настроение дня по числу очных пар (дистанционные не считаются):
# (большой эмодзи, заголовок). Эмодзи приходит отдельным сообщением,
# такое Telegram показывает крупно и анимирует. {day} = «Завтра» или «Сегодня».
MOOD_BUSY = ("💀", "🔥 {day} ебашим 💪")    # 3 пары и больше
MOOD_LIGHT = ("😌", "☕ {day} на лайте")     # 1–2 пары
MOOD_FREE = ("😎", "🌴 {day} полный чилл")   # очных пар нет
# Эти два важнее числа пар (онлайн тоже считается):
MOOD_EXAM = ("🙏", "🚨 Пиздец...")      # есть экзамен
MOOD_CREDIT = ("🤞", "📝 Пиздец...")    # есть зачёт или дифзачёт
TITLE_CAPS = True   # заголовок дня капсом: «ЗАВТРА ЕБАШИМ»

# Вид занятия: (значок, как писать). Можно использовать <b>, <i>, <u>.
KINDS = {
    "Лекция": ("🎓", "лекция"),
    "Практическое занятие": ("✍️", "практика"),
    "Лабораторная работа": ("🧪", "лаба"),
    "Семинар": ("💬", "семинар"),
    "Консультация": ("🙋", "консультация"),
    "Зачет": ("📝", "<b>зачёт</b>"),
    "Дифференцированный зачет": ("📝", "<b>дифзачёт</b>"),
    "Экзамен": ("🚨", "<b>ЭКЗАМЕН</b>"),
}

# Значки предметов (у остальных будет 📚)
SUBJECT_ICONS = {
    "Высшая математика": "📐",
    "Химия": "⚗️",
    "Химия нефти и газа": "🛢️",
    "Геология нефти и газа": "🪨",
    "История России": "🏛️",
    "Основы российской государственности": "🇷🇺",
    "Иностранный язык": "🌍",
    "Цифровая культура": "💻",
    "Прикладная физическая культура и спорт": "🏃",
    "Инженерная графика": "📏",
    "Правовая и финансовая грамотность": "⚖️",
}
# -------------------------------

URL = f"https://ruz.narfu.ru/?icalendar&oid={GROUP_ID}&cod={GROUP}"
STATE_FILE = Path(__file__).with_name("state.json")
MSK = timezone(timedelta(hours=3))
DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]
# Telegram даёт боту удалять свои сообщения только 48 часов после отправки,
# поэтому уведомления об изменениях удаляем не позже чем через столько часов
NOTICE_MAX_HOURS = 42
PAIR_NUMBERS = {"08:20": 1, "10:10": 2, "12:00": 3, "14:30": 4, "16:15": 5, "18:00": 6, "19:45": 7}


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


def plural(n, one, few, many):
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def mood(lessons):
    """Настроение дня: сначала экзамен и зачёт, потом число очных пар
    (одна пара по времени = одна пара)."""
    kinds = {x["kind"] for x in lessons}
    if "Экзамен" in kinds:
        return MOOD_EXAM
    if kinds & {"Зачет", "Дифференцированный зачет"}:
        return MOOD_CREDIT
    pairs = len({x["start"] for x in lessons if not is_remote(x)})
    return MOOD_BUSY if pairs >= 3 else MOOD_LIGHT if pairs else MOOD_FREE


def day_name(day):
    return f"{DAYS[day.weekday()]}, {day.day} {MONTHS[day.month - 1]}"


def day_summary(day, lessons):
    """Например: «среда, 16 декабря · 5 пар · 08:20 – 17:50»."""
    parts = [day_name(day)]
    slots = {x["start"] for x in lessons}
    if not slots:
        return " · ".join(parts + ["пар нет"])
    count = f"{len(slots)} {plural(len(slots), 'пара', 'пары', 'пар')}"
    remote = len({x["start"] for x in lessons if is_remote(x)})
    if remote:
        count += f", из них {remote} онлайн"
    start = lessons[0]["time"].split("-")[0]
    end = max(x["time"].split("-")[-1] for x in lessons)
    return " · ".join(parts + [count, f"{start} – {end}"])


def kind_label(kind):
    return KINDS.get(kind) or ("📌", html.escape(kind.lower()))


def card(lesson, old=None, crossed=False):
    """Пара в виде цитаты. old: прежняя версия пары, её значения будут
    зачёркнуты рядом с новыми. crossed: зачеркнуть предмет (пару убрали)."""
    e = html.escape

    def changed(key):
        return old is not None and old[key] and old[key] != lesson[key]

    number = PAIR_NUMBERS.get(lesson["time"].split("-")[0])
    badge = f"{number}️⃣" if number else "🕐"
    time = f"<b>{e(lesson['time'].replace('-', ' – '))}</b>"
    if changed("time"):
        time = f"<s>{e(old['time'].replace('-', ' – '))}</s> → {time}"
    icon, label = kind_label(lesson["kind"])
    if changed("kind"):
        label = f"<s>{kind_label(old['kind'])[1]}</s> → {label}"
    subject = f"<b>{e(lesson['subject'])}</b>"
    if crossed:
        subject = f"<s>{subject}</s>"

    lines = [f"{badge} {time} · {icon} {label}",
             f"{SUBJECT_ICONS.get(lesson['subject'], '📚')} {subject}"]
    for key, mark in (("place", "🏠" if is_remote(lesson) else "📍"), ("teacher", "👤")):
        if lesson[key] or changed(key):
            value = e(lesson[key]) or "—"
            if key == "teacher":
                value = f"<i>{value}</i>"
            if changed(key):
                value = f"<s>{e(old[key])}</s> → {value}"
            lines.append(f"{mark} {value}")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def find_changes(old, new, now):
    """Сравнивает два расписания и возвращает [(дата пары, готовый текст), ...]."""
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
        title = "➕ <b>Добавили</b>" if not a else "❌ <b>Убрали</b>" if not b else "✏️ <b>Изменили</b>"
        lesson = b or a
        shown = card(lesson, old=a if a and b else None, crossed=not b)
        result.append((when(lesson).date().isoformat(), f"{title} · {day_name(when(lesson))}\n{shown}"))
    return result


def telegram(method, **params):
    """Вызывает метод Bot API и возвращает его result."""
    data = urllib.parse.urlencode({"chat_id": os.environ["CHAT_ID"].strip(), **params}).encode()
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/{method}"
    try:
        with urllib.request.urlopen(url, data, timeout=60) as response:
            return json.loads(response.read())["result"]
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Telegram ответил ошибкой: {error.read().decode()}") from None


def send(blocks):
    """Отправляет блоки текста, разбивая слишком длинные сообщения.
    Возвращает id отправленных сообщений."""
    messages, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) > 3800:
            messages.append(current)
            current = ""
        current += ("\n\n" if current else "") + block
    messages.append(current)
    return [telegram("sendMessage", text=text, parse_mode="HTML")["message_id"] for text in messages]


def try_telegram(method, **params):
    """Как telegram(), но ошибка не останавливает бота, а только пишется в лог:
    например, сообщение уже удалили вручную."""
    try:
        telegram(method, **params)
    except Exception as error:
        if "message is not modified" not in str(error):
            print(f"{method} {params.get('message_id')} не удалось: {error}")


def edit(message_id, text):
    try_telegram("editMessageText", message_id=message_id, text=text, parse_mode="HTML")


def delete(message_id):
    try_telegram("deleteMessage", message_id=message_id)


def my_lessons(lessons, day):
    return [x for x in lessons if is_mine(x) and when(x).date() == day]


def day_message(day, lessons, day_word):
    """Большой эмодзи и текст сообщения с парами на день."""
    big_emoji, title = mood(lessons)
    title = title.format(day=day_word)
    if TITLE_CAPS:
        title = title.upper()
    header = f"<b>{title}</b>\n<i>{day_summary(day, lessons)}</i>"
    return big_emoji, "\n\n".join([header] + [card(x) for x in lessons])


def main(now=None):
    now = now or datetime.now(MSK)
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    first_run = not state
    old = state.get("lessons", [])
    new = parse(download())
    if old and not new and any(when(x) > now for x in old):
        raise RuntimeError("Сайт вернул пустое расписание, похоже на сбой. Пропускаю.")

    # 1. Изменения. Уведомление удалим, когда пройдёт последний из его дней
    changes = find_changes(old, new, now) if old else []
    if changes:
        ids = send(["⚠️ <b>Изменения в расписании</b>"] + [text for _, text in changes])
        state.setdefault("notices", []).append(
            {"date": max(date for date, _ in changes), "sent": now.isoformat(), "ids": ids})

    # 2. Уже отправленные сообщения с парами: после полуночи «Завтра»
    #    превращается в «Сегодня» (заодно подтягиваются ночные изменения),
    #    а сообщения за прошедшие дни удаляются, чтобы не засорять чат.
    today = now.date().isoformat()
    kept = []
    for sent in state.get("day_messages", []):
        if sent["date"] < today:
            delete(sent["emoji_id"])
            delete(sent["id"])
            continue
        if sent["date"] == today and sent["word"] == "Завтра":
            big_emoji, text = day_message(now.date(), my_lessons(new, now.date()), "Сегодня")
            edit(sent["id"], text)
            if big_emoji != sent["emoji"]:
                edit(sent["emoji_id"], big_emoji)
            sent.update(word="Сегодня", emoji=big_emoji)
        kept.append(sent)
    state["day_messages"] = kept

    # Уведомления об изменениях: удаляем, когда их дни прошли,
    # но не позже NOTICE_MAX_HOURS после отправки (потом Telegram не даст)
    deadline = now - timedelta(hours=NOTICE_MAX_HOURS)
    notices = []
    for notice in state.get("notices", []):
        if notice["date"] < today or datetime.fromisoformat(notice["sent"]) <= deadline:
            for message_id in notice["ids"]:
                delete(message_id)
        else:
            notices.append(notice)
    state["notices"] = notices

    # 3. Пары на день: вечером на завтра, а если вечер пропущен, то утром на сегодня
    evening = now.hour >= EVENING_HOUR
    day = now.date() + timedelta(days=1 if evening else 0)
    if state.get("sent_for", "") < day.isoformat():
        lessons = my_lessons(new, day)
        day_before = my_lessons(new, day - timedelta(days=1))
        if lessons or day_before or first_run:  # в каникулы не пишем каждый день «полный чилл»
            word = "Завтра" if evening else "Сегодня"
            big_emoji, text = day_message(day, lessons, word)
            emoji_id = send([big_emoji])[0]
            message_id = send([text])[0]
            state["day_messages"].append({"date": day.isoformat(), "word": word, "id": message_id,
                                          "emoji": big_emoji, "emoji_id": emoji_id})
        state["sent_for"] = day.isoformat()

    state["lessons"] = new
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    print(f"Готово: занятий {len(new)}, изменений {len(changes)}")


if __name__ == "__main__":
    for name in ("BOT_TOKEN", "CHAT_ID"):
        if not os.environ.get(name):
            sys.exit(f"Не задана переменная {name}")
    main()
