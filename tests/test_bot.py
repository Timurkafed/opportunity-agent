"""Tests without network: python -m pytest tests"""
import io
import json
import urllib.error
from datetime import datetime, timedelta

import pytest

from agent import collect, llm, main as m, store, tg


def ev(title, start="", city="Алматы", **kw):
    e = {"title": title, "kind": "meetup", "summary": "s", "city": city, "online": False, "start_date": start,
         "end_date": "", "deadline": "", "who": "", "prize": "", "flags": [], "is_freebie": False, "score": 8,
         "why": "", "link": "", "post_url": "https://t.me/x/1", "source": "@x", "sources": ["@x"],
         "id": title[:10], "first_seen": store.now().isoformat(), "sent_at": None, "reminded_at": None,
         "feedback": None}
    e.update(kw)
    return e


# ---------------------------------------------------------------- dedup
@pytest.mark.parametrize("a,b", [
    ("IT-беш от Servercore в Алматы", "Servercore’s Flagship IT-Besh in Almaty"),
    ("IT-беш от Servercore в Алматы", "Servercore-дың флагмандық IT-беші Алматыда"),
    ("Almaty Hub Pizza Pitch", "Pizza Pitch: Посещение питч-конкурса"),
    ("KBTU Open Programming Contest 2026", "KBTU OPEN FALL 2026 — бағдарламалау жарысы"),
    ("Встреча «ГЕН ЕДИНОРОГА: Почему одни компании растут в 100 раз»",
     "Almaty Hub | Почему одни компании растут в 100 раз, а другие топчутся"),
])
def test_same_event_glues_repeats(a, b):
    assert m.same_event(ev(a, "2026-11-26"), ev(b, "2026-11-26"))


@pytest.mark.parametrize("a,b", [
    ("Pizza Pitch Almaty", "Pizza Pitch New Year. New Unicorns!"),  # other date
    ("Astana Hub Demo Day", "Astana Hub Hackathon"),                  # same hub, other event
    ("Хакатон по искусственному интеллекту в медицине", "Конференция: искусственный интеллект для бизнеса"),
])
def test_same_event_keeps_different_events(a, b):
    assert not m.same_event(ev(a, "2026-11-19"), ev(b, "2026-12-22" if "Year" in b else "2026-11-19"))


def test_same_event_needs_same_city():
    assert not m.same_event(ev("Servercore IT-беш", "2026-11-26", city="Астана"),
                            ev("Флагманский митап Servercore", "2026-11-26", city="Алматы"))


def test_dedupe_queue_marks_later_repeat_and_keeps_sources():
    first = ev("IT-беш от Servercore в Алматы", "2026-11-26", sources=["@a"])
    second = ev("Флагманский IT-беш от Servercore", "2026-11-26", sources=["@b"], deadline="2026-11-25")
    other = ev("Almaty Java Community", "2026-11-26")
    events = [first, second, other]
    assert m.dedupe_queue(events) == 1
    assert second["sent_at"] == "dupe" and other["sent_at"] is None
    assert first["sources"] == ["@a", "@b"] and first["deadline"] == "2026-11-25"


def test_merge_cleans_dates():
    events = []
    op = {k: v for k, v in ev("X", "25.11.2026").items()}
    op["deadline"] = "2026-11-30T23:59"
    m.merge(events, [op])
    assert events[0]["start_date"] == "" and events[0]["deadline"] == "2026-11-30"


# ---------------------------------------------------------------- reminders
def test_reminder_not_right_after_first_show():
    today = datetime(2026, 11, 20, 9, 0, tzinfo=m.ALMATY)
    just_sent = ev("A", deadline="2026-11-22", sent_at=store.now().isoformat())
    old_sent = ev("B", deadline="2026-11-22", sent_at=(store.now() - timedelta(days=2)).isoformat(), tier="top")
    unrated = ev("E", deadline="2026-11-22", sent_at=(store.now() - timedelta(days=2)).isoformat())
    disliked = ev("C", deadline="2026-11-22", sent_at=(store.now() - timedelta(days=2)).isoformat(), feedback="down")
    far = ev("D", deadline="2026-12-22", sent_at=(store.now() - timedelta(days=2)).isoformat())
    picked = m.pick_reminders([just_sent, old_sent, unrated, disliked, far], today)
    assert [e["title"] for e in picked] == ["B"]


def test_recent_run_guard():
    assert m.recent_run({"last_run": (store.now() - timedelta(hours=1)).isoformat()})
    assert m.recent_run({"last_run": (store.now() - timedelta(hours=9)).isoformat()}) is None
    assert m.recent_run({}) is None


# ---------------------------------------------------------------- telegram updates
class FakeBot:
    def __init__(self, pages=(), fail_on=()):
        self.pages = list(pages)
        self.sent = []
        self.calls = []
        self.fail_on = set(fail_on)

    def updates(self, offset):
        return self.pages.pop(0) if self.pages else []

    def call(self, method, **params):
        self.calls.append(method)

    def send(self, chat, text, buttons=None, silent=False):
        n = len(self.sent)
        self.sent.append(text)
        if n in self.fail_on:
            raise RuntimeError("telegram said no")


def cb(uid, data, chat=1, with_msg=True):
    q = {"id": str(uid), "data": data}
    if with_msg:
        q["message"] = {"chat": {"id": chat}, "message_id": uid}
    return {"update_id": uid, "callback_query": q}


def test_updates_read_all_pages_and_survive_odd_updates():
    events = [ev("A", id="a1"), ev("B", id="b1")]
    page1 = [cb(i, "noop") for i in range(99)] + [cb(99, "up:a1")]
    page2 = [cb(100, "down:b1"), cb(101, "up:gone"), cb(102, "up:a1", with_msg=False), {"update_id": 103}]
    meta = {"chat_id": 1, "tg_offset": 0}
    m.process_updates(FakeBot([page1, page2]), meta, events)
    assert events[0]["feedback"] == "up" and events[1]["feedback"] == "down"
    assert meta["tg_offset"] == 104


def test_href_quotes_are_escaped():
    e = ev("A", link='https://x.kz/?a="b"')
    assert 'href="https://x.kz/?a=&quot;b&quot;"' in tg.item_text(e)


# ---------------------------------------------------------------- gemini failover
def http_error(code, body=""):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(body.encode()))


def ok_answer(obj):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}, "finishReason": "STOP"}]}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(llm, "PAUSE", 0)


def gem_with(script, models=("m-a", "m-b", "m-c"), budget=300):
    g = llm.Gemini("k", budget=budget, models=list(models))
    log = []

    def post(model, body, timeout):
        log.append(model)
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step
    g._post = post
    return g, log


def test_gemini_drops_missing_model_and_daily_quota():
    g, log = gem_with([http_error(404), http_error(429, '"quotaId": "GenerateRequestsPerDayPerProjectPerModel"'),
                       ok_answer({"x": 1})])
    assert g.ask("s", "u", {}) == {"x": 1}
    assert log == ["m-a", "m-b", "m-c"] and g.models == ["m-c"]


def test_gemini_overloaded_goes_to_the_end_and_minute_limit_waits_once():
    g, log = gem_with([http_error(503), http_error(429, '"retryDelay": "7s"'), ok_answer({"ok": True})])
    assert g.ask("s", "u", {}) == {"ok": True}
    assert log == ["m-a", "m-b", "m-b"] and g.models == ["m-b", "m-c", "m-a"]


def test_gemini_timeout_moves_on_without_retrying_same_model():
    g, log = gem_with([TimeoutError("read timed out"), ok_answer({})])
    g.ask("s", "u", {})
    assert log == ["m-a", "m-b"]


def test_gemini_thinking_config_rejected_retries_without_it():
    g, log = gem_with([http_error(400, "thinking not supported"), ok_answer({})], models=("gemini-2.5-flash",))
    g.ask("s", "u", {})
    assert log == ["gemini-2.5-flash", "gemini-2.5-flash"] and g.models == ["gemini-2.5-flash"]


def test_gemini_budget_stops_work(monkeypatch):
    g, log = gem_with([], budget=10)
    with pytest.raises(llm.OutOfTime):
        g.ask("s", "u", {})
    assert log == []


def item(i, text="x" * 100):
    return {"uid": f"tg:x/{i}", "source": "@x", "url": f"https://t.me/x/{i}", "date": "", "text": text, "links": []}


def test_extract_splits_truncated_batch_and_returns_unprocessed():
    items = [item(i) for i in range(4)]
    truncated = {"candidates": [{"content": {"parts": [{"text": "{\"items\": ["}]}, "finishReason": "MAX_TOKENS"}]}
    g, log = gem_with([truncated, ok_answer({"items": []}), http_error(404), http_error(404), http_error(404)])
    found, failed = llm.extract(g, items, "crit", [], "2026-11-20")
    assert found == [] and [it["uid"] for it in failed] == ["tg:x/2", "tg:x/3"]


# ---------------------------------------------------------------- whole run with fakes
@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STATE_DIR", str(tmp_path))
    store.save("seen.json", {"tg:old/1": store.now().isoformat()})
    return tmp_path


def fake_found(title, kind="hackathon", is_freebie=False, score=9, uid="tg:x/1"):
    op = ev(title, "2026-11-28", kind=kind, is_freebie=is_freebie, score=score)
    op.update({"src": 0, "uid": uid})
    return op


class FixedTime(datetime):
    hour_ = 9

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 11, 21, cls.hour_, 7, tzinfo=tz)


def run_with_fakes(monkeypatch, found, bot, hour=9, top=(0,), hot=()):
    FixedTime.hour_ = hour
    monkeypatch.setattr(m, "datetime", FixedTime)
    monkeypatch.setattr(m.collect, "collect_all", lambda *a, **k: ([item(1)], {"@x": 1}, {"@y": "HTTP 404"}))
    monkeypatch.setattr(m.llm, "Gemini", lambda key: type("G", (), {"calls": 1})())
    monkeypatch.setattr(m.llm, "extract", lambda *a: (found, []))

    def fake_rerank(g, c, *a):
        tops = [(i, f"hook {i}", i in hot) for i in top if i < len(c)]
        return set(), tops, [i for i in range(len(c)) if i not in top]
    monkeypatch.setattr(m.llm, "rerank", fake_rerank)
    monkeypatch.setattr(m.tg, "Bot", lambda token: bot)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    meta = {"chat_id": 1}
    m.run(meta, dry=False, no_send=False)
    return meta


class ListBot(FakeBot):
    def send(self, chat, text, buttons=None, silent=False):
        self.sent.append((text, buttons))


def test_morning_digest_is_one_message_with_sections_and_numbers(tmp_state, monkeypatch):
    bot = ListBot()
    found = [fake_found("Decentrathon", kind="hackathon", score=10),
             fake_found("IT Talks Almaty", kind="meetup", score=9),
             fake_found("Бесплатный курс Figma", kind="freebie", is_freebie=True, score=8),
             fake_found("SOUL CAMP AI", kind="contest", score=8)]
    found[3]["flags"] = ["women_only"]
    meta = run_with_fakes(monkeypatch, found, bot)
    assert len(bot.sent) == 1
    text, buttons = bot.sent[0]
    assert text.index("Стоит подать") < text.index("Decentrathon") < text.index("Можно глянуть") \
        < text.index("IT Talks") < text.index("девушек") < text.index("SOUL CAMP") < text.index("Халява")
    assert "hook 0" in text
    assert [b["text"] for row in buttons for b in row] == ["⭐1", "⭐2", "⭐3", "⭐4"]
    events = store.load("events.json", [])
    assert all(e["sent_at"] for e in events) and meta["last_run"]
    assert [e["title"] for e in events if e.get("tier") == "top"] == ["Decentrathon"]
    assert meta["sources"]["@y"]["errors_in_row"] == 1


def test_evening_sends_only_hot_and_is_silent_otherwise(tmp_state, monkeypatch):
    bot = ListBot()
    run_with_fakes(monkeypatch, [fake_found("Decentrathon"), fake_found("Junction Almaty")], bot, hour=18)
    assert bot.sent == []
    assert all(not e["sent_at"] for e in store.load("events.json", []))  # waits for the morning

    bot = ListBot()
    run_with_fakes(monkeypatch, [fake_found("Astana Hub Grant Battle", score=10)], bot, hour=18, top=(0,), hot=(0,))
    assert len(bot.sent) == 1 and "Вечером" in bot.sent[0][0] and "Astana Hub Grant Battle" in bot.sent[0][0]


def test_number_press_marks_only_that_number():
    events = [ev("A", id="a1"), ev("B", id="b1"), ev("C", id="c1")]
    kb = m.tg.number_buttons(events)
    msg = {"chat": {"id": 1}, "message_id": 7, "reply_markup": {"inline_keyboard": kb}}
    ups = [{"update_id": 1, "callback_query": {"id": "q1", "data": "up:b1", "message": msg}},
           {"update_id": 2, "callback_query": {"id": "q2", "data": "up:c1", "message": msg}}]
    bot = FakeBot([ups])
    edits = []
    bot.call = lambda method, **p: edits.append(p) if method == "editMessageReplyMarkup" else None
    m.process_updates(bot, {"chat_id": 1}, events)
    assert [e["feedback"] for e in events] == [None, "up", "up"]
    assert [b["text"] for b in edits[-1]["reply_markup"]["inline_keyboard"][0]] == ["⭐1", "✅2", "✅3"]


def test_long_digest_is_cut_to_telegram_limit():
    today = datetime(2026, 11, 21, 9, 7, tzinfo=m.ALMATY)
    more = [ev("Очень длинное название события " * 3 + str(i), "2026-11-25", id=str(i)) for i in range(60)]
    text, numbered = m.tg.digest_message(today, [], more, [], [], [], 0)
    assert len(text) <= m.tg.LIMIT and len(numbered) < 60 and "В очереди ещё" in text


def test_blocked_and_foreign_caps():
    assert m.blocked(ev("CodeWarriors India 2026 - National Hackathon"))
    assert m.blocked(ev("Розыгрыш 100 USDT от Fasset"))
    assert m.blocked(ev("X", flags=["country_only"]))
    assert not m.blocked(ev("BCC-HUB × MNU FinTech Hackathon"))
    devpost = [ev(f"Hack {c}", city="Online", source="Devpost", sources=["Devpost"]) for c in "abcd"]
    local = ev("Pizza Pitch", city="Алматы")
    online_kz = ev("Онлайн-хакатон lé.codes48", city="Онлайн", source="@uppertunity", sources=["@uppertunity"])
    assert not m.is_foreign(local) and not m.is_foreign(online_kz) and m.is_foreign(devpost[0])
    assert m.is_foreign(ev("Tourism Hackathon", city="Ташкент", source="@startupchoyxona", sources=["@startupchoyxona"]))
    capped = m.cap_foreign(devpost + [local, online_kz], 1)
    assert [e["title"] for e in capped] == ["Hack a", "Pizza Pitch", "Онлайн-хакатон lé.codes48"]


def test_watch_shows_starred_within_a_week_nearest_first():
    today = datetime(2026, 11, 22, 9, 7, tzinfo=m.ALMATY)
    a = ev("A", deadline="2026-11-28", feedback="up")
    b = ev("B", "2026-11-24", feedback="up")
    far = ev("C", deadline="2026-12-20", feedback="up")
    not_starred = ev("D", deadline="2026-11-23")
    assert [e["title"] for e in m.pick_watch([a, b, far, not_starred], today)] == ["B", "A"]
    text, _ = m.tg.digest_message(today, [], [], [], [], [], 0, watch=[b, a])
    assert "⭐ <b>Отмеченное</b>" in text and text.index(">B<") < text.index(">A<")


def test_feed_page_lists_live_events_with_filters():
    from agent import feed
    today = datetime(2026, 11, 22, 9, 7, tzinfo=m.ALMATY)
    events = [ev("Decentrathon", "2026-11-28", deadline="2026-11-25", kind="hackathon"),
              ev("Старое", "2026-11-01", deadline="2026-11-01"),
              ev("Повтор", "2026-11-28", sent_at="dupe"),
              ev("Отмеченное <b>", "2026-12-20", feedback="up")]
    page = feed.build(events, today, m.blocked, m.is_stale)
    assert page.count("<article") == 2 and "Старое" not in page and "Повтор" not in page
    assert page.index("Отмеченное &lt;b&gt;") < page.index("Decentrathon")   # starred first, escaped
    assert 'data-place="almaty"' in page and "подать до 25 ноя (3 дн.)" in page


def test_catalog_lists_only_still_open_and_splits_cleanly():
    from agent import catalog
    today = datetime(2026, 12, 6, 14, 0, tzinfo=m.ALMATY)
    events = [ev(f"Хакатон номер {i} " + "очень длинное название " * 4, "2026-12-20", kind="hackathon",
                 city="Алматы" if i % 2 else "Онлайн", id=f"h{i}") for i in range(40)]
    events += [ev("Прошёл дедлайн", "2026-12-20", deadline="2026-12-01", id="old"),
               ev("Уже началось", "2026-12-01", id="started"),
               ev("Повтор", "2026-12-20", sent_at="dupe", id="dup")]
    msgs = catalog.build(events, today, limit=1500)
    numbered = [e for _, nums in msgs for e in nums]
    assert len(numbered) == 40 and len(msgs) > 1
    text = "\n".join(t for t, _ in msgs)
    assert "Прошёл дедлайн" not in text and "Уже началось" not in text and "Повтор" not in text
    for t, _ in msgs:
        assert len(t) <= 1500
        last = t.rstrip().splitlines()[-1]
        assert last[:1].isdigit(), f"message ends with a header: {last}"


def test_stars_raise_priority_and_only_cloud_reads_them(monkeypatch):
    s = m.llm.feedback_summary([ev("XCELERATE", kind="hackathon", feedback="up")])
    assert "не значит «не нравится»" in s.lower() and "XCELERATE (hackathon, Алматы)" in s
    assert "не значит «не нравится»" in m.llm.feedback_summary([]).lower()
    monkeypatch.setenv("OPP_RUNNER", "pc")
    assert not m.reads_votes()
    monkeypatch.setenv("OPP_RUNNER", "cloud")
    assert m.reads_votes()
