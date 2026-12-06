"""Everything still open from the bot's memory, sent to Telegram as a few list messages (on request).

python -m agent.catalog            send
python -m agent.catalog --print    only print
"Still open" = the deadline has not passed; without a deadline, the event has not started yet
(or has no dates and was found recently). Sent and not-yet-sent items alike.
"""
import os
import sys
from datetime import datetime

from . import gitstate, store, tg
from .main import ALMATY, KZ_PLACES, blocked, is_stale, load_env_file

GROUPS = [
    ("💻 Хакатоны", {"hackathon"}),
    ("🚀 Стартапы и акселераторы", {"startup"}),
    ("🏁 Конкурсы и кейсы", {"contest", "case"}),
    ("🧑‍💼 Стажировки и программы", {"internship", "project", "volunteer", "social"}),
    ("🎤 Форумы и митапы", {"forum", "meetup", "other"}),
    ("🎁 Халява", {"freebie"}),
]
MIN_SCORE = 5


def still_open(e, today):
    if e.get("deadline"):
        return e["deadline"][:10] >= today
    d = e.get("start_date") or e.get("end_date")
    return not d or d[:10] >= today


def pick(events, today):
    return [e for e in events if e["sent_at"] != "dupe" and not blocked(e) and not is_stale(e, today)
            and (e["score"] >= MIN_SCORE or e["feedback"] == "up") and still_open(e, today)]


def where(e):
    city = (e.get("city") or "").lower()
    if any(p in city for p in KZ_PLACES):
        return "kz"
    if e.get("online") or not city or "онлайн" in city or "online" in city or "международ" in city:
        return "online"
    return "abroad"


def _order(e, today):
    dates = [e[k][:10] for k in ("deadline", "start_date", "end_date") if e.get(k) and e[k][:10] >= today]
    return (e["feedback"] != "up", dates[0] if dates else "9999", -e["score"])


def build(events, today_dt, limit=tg.LIMIT):
    """Returns [(html, numbered events)]: one Telegram message each, numbers run across messages."""
    today = today_dt.date().isoformat()
    items = pick(events, today)
    blocks = []  # (header or None, line, event)
    for title, kinds in GROUPS:
        group = [e for e in items if e["kind"] in kinds]
        if not group:
            continue
        subs = {"kz": [], "online": [], "abroad": []}
        for e in group:
            subs[where(e)].append(e)
        blocks.append((f"<b>{title}</b> · {len(group)}", None, None))
        for key, label in (("kz", "Казахстан, очно"), ("online", "Онлайн"), ("abroad", "Очно за рубежом")):
            if not subs[key]:
                continue
            blocks.append((f"<i>{label}</i>", None, None))
            blocks += [(None, None, e) for e in sorted(subs[key], key=lambda e: _order(e, today))]

    day = f"{today_dt.day} {tg.MONTHS[today_dt.month - 1]}"
    head = (f"📚 <b>Всё актуальное на {day}: {len(items)}</b>\n"
            "Куда ещё успеваешь: и то, что уже присылал, и то, что ждало в очереди. "
            "Внутри групп по ближайшему дедлайну. ⭐ с номером — сохранить и получать напоминания.")
    messages, parts, numbered, n = [], [head], [], 0
    for header, _, e in blocks:
        if e is None:
            line = "\n" + header if header.startswith("<b>") else header
        else:
            n += 1
            line = tg.short_line(n, e, today) + (" ⭐" if e["feedback"] == "up" else "")
        if len("\n".join(parts + [line])) > limit and numbered:
            carry = []  # headers at the end go with their items into the next message
            while parts and not parts[-1][:1].isdigit():
                carry.insert(0, parts.pop())
            messages.append(("\n".join(parts), numbered))
            parts, numbered = [c.lstrip("\n") for c in carry], []
        parts.append(line)
        if e is not None:
            numbered.append(e)
    if parts:
        messages.append(("\n".join(parts), numbered))
    return messages


def main():
    load_env_file()
    if "--print" not in sys.argv:
        gitstate.refresh()
    events = store.load("events.json", [])
    meta = store.load("meta.json", {})
    msgs = build(events, datetime.now(ALMATY))
    if "--print" in sys.argv:
        for text, nums in msgs:
            print(text, f"\n[{len(nums)} buttons]\n" + "-" * 40)
        return 0
    bot = tg.Bot(os.environ["TELEGRAM_BOT_TOKEN"])
    chat = os.environ.get("TELEGRAM_CHAT_ID") or meta.get("chat_id")
    first = 0
    for text, nums in msgs:
        buttons = tg.number_buttons(nums)
        for row in buttons:  # numbers continue across messages
            for b in row:
                b["text"] = f"⭐{int(b['text'].lstrip('⭐')) + first}"
        bot.send(int(chat), text, buttons or None, silent=first > 0)
        first += len(nums)
    print(f"sent {len(msgs)} messages, {first} items")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
