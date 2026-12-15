"""Бот расписания САФУ.

Каждый запуск (раз в час через GitHub Actions):
- отвечает на /start: присылает человеку его id, а владельцу пишет, кто это;
- для каждого подписчика скачивает расписание его группы, сообщает об
  изменениях и вечером присылает пары на завтра. После полуночи бот правит
  это сообщение («Завтра» меняется на «Сегодня»), а когда день прошёл,
  удаляет его. Уведомления об изменениях тоже удаляются, когда их дни
  прошли (но не позже NOTICE_MAX_HOURS часов).

Подписчики: владелец (чат из секрета CHAT_ID, группа и подгруппы ниже
в настройках) и люди из секрета SUBSCRIBERS, по одному на строку:

    Имя | id в Telegram | номер группы | подгруппы через запятую
    Петя | 123456789 | 111604 | ВШЭНиГ_№3, 111604_ЦК_02

Подгруппы можно не писать: тогда бот покажет пары всех подгрупп. Какие
подгруппы есть у группы, бот присылает владельцу, когда человек подключён.
Если номер группы на сайте встречается несколько раз, пишите его с id
группы из ссылки на сайте: 1.5.5/12345.

Сторонние библиотеки не нужны.
"""
import copy
import hashlib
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
# Твоя группа и подгруппы (сообщения приходят в чат из секрета CHAT_ID).
# Подгруппы пишутся как на сайте. Где подгруппа не указана, бот покажет
# пары всех подгрупп (химия нефти и газа: "111605_1" или "111605_2").
MY_GROUP = "111605"
MY_SUBGROUPS = ["ВШЭНиГ_№9", "111605_ЦК_01"]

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
# У аудиторий с номером из 4 цифр не писать адрес: корпус и так понятен
# по первой цифре («ауд. 2322» вместо «ауд. 2322, наб. Северной Двины, 22»)
SHORT_ROOMS = True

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

SITE = "https://ruz.narfu.ru/"
STATE_FILE = Path(__file__).with_name("state.json")
MSK = timezone(timedelta(hours=3))
DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]
# Telegram даёт боту удалять свои сообщения только 48 часов после отправки,
# поэтому уведомления об изменениях удаляем не позже чем через столько часов
NOTICE_MAX_HOURS = 42
PAIR_NUMBERS = {"08:20": 1, "10:10": 2, "12:00": 3, "14:30": 4, "16:15": 5, "18:00": 6, "19:45": 7}


class ConfigProblem(Exception):
    """Ошибка в настройках, о которой нужно один раз сказать владельцу."""


# ---------- сайт САФУ ----------

def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8")


def download(group_id, number):
    """Текст iCal или "", если у группы на сайте сейчас нет ни одной пары
    (тогда сайт отвечает 404)."""
    try:
        text = fetch(f"{SITE}?icalendar&oid={group_id}&cod={urllib.parse.quote(number)}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return ""
        raise
    if not text.startswith("BEGIN:VCALENDAR"):
        raise RuntimeError("Сайт вернул не расписание (возможно, он сейчас недоступен)")
    return text


_directory = {}


def group_directory():
    """{номер группы: {id, ...}} по спискам групп всех институтов на сайте."""
    if not _directory:
        index = fetch(SITE)
        for institution in dict.fromkeys(re.findall(r"\?groups&institution=(\d+)", index)):
            page = fetch(f"{SITE}?groups&institution={institution}")
            found = re.findall(r'\?timetable&group=(\d+)">\s*<span class="number">([^<]+)</span>', page)
            for group_id, number in found:
                _directory.setdefault(html.unescape(number).strip(), set()).add(group_id)
    return _directory


def resolve_group(spec, info):
    """Номер и id группы. spec — «111605» или «1.5.5/12345»; найденный id
    запоминается в info, чтобы не искать его каждый раз."""
    number, _, explicit = (part.strip() for part in spec.partition("/"))
    if explicit:
        return number, explicit
    if not info.get("id"):
        ids = group_directory().get(number, set())
        if not ids:
            raise ConfigProblem(f"Группа {number} не найдена на сайте САФУ. Проверь номер.")
        if len(ids) > 1:
            raise ConfigProblem(f"Номер {number} на сайте у нескольких групп (id: {', '.join(sorted(ids))}). "
                                f"Напиши группу с id, например {number}/{min(ids)}.")
        info["id"] = ids.pop()
    return number, info["id"]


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


def short_place(place):
    """Как писать место в сообщении (см. SHORT_ROOMS). В state.json место
    хранится полностью, поэтому настройку можно менять без ложных
    сообщений об изменениях."""
    match = re.match(r"ауд\. (\d{4}),", place)
    return f"ауд. {match[1]}" if SHORT_ROOMS and match else place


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


# ---------- подгруппы ----------

def streams_of(lesson):
    return [s.strip() for s in lesson["stream"].split(",")]


def subgroup_map(chosen, chat, lessons):
    """{предмет: подгруппа} по списку выбранных подгрупп. Запоминается
    в состоянии чата, чтобы предмет оставался за подгруппой, даже когда
    её пары закончатся."""
    if chat.get("subgroups_for") != chosen:
        chat["subgroups_for"], chat["subgroups"] = list(chosen), {}
    for lesson in lessons:
        streams = streams_of(lesson)
        for token in chosen:
            if token in streams:
                chat["subgroups"].setdefault(lesson["subject"], token)
    return chat["subgroups"]


def is_mine(lesson, number, mapping):
    mine = mapping.get(lesson["subject"])
    streams = streams_of(lesson)
    return not mine or mine in streams or number in streams


def subgroup_options(lessons, number):
    """{предмет: [подгруппы]} для предметов, где у группы есть подгруппы."""
    options = {}
    for lesson in lessons:
        streams = streams_of(lesson)
        if number in streams:
            continue
        own = [s for s in streams if s.startswith(number)] or streams
        options.setdefault(lesson["subject"], set()).update(own)
    return {subject: sorted(tokens) for subject, tokens in sorted(options.items())}


# ---------- оформление ----------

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

    def shown(item, key):
        return short_place(item[key]) if key == "place" else item[key]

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
            value = e(shown(lesson, key)) or "—"
            if key == "teacher":
                value = f"<i>{value}</i>"
            if changed(key):
                value = f"<s>{e(shown(old, key))}</s> → {value}"
            lines.append(f"{mark} {value}")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def day_message(day, lessons, day_word):
    """Большой эмодзи и текст сообщения с парами на день."""
    big_emoji, title = mood(lessons)
    title = title.format(day=day_word)
    if TITLE_CAPS:
        title = title.upper()
    header = f"<b>{title}</b>\n<i>{day_summary(day, lessons)}</i>"
    return big_emoji, "\n\n".join([header] + [card(x) for x in lessons])


def find_changes(old, new, now, mine):
    """Сравнивает два расписания и возвращает [(дата пары, готовый текст), ...]."""
    limit = now + timedelta(days=WATCH_DAYS)

    def index(lessons):
        return {(x["start"], x["subject"], x["stream"]): x
                for x in lessons if mine(x) and now < when(x) < limit}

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


def subgroups_hint(sub, number, lessons, mapping):
    """Сообщение владельцу: человек подключён, какие подгруппы можно указать."""
    e = html.escape
    lines = [f"✅ Подключили: <b>{e(sub['name'])}</b>, группа {e(number)}"]
    options = subgroup_options(lessons, number)
    if options:
        lines.append("\nПодгруппы, которые можно указать в SUBSCRIBERS (через запятую):")
        for subject, tokens in options.items():
            shown = ", ".join(f"<b>{e(t)}</b> ✅" if t == mapping.get(subject) else e(t) for t in tokens)
            lines.append(f"{SUBJECT_ICONS.get(subject, '📚')} {e(subject)}: {shown}")
        lines.append("\nГде подгруппа не указана, приходят пары всех подгрупп.")
    return "\n".join(lines)


# ---------- Telegram ----------

def telegram(method, **params):
    """Вызывает метод Bot API и возвращает его result."""
    data = urllib.parse.urlencode(params).encode()
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/{method}"
    try:
        with urllib.request.urlopen(url, data, timeout=60) as response:
            return json.loads(response.read())["result"]
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Telegram ответил ошибкой: {error.read().decode()}") from None


def send(chat_id, blocks):
    """Отправляет блоки текста, разбивая слишком длинные сообщения.
    Возвращает id отправленных сообщений."""
    messages, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) > 3800:
            messages.append(current)
            current = ""
        current += ("\n\n" if current else "") + block
    messages.append(current)
    return [telegram("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML")["message_id"]
            for text in messages]


def try_telegram(method, **params):
    """Как telegram(), но ошибка не останавливает бота, а только пишется в лог:
    например, сообщение уже удалили вручную."""
    try:
        telegram(method, **params)
    except Exception as error:
        if "message is not modified" not in str(error):
            print(f"{method} {params.get('message_id', '')} не удалось: {error}")


def edit(chat_id, message_id, text):
    try_telegram("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML")


def delete(chat_id, message_id):
    try_telegram("deleteMessage", chat_id=chat_id, message_id=message_id)


def warn_owner(state, owner, text):
    """Пишет владельцу о проблеме, но одну и ту же проблему только один раз."""
    mark = hashlib.sha256(text.encode()).hexdigest()[:12]
    warned = state.setdefault("warned", [])
    if mark not in warned:
        try_telegram("sendMessage", chat_id=owner, text=f"⚠️ {text}")
        state["warned"] = (warned + [mark])[-50:]


def answer_start(state, subscribers, owner):
    """Отвечает на /start: человеку — его id, владельцу — кто написал."""
    try:
        updates = telegram("getUpdates", offset=state.get("update_offset", 0),
                           allowed_updates='["message"]')
    except Exception as error:
        print(f"Не удалось прочитать сообщения боту: {error}")
        return
    known = {s["chat_id"] for s in subscribers}
    for update in updates:
        state["update_offset"] = update["update_id"] + 1
        message = update.get("message") or {}
        if not message.get("text", "").startswith("/start"):
            continue
        chat = message["chat"]
        chat_id = str(chat["id"])
        if chat_id in known:
            try_telegram("sendMessage", chat_id=chat_id,
                         text="Ты уже в списке: расписание приходит сюда каждый вечер 👌")
            continue
        name = chat.get("title") or chat.get("first_name") or "Без имени"
        who = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
        if chat.get("username"):
            who += f" (@{chat['username']})"
        try_telegram("sendMessage", chat_id=chat_id, parse_mode="HTML", text=(
            f"👋 Привет! Твой id: <code>{chat_id}</code>\n"
            "Я уже отправил его владельцу бота. Как только тебя добавят в список, "
            "сюда начнёт приходить расписание."))
        try_telegram("sendMessage", chat_id=owner, parse_mode="HTML", text=(
            f"👤 Новый человек в боте: {html.escape(who or 'без имени')}\n"
            f"id: <code>{chat_id}</code>\n\n"
            "Чтобы подключить, добавь в секрет SUBSCRIBERS строку:\n"
            f"<code>{html.escape(name)} | {chat_id} | номер группы | подгруппы</code>"))


# ---------- подписчики и состояние ----------

def chat_key(chat_id):
    """Отпечаток chat id для state.json: сам id в открытый репозиторий не попадает."""
    salt = os.environ["BOT_TOKEN"].strip()
    return hashlib.sha256(f"{salt}:{chat_id}".encode()).hexdigest()[:16]


def load_subscribers(warnings):
    owner = os.environ["CHAT_ID"].strip()
    subscribers = {owner: {"name": "владелец", "chat_id": owner, "group": MY_GROUP,
                           "subgroups": list(MY_SUBGROUPS), "owner": True}}
    for n, line in enumerate(os.environ.get("SUBSCRIBERS", "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        name, chat_id, group, subgroups = (parts + [""] * 4)[:4]
        if not re.fullmatch(r"-?\d+", chat_id) or not group:
            warnings.append(f"Строка {n} в SUBSCRIBERS не разобрана: нужно «Имя | id | группа | подгруппы».")
            continue
        subscribers[chat_id] = {"name": name or chat_id, "chat_id": chat_id, "group": group,
                                "subgroups": [s.strip() for s in subgroups.split(",") if s.strip()],
                                "owner": chat_id == owner}
    return list(subscribers.values())


def load_state():
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    if "lessons" in state:  # старый формат: один чат и одна группа
        owner_chat = {k: state[k] for k in ("sent_for", "day_messages", "notices") if k in state}
        state = {"groups": {MY_GROUP: {"lessons": state["lessons"]}},
                 "chats": {chat_key(os.environ["CHAT_ID"].strip()): owner_chat}}
    return state


def serve(sub, number, chat, old, new, now):
    """Всё для одного подписчика: изменения, правки и удаления старых
    сообщений, пары на день. chat — его состояние, меняется на месте.
    Возвращает число изменений."""
    chat_id = sub["chat_id"]
    first_run = not chat
    mapping = subgroup_map(sub["subgroups"], chat, old + new)

    def lessons_on(day):
        return [x for x in new if is_mine(x, number, mapping) and when(x).date() == day]

    if first_run and not sub["owner"]:
        greeting = (f"👋 Привет! Теперь сюда будет приходить расписание группы <b>{html.escape(number)}</b>: "
                    "вечером пары на завтра и сообщения, если что-то поменяется.")
        if not new:
            greeting += ("\n\nСейчас на сайте САФУ у твоей группы нет ни одной пары. "
                         "Как только расписание появится, я начну его присылать.")
        send(chat_id, [greeting])

    # 1. Изменения. Уведомление удалим, когда пройдёт последний из его дней.
    #    Если раньше расписания не было совсем, «добавленные» пары не перечисляем.
    changes = [] if first_run or not old else find_changes(old, new, now, lambda x: is_mine(x, number, mapping))
    if changes:
        ids = send(chat_id, ["⚠️ <b>Изменения в расписании</b>"] + [text for _, text in changes])
        chat.setdefault("notices", []).append(
            {"date": max(date for date, _ in changes), "sent": now.isoformat(), "ids": ids})

    # 2. Уже отправленные сообщения с парами: после полуночи «Завтра»
    #    превращается в «Сегодня» (заодно подтягиваются ночные изменения),
    #    а сообщения за прошедшие дни удаляются, чтобы не засорять чат.
    today = now.date().isoformat()
    kept = []
    for sent in chat.get("day_messages", []):
        if sent["date"] < today:
            delete(chat_id, sent["emoji_id"])
            delete(chat_id, sent["id"])
            continue
        if sent["date"] == today and sent["word"] == "Завтра":
            big_emoji, text = day_message(now.date(), lessons_on(now.date()), "Сегодня")
            edit(chat_id, sent["id"], text)
            if big_emoji != sent["emoji"]:
                edit(chat_id, sent["emoji_id"], big_emoji)
            sent.update(word="Сегодня", emoji=big_emoji)
        kept.append(sent)
    chat["day_messages"] = kept

    # Уведомления об изменениях: удаляем, когда их дни прошли,
    # но не позже NOTICE_MAX_HOURS после отправки (потом Telegram не даст)
    deadline = now - timedelta(hours=NOTICE_MAX_HOURS)
    notices = []
    for notice in chat.get("notices", []):
        if notice["date"] < today or datetime.fromisoformat(notice["sent"]) <= deadline:
            for message_id in notice["ids"]:
                delete(chat_id, message_id)
        else:
            notices.append(notice)
    chat["notices"] = notices

    # 3. Пары на день: вечером на завтра, а если вечер пропущен, то утром на сегодня
    evening = now.hour >= EVENING_HOUR
    day = now.date() + timedelta(days=1 if evening else 0)
    if chat.get("sent_for", "") < day.isoformat():
        lessons = lessons_on(day)
        # в каникулы не пишем каждый день «полный чилл», а без расписания вообще молчим
        if new and (lessons or lessons_on(day - timedelta(days=1)) or first_run):
            word = "Завтра" if evening else "Сегодня"
            big_emoji, text = day_message(day, lessons, word)
            emoji_id = send(chat_id, [big_emoji])[0]
            message_id = send(chat_id, [text])[0]
            chat["day_messages"].append({"date": day.isoformat(), "word": word, "id": message_id,
                                         "emoji": big_emoji, "emoji_id": emoji_id})
        chat["sent_for"] = day.isoformat()
    return len(changes)


def main(now=None):
    """Один запуск бота. Возвращает список ошибок, из-за которых запуск
    нужно считать неудачным (это ошибки владельца; про ошибки других
    подписчиков бот один раз пишет владельцу в Telegram)."""
    now = now or datetime.now(MSK)
    owner = os.environ["CHAT_ID"].strip()
    state = load_state()
    warnings, failures = [], []
    subscribers = load_subscribers(warnings)
    answer_start(state, subscribers, owner)

    groups, chats = state.setdefault("groups", {}), state.setdefault("chats", {})
    specs = sorted({s["group"] for s in subscribers})
    total_changes = 0
    for spec in specs:
        members = [s for s in subscribers if s["group"] == spec]
        owners_group = any(s["owner"] for s in members)
        info = groups.setdefault(spec, {})
        try:
            number, info["id"] = resolve_group(spec, info)
            old = info.get("lessons", [])
            new = parse(download(info["id"], number))
            if old and not new and any(when(x) > now for x in old):
                raise RuntimeError("сайт вернул пустое расписание, похоже на сбой")
        except Exception as error:
            print(f"Группа {spec}: {error}")
            if owners_group:
                failures.append(f"группа {spec}: {error}")
            elif isinstance(error, ConfigProblem):
                warnings.append(str(error))
            else:
                warnings.append(f"Не получилось скачать расписание группы {spec}: {error}")
            continue
        if not new and not old and not owners_group:
            warnings.append(f"У группы {spec} на сайте САФУ сейчас нет ни одной пары. "
                            "Проверь номер группы; если он верный, бот начнёт присылать "
                            "расписание, когда оно появится на сайте.")

        for sub in members:
            key = chat_key(sub["chat_id"])
            first_run = key not in chats
            chat = copy.deepcopy(chats.get(key, {}))
            try:
                total_changes += serve(sub, number, chat, old, new, now)
                chats[key] = chat
            except Exception as error:
                print(f"Подписчик {key}: {error}")
                if sub["owner"]:
                    failures.append(f"отправка владельцу: {error}")
                else:
                    warnings.append(f"Не получилось отправить расписание для «{sub['name']}»: {error}")
                continue
            if first_run and not sub["owner"]:
                try_telegram("sendMessage", chat_id=owner, parse_mode="HTML",
                             text=subgroups_hint(sub, number, new, chat["subgroups"]))
        info["lessons"] = new

    # Тех, кого убрали из списка, и их группы больше не храним
    active = {chat_key(s["chat_id"]) for s in subscribers}
    state["chats"] = {key: chat for key, chat in chats.items() if key in active}
    state["groups"] = {spec: info for spec, info in groups.items() if spec in specs}
    for text in warnings:
        warn_owner(state, owner, text)

    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    print(f"Готово: подписчиков {len(subscribers)}, групп {len(specs)}, изменений {total_changes}"
          + (f", предупреждений {len(warnings)}" if warnings else ""))
    return failures


if __name__ == "__main__":
    for name in ("BOT_TOKEN", "CHAT_ID"):
        if not os.environ.get(name):
            sys.exit(f"Не задана переменная {name}")
    problems = main()
    if problems:
        sys.exit("Ошибки: " + "; ".join(problems))
