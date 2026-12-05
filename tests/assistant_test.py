#!/usr/bin/env python3

"""
Tests for examples/assistant.py: its tools, its reminders and how it talks
to the model, with a fake model and no network.

Run with: python3 tests/assistant_test.py
"""

import os
import sys
import json
import types
import tempfile

from zoneinfo import ZoneInfo
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "examples"))

import fakekyrka  # noqa: E402
import fakeopus  # noqa: E402

sys.modules["libkyrka"] = fakekyrka.Module(fakekyrka.Network())

import agent  # noqa: E402
import assistant  # noqa: E402
import pygospel  # noqa: E402

pygospel.opuslib = fakeopus
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()

agent.log = lambda text: None
assistant.log = lambda text: None

CONFIG = """\
vigil 1
instance device07
mode gospel
spi 07
kek %s
cathedral 203.0.113.7:4469
cathedral_id 5eb2411f
cathedral_flock 493abf95a07e0c00
cathedral_secret %s
cathedral_cosk %s
""" % ("11" * 32, "22" * 32, "33" * 64)

TZ    = ZoneInfo("Europe/Stockholm")
NOW   = int(datetime(2026, 12, 5, 12, 0, tzinfo=TZ).timestamp())
BOB   = 0x02
ALICE = 0x03
MUM   = 0x05

failures = []
checks = 0


def check(what, got, want):
    global checks

    checks += 1

    if got != want:
        failures.append("%s: got %r, want %r" % (what, got, want))


def ok(what, condition):
    global checks

    checks += 1

    if not condition:
        failures.append("%s: not true" % what)


def text(words):
    return ("text", words)


def use(name, args, id="t1"):
    return ("tool", id, name, args if isinstance(args, str)
        else json.dumps(args))


class Model:
    """
    An OpenAI compatible server that answers each request with the next of
    the replies it was given, streamed the way vLLM streams them.
    """

    def __init__(self, *replies):
        self.replies = list(replies)
        self.asked = []

    def stream(self, body):
        self.asked.append(json.loads(json.dumps(body)))
        tools = 0

        for part in self.replies.pop(0):
            if part[0] == "text":
                for word in part[1].split(" "):
                    yield {"choices": [{"delta": {"content": word + " "}}]}
                continue

            _, id, name, args = part
            yield {"choices": [{"delta": {"tool_calls": [{"index": tools,
                "id": id, "type": "function", "function": {"name": name}}]}}]}
            yield {"choices": [{"delta": {"tool_calls": [{"index": tools,
                "function": {"arguments": args[:3]}}]}}]}
            yield {"choices": [{"delta": {"tool_calls": [{"index": tools,
                "function": {"arguments": args[3:]}}]}}]}
            tools += 1

        yield {"choices": [{"delta": {}, "finish_reason":
            "tool_calls" if tools else "stop"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 10,
            "completion_tokens": 5}}


def opts(**kwargs):
    fields = dict(nickname="home", owners={BOB: "bob", ALICE: "alice"},
        contacts={MUM: "mum"}, tz=TZ, model="qwen", think=False,
        api="http://model.invalid/v1", api_key=None, remind=[30],
        morning=None, forget=1800, db=":memory:", hear=None, speak=None,
        transcribe=None, liturgy=None, signal_all=False)
    fields.update(kwargs)

    return types.SimpleNamespace(**fields)


def home(*replies, **kwargs):
    fakekyrka.install(pygospel, fakekyrka.Network())
    os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()

    model = Model(*replies)
    chat = assistant.AssistantChat(CONFIG, opts(**kwargs),
        assistant.Store(":memory:"), model)
    chat.model = model
    chat.sent = []
    chat.into = []
    chat.clock.now = lambda: chat.now
    chat.now = NOW
    chat.send = lambda target, words, ref=None, topic=None: \
        sent(chat, target, words)
    chat.reply = lambda target, words, to, ref=None, topic=None: \
        sent(chat, target, words)
    chat.typing = lambda on, peer=None: None

    brain = chat.brain
    brain.think = lambda conv, messages: (brain.turn(conv, conv.peer,
        messages, conv.running.text), brain.wake(None))

    return chat


def sent(chat, target, words):
    """What went out, by device, and which topic it went into."""

    if isinstance(target, pygospel.Topic):
        chat.sent.append((target.peer, words))
        chat.into.append(target.name)
    else:
        chat.sent.append((target, words))
        chat.into.append(None)


def say(chat, words, peer=BOB, topic=None):
    chat.on_message(pygospel.Message(words, peer=peer, topic=topic))


def tool(chat, name, args, speaker=BOB):
    actions = []
    out = getattr(chat.desk, "do_" + name)(speaker, args, actions)

    return out, actions


def reminders(chat):
    return [(r["peer"], r["at"], r["via"]) for r in chat.store.rows(
        "select * from reminders where sent is null order by at, peer")]


def at(*fields):
    return int(datetime(*fields, tzinfo=TZ).timestamp())


def test_shared_booking_reminds_both_and_tells_the_other():
    chat = home()
    out, actions = tool(chat, "add_event", {"title": "Dentist",
        "start": "2026-12-06T15:00", "location": "Storgatan 3",
        "share_with": ["alice"]})

    check("its time, written out", out["when"], "Sun 6 Dec 15:00")
    check("shared with her", out["shared_with"], ["alice"])
    check("both reminded half an hour before", reminders(chat),
        [(BOB, at(2026, 12, 6, 14, 30), "text"),
        (ALICE, at(2026, 12, 6, 14, 30), "text")])
    check("both see it in their calendar", actions, [
        ("post", BOB, "Calendar", "bob booked: Dentist, Sun 6 Dec 15:00, "
        "at Storgatan 3"),
        ("post", ALICE, "Calendar", "bob booked: Dentist, Sun 6 Dec 15:00, "
        "at Storgatan 3")])
    chat.close()


def test_moving_a_booking_moves_its_reminders():
    chat = home()
    out, _ = tool(chat, "add_event", {"title": "Dinner",
        "start": "2026-12-06T19:00", "share_with": ["alice"]})
    _, actions = tool(chat, "update_event", {"id": out["id"],
        "start": "2026-12-07T19:00", "remind_minutes": [60]})

    check("the old reminders are gone", reminders(chat),
        [(BOB, at(2026, 12, 7, 18, 0), "text"),
        (ALICE, at(2026, 12, 7, 18, 0), "text")])
    check("both see it moved, once each", actions, [
        ("post", BOB, "Calendar", "bob changed: Dinner, Mon 7 Dec 19:00"),
        ("post", ALICE, "Calendar", "bob changed: Dinner, Mon 7 Dec 19:00")])
    chat.close()


def test_a_guest_leaves_a_booking_the_owner_keeps():
    chat = home()
    out, _ = tool(chat, "add_event", {"title": "Dinner",
        "start": "2026-12-06T19:00", "share_with": ["alice"]})
    gone, actions = tool(chat, "delete_event", {"id": out["id"]},
        speaker=ALICE)

    check("she left", gone["left"], out["id"])
    check("it is still his", len(tool(chat, "find_events", {})[0]), 1)
    check("she sees it no more", tool(chat, "find_events", {},
        speaker=ALICE)[0], [])
    check("only his reminder is left", reminders(chat),
        [(BOB, at(2026, 12, 6, 18, 30), "text")])
    check("he hears of it", [a[1] for a in actions], [ALICE, BOB])
    chat.close()


def test_private_notes_stay_private():
    chat = home()
    tool(chat, "add_note", {"text": "gift idea: a kite"})
    tool(chat, "add_note", {"text": "milk, eggs", "shared": True})

    check("he sees both", [n["text"] for n in tool(chat, "find_notes",
        {})[0]], ["milk, eggs", "gift idea: a kite"])
    check("she sees the shared one", [n["text"] for n in tool(chat,
        "find_notes", {}, speaker=ALICE)[0]], ["milk, eggs"])

    try:
        tool(chat, "delete_note", {"id": 1}, speaker=ALICE)
        ok("she cannot throw his away", False)
    except assistant.Refused:
        ok("she cannot throw his away", True)

    chat.close()


def test_a_reminder_goes_to_a_contact_and_says_who_from():
    chat = home()
    out, _ = tool(chat, "add_reminder", {"text": "call the plumber",
        "at": "2026-12-05T12:10", "to": ["mum", "me"]})

    check("one each", [r["to"] for r in out["reminders"]], ["mum", "bob"])

    chat.due()
    check("nothing yet", chat.sent, [])

    chat.now = at(2026, 12, 5, 12, 10)
    chat.due()
    check("both told, her by name of who set it", sorted(zip(chat.sent,
        chat.into), key=str), [((BOB, "Reminder: call the plumber"),
        "Reminders"), ((MUM, "Reminder: call the plumber (from bob)"),
        None)])

    chat.due()
    check("once only", len(chat.sent), 2)
    chat.close()


def test_a_repeating_reminder_comes_back():
    chat = home()
    tool(chat, "add_reminder", {"text": "pills", "at": "2026-12-05T21:00",
        "repeat": "daily"})

    chat.now = at(2026, 12, 5, 21, 0)
    chat.due()
    check("sent", chat.sent, [(BOB, "Reminder: pills")])
    check("and set for tomorrow", reminders(chat),
        [(BOB, at(2026, 12, 6, 21, 0), "text")])
    chat.close()


def test_a_late_reminder_says_so():
    chat = home()
    tool(chat, "add_reminder", {"text": "bins", "at": "2026-12-05T13:00"})

    chat.now = at(2026, 12, 5, 15, 0)
    chat.due()
    check("late, and why", chat.sent, [(BOB, "Reminder: bins (due Sat 5 "
        "Dec 13:00, I was not running)")])
    chat.close()


def test_a_booking_reminder_is_of_the_booking_as_it_is():
    chat = home()
    out, _ = tool(chat, "add_event", {"title": "Dentist",
        "start": "2026-12-05T15:00"})
    tool(chat, "update_event", {"id": out["id"], "title": "Dentist, Alice"})

    chat.now = at(2026, 12, 5, 14, 30)
    chat.due()
    check("the new title", chat.sent, [(BOB, "Reminder: Dentist, Alice, "
        "Sat 5 Dec 15:00 in 30 minutes")])
    chat.close()


def test_a_call_reminder_without_voice_is_a_text():
    chat = home()
    out, _ = tool(chat, "add_reminder", {"text": "leave now", "via": "call"})

    check("it says calls are not set up", "note" in out, True)
    chat.due()
    check("a text", chat.sent, [(BOB, "Reminder: leave now")])
    check("no call", chat.calls, [])
    chat.close()


def test_a_call_reminder_with_voice_also_calls():
    chat = home(hear="hear", speak="speak")
    tool(chat, "add_reminder", {"text": "leave now", "via": "call",
        "to": ["alice"]})
    chat.due()

    check("the text says a call comes", chat.sent, [(ALICE,
        "Reminder: leave now (from bob) (calling you about it)")])
    check("a call waits", chat.calls, [(ALICE,
        "Reminder: leave now (from bob)")])
    chat.calls = []
    chat.close()


def test_a_turn_runs_the_tools_and_answers():
    chat = home([text("Noting."), use("add_note", {"text": "buy milk"})],
        [text("Kept: buy milk.")])
    say(chat, "note buy milk")

    check("only the answer goes back, and the note to his notes",
        list(zip(chat.sent, chat.into)), [((BOB, "Kept: buy milk."), None),
        ((BOB, "bob noted: buy milk"), "Notes")])
    check("the note is kept", chat.store.row("select text from notes")[0],
        "buy milk")

    second = chat.model.asked[1]["messages"]
    check("the system prompt leads", second[0]["role"], "system")
    ok("the first message says when and who",
        second[1]["content"].startswith("[Sat 2026-12-05 12:00, bob (02), "
        "chat; coming days Sun 2026-12-06, Mon 2026-12-07,"))
    check("the call went back whole", second[2]["tool_calls"][0]["function"],
        {"name": "add_note", "arguments": '{"text": "buy milk"}'})
    check("then its result", (second[3]["role"], second[3]["tool_call_id"]),
        ("tool", "t1"))
    ok("which is not an error", not second[3]["content"].startswith("error"))
    check("the history holds the whole turn",
        len(chat.convs[BOB].history), 4)
    chat.close()


def test_bad_tool_input_goes_back_as_an_error():
    chat = home([use("add_note", '{"text": "x')], [text("Sorry.")])
    say(chat, "note something")

    result = chat.model.asked[1]["messages"][-1]["content"]
    ok("it is an error", result.startswith("error: "))
    ok("saying the input was invalid", "INVALID_JSON" in result)
    check("nothing kept", chat.store.rows("select * from notes"), [])

    chat = home([use("add_note", {"words": "x"})], [text("Sorry.")])
    say(chat, "note something")
    ok("a field it does not have is too", "INVALID_JSON" in
        chat.model.asked[1]["messages"][-1]["content"])
    chat.close()


def test_two_tool_calls_in_one_reply():
    chat = home([use("add_note", {"text": "a"}, "t1"),
        use("add_note", {"text": "b"}, "t2")], [text("Both kept.")])
    say(chat, "note a and b")

    check("both kept", [r[0] for r in chat.store.rows(
        "select text from notes order by id")], ["a", "b"])
    check("both answered", [m.get("tool_call_id") for m in
        chat.model.asked[1]["messages"][-2:]], ["t1", "t2"])
    chat.close()


def test_a_server_that_fails_is_told():
    chat = home()

    def down(body):
        raise assistant.Trouble("cannot reach the model server")
        yield

    chat.model.stream = down
    say(chat, "hello")

    check("they hear why", chat.sent, [(BOB,
        "(cannot reach the model server)")])
    check("and the turn is over", chat.convs[BOB].busy, False)
    chat.close()


def test_a_conversation_is_forgotten_after_a_while():
    chat = home([text("Hi.")], [text("Hi again.")])
    say(chat, "hello")
    chat.convs[BOB].last -= 3600
    say(chat, "hello")

    check("the second turn starts over, with only the system prompt before",
        [m["role"] for m in chat.model.asked[1]["messages"]],
        ["system", "user"])
    chat.close()


def test_strangers_and_contacts_are_not_answered():
    chat = home()
    say(chat, "what is booked", peer=MUM)
    say(chat, "what is booked", peer=0x09)

    check("nobody asked the model", chat.model.asked, [])
    check("nothing said", chat.sent, [])
    chat.close()


def test_commands_need_no_model():
    chat = home()
    tool(chat, "add_event", {"title": "Dentist", "start": "2026-12-06T15:00",
        "share_with": ["alice"]})
    say(chat, "/agenda", peer=ALICE)
    say(chat, "/reminders")

    check("nobody asked the model", chat.model.asked, [])
    check("her agenda shows whose it is", chat.sent[0], (ALICE,
        "Sun 6 Dec\n  15:00 Dentist (bob, alice)"))
    ok("his reminders", chat.sent[1][1].startswith("#1 Sun 6 Dec 14:30, "
        "booking: Dentist to bob by text"))
    chat.close()


def test_the_request():
    chat = home([text("Hi.")])
    say(chat, "hello")
    body = chat.model.asked[0]

    check("the model", body["model"], "qwen")
    check("streamed", body["stream"], True)
    check("no thinking first", body["chat_template_kwargs"],
        {"enable_thinking": False})
    check("every tool is a function", set(t["type"] for t in body["tools"]),
        {"function"})
    ok("no time in the system prompt, so its prefix stays cached",
        "2026" not in body["messages"][0]["content"])
    ok("it is a personal assistant", "I am your personal assistant" in
        body["messages"][0]["content"])
    ok("and not the chat app", "Vigil" not in body["messages"][0]["content"])
    chat.close()

    chat = home([text("Hi.")], think=True)
    say(chat, "hello")
    check("thinking when asked", chat.model.asked[0]["chat_template_kwargs"],
        {"enable_thinking": True})
    chat.close()


def test_people_are_found_by_name_or_device():
    chat = home()
    desk = chat.desk

    check("names and ids", desk.who(["Alice", "05", "me"], BOB),
        [ALICE, MUM, BOB])
    check("me by default", desk.who(None, ALICE), [ALICE])

    try:
        desk.who(["carol"], BOB)
        ok("an unknown name is refused", False)
    except assistant.Refused:
        ok("an unknown name is refused", True)

    tool(chat, "add_contact", {"name": "Carol", "device": "0a"})
    check("until she is added", desk.who(["carol"], BOB), [0x0a])
    chat.close()


def test_the_partner_is_the_other_owner():
    chat = home()
    desk = chat.desk

    check("her husband", desk.who(["my husband"], ALICE), [BOB])
    check("his wife", desk.who(["Wife"], BOB), [ALICE])
    check("in swedish", desk.who(["min man"], ALICE), [BOB])

    try:
        desk.who(["my wife"], MUM)
        ok("a contact has no partner here", False)
    except assistant.Refused:
        ok("a contact has no partner here", True)

    chat.close()


def test_a_reminder_for_someone_else_never_lands_on_the_speaker():
    check("it has to say who it is for", assistant.invalid(
        assistant.SCHEMAS["add_reminder"], {"text": "x"}), "to is missing")

    chat = home([use("add_reminder", {"text": "call the bank",
        "at": "2026-12-05T17:00", "to": ["me"]})],
        [use("add_reminder", {"text": "call the bank",
        "at": "2026-12-05T17:00", "to": ["bob"]}, "t2")],
        [text("I'll remind Bob at 17:00.")])
    say(chat, "remind bob at five to call the bank", peer=ALICE)

    refused = chat.model.asked[1]["messages"][-1]["content"]
    ok("to her is refused", refused.startswith("error: "))
    ok("saying whom she named", "bob" in refused)
    check("it went to him", reminders(chat),
        [(BOB, at(2026, 12, 5, 17, 0), "text")])

    chat = home([use("add_reminder", {"text": "milk",
        "at": "2026-12-05T17:00", "to": ["me"]})], [text("Set.")])
    say(chat, "remind my husband to buy milk at 5", peer=ALICE)
    ok("so is to her when she says husband",
        chat.model.asked[1]["messages"][-1]["content"].startswith("error: "))
    check("nothing set", reminders(chat), [])

    chat = home([use("add_reminder", {"text": "call bob",
        "at": "2026-12-05T17:00", "to": ["me"]})], [text("Set.")])
    say(chat, "remind me to call bob at five", peer=ALICE)
    check("but remind me to call him is hers", reminders(chat),
        [(ALICE, at(2026, 12, 5, 17, 0), "text")])
    chat.close()


def test_the_shopping_list_is_shared():
    chat = home()
    out, actions = tool(chat, "add_shopping", {"items": ["2 l milk",
        "bread"]})

    check("on the list", out["list"], ["2 l milk", "bread"])
    check("both see it in shopping", actions, [
        ("post", BOB, "Shopping", "bob added 2 l milk, bread.\n"
        "Still to get:\n- 2 l milk\n- bread"),
        ("post", ALICE, "Shopping", "bob added 2 l milk, bread.\n"
        "Still to get:\n- 2 l milk\n- bread")])

    out, actions = tool(chat, "add_shopping", {"items": ["Bread", "eggs"]},
        speaker=ALICE)
    check("only once each", out["added"], ["eggs"])

    out, actions = tool(chat, "remove_shopping", {"items": ["milk",
        "cheese"]}, speaker=ALICE)
    check("found by part of it", out["removed"], ["2 l milk"])
    check("and what was not there", out["not_on_the_list"], ["cheese"])
    check("told", actions[0][3], "alice took off 2 l milk.\n"
        "Still to get:\n- bread\n- eggs")

    out, actions = tool(chat, "shopping_done", {"keep": ["eggs"]})
    check("done, but for the eggs", (out["bought"], out["list"]),
        (["bread"], ["eggs"]))
    check("said so", actions[1], ("post", ALICE, "Shopping",
        "bob did the shopping.\nStill to get:\n- eggs"))

    tool(chat, "shopping_done", {})
    check("all gone", tool(chat, "find_shopping", {})[0], [])

    say(chat, "/shopping", peer=ALICE)
    check("without the model", chat.sent, [(ALICE,
        "the shopping list is empty")])
    chat.close()


def test_topics_carry_what_changes():
    chat = home([use("add_shopping", {"items": ["milk"]})],
        [text("Milk is on the list.")])
    shopping = chat.topic(BOB, "Shopping")

    check("set up once", chat.topic(BOB, "shopping"), shopping)
    check("in his chat, green", (shopping.peer, shopping.color),
        (BOB, assistant.TOPICS["Shopping"]))

    say(chat, "milk", topic=shopping)
    ok("the model hears where it was written", "chat in their Shopping "
        "topic;" in chat.model.asked[0]["messages"][1]["content"])
    check("answered there, and her topic told, not his again",
        list(zip(chat.sent, chat.into)), [
        ((BOB, "Milk is on the list."), "Shopping"),
        ((ALICE, assistant.SPACER), "Shopping"),
        ((ALICE, "bob added milk.\nStill to get:\n- milk"), "Shopping")])

    chat.sent, chat.into = [], []
    tool(chat, "add_reminder", {"text": "bins", "at": "2026-12-05T12:00"})
    tool(chat, "add_reminder", {"text": "pills", "at": "2026-12-05T12:00"})
    chat.due()
    check("reminders go off in reminders, a line needs no space",
        chat.into, ["Reminders"] * 2)
    check("one topic of each", sorted(t.name for t in
        chat.peer(BOB).topics.values()), sorted(assistant.TOPICS))

    chat.sent, chat.into = [], []
    chat.opts.morning = (7, 0)
    tool(chat, "add_event", {"title": "Dentist", "start": "2026-12-05T15:00"})
    chat.morning()
    check("the day comes in the calendar", list(zip(chat.sent, chat.into)),
        [((BOB, assistant.SPACER), "Calendar"),
        ((BOB, "Good morning, today:\nSat 5 Dec\n  15:00 Dentist"),
        "Calendar")])
    chat.close()


def test_a_question_collects_its_answers():
    chat = home()
    out, actions = tool(chat, "ask_question", {"question": "Pizza on Friday?",
        "to": ["mum", "alice", "me"], "until": "2026-12-05T14:00"})
    words = ("bob asks: Pizza on Friday?\nAnswer by replying to this "
        "message, before Sat 5 Dec 14:00.")

    check("put to the others, not to himself", actions, [
        ("post", MUM, None, words), ("post", ALICE, None, words)])
    check("and said so", out, {"id": 1, "asked": ["mum", "alice"],
        "answers_until": "Sat 5 Dec 14:00"})

    say(chat, "yes please", peer=MUM)
    check("a contact's words are her answer", chat.sent, [(MUM,
        "Thanks, I am passing that on to bob.")])
    say(chat, "see you then", peer=MUM)
    check("only once", len(chat.sent), 1)
    check("he can see how far it got", tool(chat, "find_questions", {})[0], [
        {"id": 1, "question": "Pizza on Friday?", "asked": "Sat 5 Dec 12:00",
        "open_until": "Sat 5 Dec 14:00", "answers": {"mum": "yes please"},
        "no_answer_from": ["alice"]}])

    chat.sent, chat.into = [], []
    chat.on_message(pygospel.Message("no pineapple", peer=ALICE,
        quote=pygospel.Quote(chat.spi, pygospel.Message(words).hash)))
    check("an owner answers by replying to it, and he is told",
        list(zip(chat.sent, chat.into)), [
        ((ALICE, "Thanks, I am passing that on to bob."), None),
        ((BOB, assistant.SPACER), "Answers"),
        ((BOB, "Question: Pizza on Friday?\n\u2705 mum: yes please\n"
        "\u2705 alice: no pineapple"), "Answers")])
    check("nobody asked the model", chat.model.asked, [])

    chat.sent = []
    chat.now = at(2026, 12, 5, 15, 0)
    chat.due()
    say(chat, "or maybe not", peer=MUM)
    check("closed for good", chat.sent, [])

    for who in (["me"], ["bob"]):
        try:
            tool(chat, "ask_question", {"question": "Why?", "to": who})
            ok("not only himself", False)
        except assistant.Refused:
            ok("not only himself", True)

    chat.close()


def test_a_question_closes_when_its_time_is_up():
    chat = home()
    tool(chat, "ask_question", {"question": "Sunday lunch?",
        "to": ["mum", "alice", "09"], "until": "2026-12-05T14:00"})
    tool(chat, "ask_question", {"question": "And Monday?", "to": ["mum"]},
        speaker=ALICE)
    say(chat, "I can", peer=MUM)

    chat.sent, chat.into = [], []
    chat.now = at(2026, 12, 5, 13, 59)
    chat.due()
    check("not before", chat.sent, [])

    chat.now = at(2026, 12, 5, 14, 0)
    chat.due()
    chat.due()
    check("those who did not answer get a cross, once",
        list(zip(chat.sent, chat.into)), [
        ((BOB, assistant.SPACER), "Answers"),
        ((BOB, "Question: Sunday lunch?\n\u2705 mum: I can\n"
        "\u274c alice\n\u274c 09"), "Answers")])

    chat.sent, chat.into = [], []
    say(chat, "Monday too", peer=MUM)
    check("her next words answer the next question, a day to do it in",
        list(zip(chat.sent, chat.into))[1:], [
        ((ALICE, assistant.SPACER), "Answers"),
        ((ALICE, "Question: And Monday?\n\u2705 mum: Monday too"),
        "Answers")])
    chat.close()


def test_an_owner_answers_through_the_model():
    chat = home([text("Hi.")], [use("answer_question", {"id": 1,
        "answer": "yes"})], [text("I told bob.")], [text("Hi.")])
    say(chat, "hello", peer=ALICE)
    tool(chat, "ask_question", {"question": "Pizza on Friday?",
        "to": ["alice"]})

    chat.sent, chat.into = [], []
    say(chat, "tell bob yes to the pizza", peer=ALICE)
    ok("the model is told what waits for her", chat.model.asked[1][
        "messages"][0]["content"].endswith("Questions waiting for alice to "
        "answer:\n- #1 from bob: Pizza on Friday?"))
    check("she is answered and he gets hers",
        list(zip(chat.sent, chat.into)), [
        ((ALICE, "I told bob."), None),
        ((BOB, assistant.SPACER), "Answers"),
        ((BOB, "Question: Pizza on Friday?\n\u2705 alice: yes"),
        "Answers")])

    say(chat, "hello", peer=ALICE)
    check("and then nothing waits", chat.model.asked[3]["messages"][0][
        "content"], chat.brain.system["content"])

    try:
        tool(chat, "answer_question", {"id": 1, "answer": "no"},
            speaker=ALICE)
        ok("a closed question takes no answer", False)
    except assistant.Refused:
        ok("a closed question takes no answer", True)

    chat.close()


def test_preferences_are_kept_and_followed():
    chat = home([use("add_preference", {"text": "answer in Swedish"})],
        [text("Okej.")], [text("Hej.")], [text("Hi.")])
    say(chat, "from now on always answer in swedish")
    say(chat, "hello")

    system = chat.model.asked[2]["messages"][0]["content"]
    ok("his next request carries it", system.endswith("How bob wants things "
        "done, follow it:\n- answer in Swedish (#1)"))
    ok("after the part every request shares", system.startswith(
        chat.brain.system["content"]))

    say(chat, "hello", peer=ALICE)
    check("hers does not", chat.model.asked[3]["messages"][0]["content"],
        chat.brain.system["content"])

    chat.sent = []
    say(chat, "/prefs")
    check("listed", chat.sent, [(BOB, "#1 answer in Swedish")])

    try:
        tool(chat, "delete_preference", {"id": 1}, speaker=ALICE)
        ok("she cannot forget his", False)
    except assistant.Refused:
        ok("she cannot forget his", True)

    tool(chat, "add_preference", {"text": "24 hour times", "shared": True},
        speaker=ALICE)
    check("a shared one is his too", [p["text"] for p in tool(chat,
        "find_preferences", {})[0]], ["answer in Swedish", "24 hour times"])
    chat.close()


def test_a_message_sets_up_the_missing_topics():
    chat = home([text("Hi.")])
    chat.topic(BOB, "Notes")
    notes = chat.peer(BOB).topics.copy()
    say(chat, "hello")

    check("all of them, for him", sorted(t.name for t in
        chat.peer(BOB).topics.values()), sorted(assistant.TOPICS))
    ok("the one he had is kept", set(notes) <= set(chat.peer(BOB).topics))
    check("none for her yet", chat.peer(ALICE).topics, {})

    say(chat, "/help", peer=ALICE)
    check("a command does it too", len(chat.peer(ALICE).topics),
        len(assistant.TOPICS))

    say(chat, "hello", peer=MUM)
    check("never for a contact", chat.peer(MUM).topics, {})
    chat.close()


def test_a_claim_without_a_tool_is_sent_back():
    chat = home([text("I've added milk to the shopping list.")],
        [use("add_shopping", {"items": ["milk"]})],
        [text("Added milk to the shopping list.")])
    say(chat, "milk")

    check("asked again, told nothing was stored",
        chat.model.asked[1]["messages"][-1], {"role": "user",
        "content": assistant.UNDONE})
    check("now it is on the list", [r["item"] for r in
        chat.store.rows("select item from shopping")], ["milk"])
    check("and only the true answer is said", chat.sent[0],
        (BOB, "Added milk to the shopping list."))

    chat = home([text("Hello, how can I help?")])
    say(chat, "hello")
    check("an answer that claims nothing is asked once",
        len(chat.model.asked), 1)

    chat = home([use("add_note", {"text": "x"})], [text("Noted.")])
    say(chat, "note x")
    check("nor a claim after a tool ran", len(chat.model.asked), 2)

    chat = home([text("I added it.")], [text("I added it.")])
    say(chat, "milk")
    check("and it is sent back only once", len(chat.model.asked), 2)
    chat.close()


def test_clock():
    clock = assistant.Clock(TZ)
    friday = at(2026, 12, 4, 8, 0)

    check("weekdays skip the weekend", clock.text(clock.next(friday,
        "weekdays")), "Mon 7 Dec 08:00")
    check("a month on from the 31st", clock.text(clock.next(at(2027, 1, 31,
        9, 0), "monthly")), "Sun 28 Feb 09:00")
    check("daily keeps the wall clock over DST", clock.text(clock.next(
        at(2027, 3, 27, 9, 0), "daily")), "Sun 28 Mar 09:00")
    check("relative", clock.ago(NOW + 90 * 60, NOW), "in 1h30")

    try:
        clock.parse("tomorrow")
        ok("words are not a time", False)
    except assistant.Refused:
        ok("words are not a time", True)


class Line:
    def __init__(self):
        self.wrote = []
        self.gone = False

    def write(self, data, droppable=False):
        self.wrote.append(data)

    def flush(self):
        pass

    def close(self):
        pass


class Phone:
    def __init__(self):
        self.state = "online"
        self.peer = types.SimpleNamespace(id=ALICE)
        self.queued = 0
        self.hung_up = 0

    def send_audio(self, pcm):
        pass

    def clear_audio(self):
        pass

    def hangup(self):
        self.hung_up += 1


def test_a_reminder_call_says_it_and_hangs_up():
    chat = types.SimpleNamespace(working_sound=b"", spi=0x07)
    call = Phone()
    voice = assistant.Ringing(chat, call, None, "Reminder: leave now.",
        Line(), Line())

    voice.on_heard(b'{"ready": true}\n')
    voice.on_spoken(agent.VOICE_HEAD.pack(0, 0))
    voice.talking()
    call.state = "talking"

    check("it says the reminder", [json.loads(line)["text"]
        for line in voice.speak.wrote], ["Reminder: leave now."])

    voice.on_spoken(agent.VOICE_HEAD.pack(1, 0))
    voice.tick(100)
    voice.tick(100 + assistant.CALL_LINGER - 1)
    check("not straight away", call.hung_up, 0)

    voice.tick(100 + assistant.CALL_LINGER)
    check("then it hangs up", call.hung_up, 1)


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)]

    for name, fn in tests:
        start = len(failures)

        try:
            fn()
        except Exception as e:
            import traceback
            failures.append("%s raised %s: %s" % (name, type(e).__name__, e))
            traceback.print_exc()

        print("%-56s %s" % (name, "ok" if len(failures) == start else "FAIL"))

    print()
    print("%d checks, %d failures" % (checks, len(failures)))

    for fail in failures:
        print("  " + fail)

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
