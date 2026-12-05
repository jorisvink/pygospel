#!/usr/bin/env python3

"""
A household assistant as a gospel peer: notes, a shared calendar,
reminders and a shopping list, by chat, by voice message and by phone.

    $ PYTHONPATH=build/host/libkyrka/obj/python \
        python3 examples/assistant.py -c gospel.conf -n home \
        --person 02=bob --person 03=alice --tz Europe/Stockholm

Each --person is a device that may talk to it, under the name it goes by.
--contact adds a device that only receives, so a reminder can go to it but
nothing it says is taken as a request. Both can also be added from the chat,
"add mum as 05".

What changes is posted in topics of each person's chat with it: Calendar,
Notes, Reminders, which is where reminders go off, and Shopping, the list
the people share. A message written in a topic is answered there.

A person can have it put a question to others, "ask mum and alice if Sunday
works, they have two hours". Each of them gets the question and answers it
by writing back, which is the one thing a --contact says that is listened
to. Once all of them have answered, or the time is up, what they said is
posted in the Answers topic of whoever asked.

There is no agent process per conversation. The model is asked directly
from a worker thread, with the notes, the calendar and the
reminders as tools on a SQLite database, and the answer streams back onto the
loop the tunnels run on. A one-line request is one or two short requests to
the API, and the commands under /help never reach the model at all.

Reminders fire from the same loop, by text or by calling the device and
speaking them when --hear and --speak are given, see examples/agent.py for
those. A device in --person can also call the assistant and talk to it, or
send it voice messages with --transcribe.

The model is anything that speaks the OpenAI chat completions API with
tool calls, --api says where. vLLM needs --enable-auto-tool-choice and a
--tool-call-parser for that. The model's own thinking is off unless --think
is given, a request like these is answered sooner without it.
"""

import os
import sys
import json
import time
import re
import queue
import shlex
import sqlite3
import argparse
import threading
import traceback
import urllib.error
import urllib.request
import concurrent.futures

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent as base  # noqa: E402
import pygospel  # noqa: E402

from agent import log, chunk, CHUNK  # noqa: E402

TIMEOUT       = 120
MAX_TOKENS    = 8000
TOOL_ROUNDS   = 8
HISTORY_MAX   = 80
FORGET        = 30
DUE_EVERY     = 5
LATE          = 600
CALL_LINGER   = 15
REMIND        = (30,)
WINDOW_DAYS   = 14
ANSWER_WITHIN = 86400
REPEATS       = ("daily", "weekdays", "weekly", "monthly")
VIAS          = ("text", "call")
DEFAULT_GROUP = 0x0001
CALENDAR      = "Calendar"
NOTES         = "Notes"
REMINDERS     = "Reminders"
SHOPPING      = "Shopping"
ANSWERS       = "Answers"
ANSWERED      = "\u2705"
UNANSWERED    = "\u274c"
OWNED         = ("my ", "min ", "mitt ")
SPACER        = "\u2800"
ME            = ("me", "myself", "i", "jag", "mig", "mej")
SELF          = re.compile(r"\b(me|myself|mig|mej|us|oss|ourselves)\b")
CLAIM         = re.compile(r"\b(added|booked|set|noted|saved|kept|removed|"
    r"deleted|cancel+ed|shared|scheduled|updated|changed|moved|cleared|"
    r"took off|taken off|lagt till|lade till|bokat|bokade|ställt in|"
    r"sparat|tagit bort|tog bort|antecknat|ändrat|flyttat|delat)\b", re.I)
UNDONE = ("[No tool ran for that, so nothing was stored or changed. "
    "If it asked for a change, call the tool for it now. If you were only "
    "telling what was done before, answer again without claiming anything "
    "new.]")

TOPICS = {CALENDAR: 0x3b82f6, NOTES: 0xeab308, REMINDERS: 0xef4444,
    SHOPPING: 0x22c55e, ANSWERS: 0xa855f7}

PARTNER = ("husband", "wife", "partner", "spouse", "man", "make", "maken",
    "fru", "frun", "sambo", "sambon")

HELP = """\
  <anything>        ask in your own words: notes, bookings, reminders
  /agenda [days]    what is booked, today and onwards, 7 days by default
  /notes [words]    your notes and the shared ones, or those with words
  /reminders        what is set to go off, for you or by you
  /shopping         what is on the shopping list
  /prefs            how you asked me to do things, kept for good
  /contacts         who reminders and bookings can go to
  /new              forget this conversation, keep everything stored
  /status           model, and whether it is thinking"""

SYSTEM = """\
You are the personal assistant of %(owners)s, and %(nick)s is the name \
your device shows. They reach you through a private chat app on their \
phones, by typing, by voice message or by calling you. You keep their \
notes, their calendar and their reminders. When someone asks who or what \
you are, say "I am your personal assistant" and what you can do for them. \
The chat app is not you, never call yourself by its name.

The tools are your only memory. Look things up rather than guessing, and \
never say you did something that no tool did. Every message starts with \
[local time with the year, who is speaking (their device), how they \
reached you, and the dates of the coming days]. Times \
you give the tools are local, written YYYY-MM-DDTHH:MM, in %(tz)s; work out \
"tomorrow at three" or "in twenty minutes" from the time on the message.

People are named by their name in the contacts or by a device in hex, and \
"me" is whoever is speaking.%(partners)s Notes are private to whoever wrote \
them unless shared. A booking is seen by its owner and whoever it is shared \
with. When someone books something for "us" or "we", share it with the \
other owner.

Reminders can go to anyone in the contacts, as a text or as a phone call \
that speaks them. A reminder is for whoever it names, who is often not the \
speaker: "remind Sam to call the bank" goes to Sam, only "remind me" goes \
to me. Always say who it is for. To call someone with something right \
now, set a reminder by call without a time.

The owners share one shopping list of what they need to buy. Add to it, \
take things off as they are bought, and when someone says the shopping is \
done, empty it with shopping_done, keeping what they say they did not get.

To find out something from other people, put it to them with \
ask_question: each of them gets the question and answers it themselves, \
and what they said is posted for the speaker once all of them have \
answered or the time they were given is up, a day unless the speaker says \
otherwise. Do not wait for the answers or make them up. When the speaker \
is the one answering a question listed below as waiting for them, pass \
their answer on with answer_question.

Each owner's chat with you has the topics Calendar, Notes, Reminders, \
Shopping and Answers, where what changes is posted for them. A message \
written in one of them is most likely about what the topic is for.

Answer briefly in plain text without markdown, in the language you were \
spoken to in. When you booked, changed or set something, say what with the \
day and time written out, like Sat 6 Dec 15:00. When you list several \
things, such as bookings, notes, reminders or the shopping list, put each \
on a line of its own starting with "- ", bookings in time order under a \
line for each day:
Sat 6 Dec
- 15:00 Dentist, Storgatan 3
- 19:00 Dinner with mum
Never run a list together in a sentence. On a phone call, speak lists as \
short sentences instead.

People can tell you how they want things done, such as the language, how \
short to be or how to write times. Keep that with add_preference when it \
is meant for good, and it is given to you below from then on. Follow what \
they asked over anything above about how to answer. When something \
that matters is unclear, such as the day or who it is for, ask one short \
question instead of guessing. Repeat notes word for word when asked for \
them."""

SCHEMA = """
create table if not exists people (
    id integer primary key,
    name text not null,
    owner integer not null default 0
);
create table if not exists notes (
    id integer primary key,
    author integer not null,
    shared integer not null default 0,
    text text not null,
    created integer not null
);
create table if not exists events (
    id integer primary key,
    owner integer not null,
    title text not null,
    start integer not null,
    ends integer,
    location text,
    details text,
    remind text not null,
    via text not null,
    created integer not null
);
create table if not exists attendees (
    event integer not null references events(id) on delete cascade,
    peer integer not null,
    primary key (event, peer)
);
create table if not exists reminders (
    id integer primary key,
    event integer references events(id) on delete cascade,
    author integer not null,
    peer integer not null,
    at integer not null,
    text text not null default '',
    via text not null,
    repeat text,
    sent integer
);
create index if not exists reminders_due on reminders (sent, at);
create table if not exists shopping (
    id integer primary key,
    item text not null,
    author integer not null,
    added integer not null
);
create table if not exists preferences (
    id integer primary key,
    author integer not null,
    shared integer not null default 0,
    text text not null,
    created integer not null
);
create table if not exists questions (
    id integer primary key,
    author integer not null,
    text text not null,
    hash text not null,
    asked integer not null,
    expires integer not null,
    closed integer
);
create table if not exists answers (
    question integer not null references questions(id) on delete cascade,
    peer integer not null,
    text text,
    at integer,
    primary key (question, peer)
);
create table if not exists kv (key text primary key, value text);
"""


def prop(kind, text, **extra):
    spec = {"type": kind, "description": text}
    spec.update(extra)

    return spec


def tool(name, text, props, required=()):
    return {"type": "function", "function": {"name": name,
        "description": text, "parameters": {"type": "object",
        "properties": props, "required": list(required)}}}


WHEN   = "local time, YYYY-MM-DDTHH:MM"
PEOPLE = prop("array", "names from the contacts, device ids in hex, or me",
    items={"type": "string"})
ITEMS = prop("array", "things to buy, each in their words, with an "
    "amount only when they said one", items={"type": "string"})

TOOLS = [
    tool("add_note", "Keep a note for whoever is speaking.", {
        "text": prop("string", "the note, in their own words"),
        "shared": prop("boolean", "visible to every owner, for 'us' notes"),
    }, ["text"]),
    tool("find_notes", "The speaker's notes and the shared ones, newest "
        "first, optionally only those containing some words.", {
        "query": prop("string", "words the note must contain"),
        "limit": prop("integer", "how many at most, 20 if left out"),
    }),
    tool("delete_note", "Throw a note away.", {
        "id": prop("integer", "the note"),
    }, ["id"]),
    tool("add_event", "Book something in the calendar. The owners get "
        "reminded before it starts, by default %s minutes before." %
        " and ".join(str(n) for n in REMIND), {
        "title": prop("string", "what it is"),
        "start": prop("string", WHEN),
        "end": prop("string", WHEN + ", if they gave one"),
        "location": prop("string", "where"),
        "details": prop("string", "anything else worth keeping"),
        "share_with": PEOPLE,
        "remind_minutes": prop("array", "minutes before the start to remind "
            "at, an empty list for no reminder", items={"type": "integer"}),
        "remind_via": prop("string", "how to remind", enum=list(VIAS)),
    }, ["title", "start"]),
    tool("find_events", "Bookings the speaker can see, between two times, "
        "by default from now on for %d days." % WINDOW_DAYS, {
        "start": prop("string", WHEN),
        "end": prop("string", WHEN),
        "query": prop("string", "words in the title, place or details"),
    }),
    tool("update_event", "Change a booking. Everyone it is shared with is "
        "told what changed.", {
        "id": prop("integer", "the booking"),
        "title": prop("string", "what it is"),
        "start": prop("string", WHEN),
        "end": prop("string", WHEN),
        "location": prop("string", "where"),
        "details": prop("string", "anything else worth keeping"),
        "remind_minutes": prop("array", "minutes before the start to remind "
            "at", items={"type": "integer"}),
        "remind_via": prop("string", "how to remind", enum=list(VIAS)),
    }, ["id"]),
    tool("delete_event", "Cancel a booking, for everyone when the speaker "
        "owns it, otherwise only take the speaker off it.", {
        "id": prop("integer", "the booking"),
    }, ["id"]),
    tool("share_event", "Share a booking with more people. They get a "
        "message about it and its reminders.", {
        "id": prop("integer", "the booking"),
        "with": PEOPLE,
        "message": prop("string", "a line to send along"),
    }, ["id", "with"]),
    tool("add_reminder", "Remind people of something at a time, once or "
        "repeating, by text or by phone call.", {
        "text": prop("string", "what to remind them of, as it will be told "
            "to them"),
        "at": prop("string", WHEN + ", right now if left out"),
        "to": prop("array", "who it is for, by name or device in hex, me "
            "only when the speaker wants it themselves",
            items={"type": "string"}),
        "via": prop("string", "text unless they ask for a call",
            enum=list(VIAS)),
        "repeat": prop("string", "how it repeats", enum=list(REPEATS)),
    }, ["text", "to"]),
    tool("find_reminders", "Reminders still to go off that are for the "
        "speaker or that the speaker set.", {}),
    tool("cancel_reminder", "Cancel a reminder, a repeating one included.", {
        "id": prop("integer", "the reminder"),
    }, ["id"]),
    tool("send_message", "Send a text to people right now, from the "
        "speaker.", {
        "to": PEOPLE,
        "text": prop("string", "the message"),
    }, ["to", "text"]),
    tool("ask_question", "Put a question to other people and collect what "
        "they answer. The answers are posted for the speaker once everyone "
        "has answered or the time is up.", {
        "question": prop("string", "the question, as it will be put to "
            "them"),
        "to": PEOPLE,
        "until": prop("string", WHEN + ", when to stop waiting for answers, "
            "a day from now if left out"),
    }, ["question", "to"]),
    tool("find_questions", "The questions the speaker asked, the latest "
        "first, with who has answered so far and what.", {}),
    tool("answer_question", "Pass on the speaker's answer to a question "
        "that is waiting for them.", {
        "id": prop("integer", "the question"),
        "answer": prop("string", "their answer, in their own words"),
    }, ["id", "answer"]),
    tool("add_shopping", "Put things on the shared shopping list.", {
        "items": ITEMS,
    }, ["items"]),
    tool("find_shopping", "What is on the shopping list.", {}),
    tool("remove_shopping", "Take things off the shopping list, bought or "
        "no longer needed.", {
        "items": ITEMS,
    }, ["items"]),
    tool("shopping_done", "The shopping is done: empty the list, but for "
        "what they did not get.", {
        "keep": ITEMS,
    }),
    tool("add_preference", "Keep, for good, how the speaker wants you to "
        "do things, followed in every answer from now on.", {
        "text": prop("string", "the preference, as an instruction to you"),
        "shared": prop("boolean", "for every owner, when they say it is "
            "for all of them"),
    }, ["text"]),
    tool("find_preferences", "The preferences kept for the speaker.", {}),
    tool("delete_preference", "Forget a preference.", {
        "id": prop("integer", "the preference"),
    }, ["id"]),
    tool("find_contacts", "Everyone reminders and bookings can go to.", {}),
    tool("add_contact", "Add someone reminders can go to, by the device "
        "id they have in the flock.", {
        "name": prop("string", "what they are called"),
        "device": prop("string", "their device id, 01 to fe, in hex"),
    }, ["name", "device"]),
]

SCHEMAS = {spec["function"]["name"]: spec["function"]["parameters"]
    for spec in TOOLS}


class Refused(Exception):
    """A tool call that cannot be done, and why, for the model to read."""


class Turn(list):
    """
    What one request has to send out, as ("post", peer, topic, text), with
    the words of the request itself.
    """

    def __init__(self, words=""):
        super().__init__()
        self.words = words


def fits(spec, value):
    kind = spec.get("type")

    if kind == "string":
        ok = isinstance(value, str)
    elif kind == "integer":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif kind == "boolean":
        ok = isinstance(value, bool)
    elif kind == "array":
        ok = isinstance(value, list) and all(fits(spec["items"], item)
            for item in value)
    else:
        ok = False

    return ok and ("enum" not in spec or value in spec["enum"])


def invalid(schema, args):
    """What is wrong with a tool's input, None when nothing is."""

    if not isinstance(args, dict):
        return "the input is not an object"

    for name in schema["required"]:
        if name not in args:
            return "%s is missing" % name

    for name, value in args.items():
        spec = schema["properties"].get(name)

        if spec is None:
            return "%s is not one of its fields" % name

        if not fits(spec, value):
            return "%s is not a valid %s" % (name, spec["type"])

    return None


def local_zone():
    """The zone this machine runs in, by name so DST keeps working."""

    name = os.environ.get("TZ", "").lstrip(":")

    if not name:
        link = os.path.realpath("/etc/localtime")
        name = link.partition("zoneinfo/")[2]

    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def parse_person(text):
    id, eq, name = text.partition("=")

    try:
        number = int(id, 16)
    except ValueError:
        number = 0

    if not eq or not name.strip() or not 1 <= number <= 0xfe:
        raise argparse.ArgumentTypeError("say 02=name, not %s" % text)

    return number, name.strip()


def parse_clock(text):
    try:
        hour, minute = (int(x) for x in text.split(":"))
    except ValueError:
        raise argparse.ArgumentTypeError("say 07:30, not %s" % text)

    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise argparse.ArgumentTypeError("say 07:30, not %s" % text)

    return hour, minute


class Clock:
    """Local time as people say it, and epoch seconds as the store keeps it."""

    def __init__(self, tz):
        self.tz = tz

    def now(self):
        return int(time.time())

    def local(self, epoch):
        return datetime.fromtimestamp(epoch, self.tz)

    def parse(self, text, what="time"):
        try:
            when = datetime.fromisoformat(text.strip())
        except ValueError:
            raise Refused("%s %r is not YYYY-MM-DDTHH:MM" % (what, text))

        if when.tzinfo is None:
            when = when.replace(tzinfo=self.tz)

        return int(when.timestamp())

    def day(self, epoch):
        when = self.local(epoch)

        return "%s %d %s" % (when.strftime("%a"), when.day,
            when.strftime("%b"))

    def hm(self, epoch):
        return self.local(epoch).strftime("%H:%M")

    def text(self, epoch):
        return "%s %s" % (self.day(epoch), self.hm(epoch))

    def full(self, epoch):
        return self.local(epoch).strftime("%a %Y-%m-%d %H:%M")

    def week(self, epoch):
        """
        The dates of the days ahead, since a model is better at reading
        which date Friday is than at working it out.
        """

        return ", ".join(self.local(self.midnight(epoch, n) + 43200).strftime(
            "%a %Y-%m-%d") for n in range(1, 8))

    def stamp(self, epoch):
        return self.local(epoch).strftime("%Y-%m-%dT%H:%M")

    def date(self, epoch):
        return self.local(epoch).strftime("%Y-%m-%d")

    def midnight(self, epoch, days=0):
        when = self.local(epoch).replace(hour=0, minute=0, second=0,
            microsecond=0)

        return int((when + timedelta(days=days)).timestamp())

    def next(self, epoch, repeat):
        """The next time a repeating reminder goes off, by the wall clock."""

        when = self.local(epoch)

        if repeat == "daily":
            when += timedelta(days=1)
        elif repeat == "weekly":
            when += timedelta(days=7)
        elif repeat == "weekdays":
            when += timedelta(days=1)

            while when.weekday() >= 5:
                when += timedelta(days=1)
        else:
            month = when.month % 12 + 1
            year = when.year + (when.month == 12)
            day = when.day

            while True:
                try:
                    when = when.replace(year=year, month=month, day=day)
                    break
                except ValueError:
                    day -= 1

        return int(when.timestamp())

    def ago(self, epoch, now):
        minutes = round((epoch - now) / 60)

        if minutes <= 0:
            return "now"

        if minutes < 60:
            return "in %d minute%s" % (minutes, "" if minutes == 1 else "s")

        hours, minutes = divmod(minutes, 60)

        if minutes == 0:
            return "in %d hour%s" % (hours, "" if hours == 1 else "s")

        return "in %dh%02d" % (hours, minutes)


class Store:
    """
    Everything kept between runs, in one SQLite file. The worker threads and
    the loop share one connection, so every use of it holds the lock.
    """

    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)

            if not os.path.exists(path):
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))

        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma foreign_keys = on")
        self.db.executescript(SCHEMA)

    def rows(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def row(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def write(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args).lastrowid

    def get(self, key):
        found = self.row("select value from kv where key = ?", (key,))

        return found["value"] if found is not None else None

    def put(self, key, value):
        self.write("insert or replace into kv (key, value) values (?, ?)",
            (key, value))

    def person(self, id, name, owner):
        with self.lock, self.db:
            self.db.execute("insert into people (id, name, owner) "
                "values (?, ?, ?) on conflict (id) do update set "
                "name = excluded.name, owner = excluded.owner",
                (id, name, int(owner)))

    def name(self, id):
        found = self.row("select name from people where id = ?", (id,))

        return found["name"] if found is not None else "%02x" % id

    def attendees(self, event):
        return [r["peer"] for r in self.rows("select peer from attendees "
            "where event = ? order by peer", (event,))]

    def event(self, id):
        return self.row("select * from events where id = ?", (id,))

    def sees(self, event, who):
        return event["owner"] == who or who in self.attendees(event["id"])

    def schedule(self, event_id, now):
        """
        The reminders of a booking, made again from what it says now, so a
        booking that moved does not remind anyone of its old time.
        """

        with self.lock, self.db:
            event = self.db.execute("select * from events where id = ?",
                (event_id,)).fetchone()
            self.db.execute("delete from reminders where event = ? and "
                "sent is null", (event_id,))

            if event is None:
                return

            peers = [event["owner"]] + self.attendees(event_id)

            for minutes in json.loads(event["remind"]):
                at = event["start"] - minutes * 60

                if at <= now:
                    continue

                for peer in peers:
                    self.db.execute("insert into reminders (event, author, "
                        "peer, at, via) values (?, ?, ?, ?, ?)", (event_id,
                        event["owner"], peer, at, event["via"]))


class Desk:
    """
    The tools the model works with, run in a worker thread. What has to
    reach the chat, a message to somebody, comes back as actions for the
    loop to carry out, since the chat is not ours to touch from here.
    """

    def __init__(self, store, clock, opts):
        self.store = store
        self.clock = clock
        self.opts = opts

    def run(self, block, speaker, actions):
        schema = SCHEMAS.get(block.name)
        args = block.input

        if schema is None:
            return self.result(block, "there is no tool %s" % block.name,
                True)

        problem = invalid(schema, args)

        if problem is not None:
            return self.result(block, json.dumps({"INVALID_JSON":
                json.dumps(args), "problem": problem}), True)

        try:
            out = getattr(self, "do_" + block.name)(speaker, args, actions)
        except Refused as e:
            return self.result(block, str(e), True)

        log("%02x: %s %s" % (speaker, block.name, json.dumps(args,
            ensure_ascii=False)))

        return self.result(block, json.dumps(out, ensure_ascii=False))

    def result(self, block, text, error=False):
        out = {"type": "tool_result", "tool_use_id": block.id,
            "content": text}

        if error:
            out["is_error"] = True

        return out

    #
    # People.
    #

    def partner(self, speaker):
        """The other owner, when there are two of them and one is speaking."""

        owners = list(self.opts.owners)

        if speaker not in owners or len(owners) != 2:
            return None

        return owners[1] if owners[0] == speaker else owners[0]

    def who(self, names, speaker):
        """Device ids for the names a person used, the speaker by default."""

        out = []

        for name in names or ["me"]:
            key = name.strip().lower()

            for owned in OWNED:
                key = key.removeprefix(owned)

            if key in ME:
                id = speaker
            elif key in PARTNER:
                id = self.partner(speaker)

                if id is None:
                    raise Refused("say who %s is by name" % name)
            else:
                found = self.store.row("select id from people where "
                    "lower(name) = ?", (key,))

                if found is not None:
                    id = found["id"]
                else:
                    try:
                        id = int(key.removeprefix("0x"), 16)
                    except ValueError:
                        raise Refused("nobody called %s in the contacts, "
                            "add_contact needs their device id" % name)

            if not 1 <= id <= 0xfe:
                raise Refused("%s is not a device id, those run 01 to fe"
                    % name)

            if id not in out:
                out.append(id)

        return out

    def names(self, ids):
        return [self.store.name(id) for id in ids]

    def post(self, actions, peers, topic, text):
        """
        Text for some people, in their topic when they are owners and in
        their chat when they are not.
        """

        for peer in dict.fromkeys(peers):
            actions.append(("post", peer, topic, text))

    def named(self, words, speaker):
        """The people other than the speaker that a request names."""

        words = words.lower()
        out = []

        for r in self.store.rows("select id, name from people"):
            if r["id"] != speaker and re.search(r"\b%s\b" % re.escape(
                r["name"].lower()), words):
                out.append(r["id"])

        partner = self.partner(speaker)

        if partner is not None and partner not in out and any(re.search(
            r"\b%s\b" % word, words) for word in PARTNER):
            out.append(partner)

        return out

    #
    # Notes.
    #

    def do_add_note(self, speaker, args, actions):
        shared = args.get("shared", False)
        id = self.store.write("insert into notes (author, shared, text, "
            "created) values (?, ?, ?, ?)", (speaker, int(shared),
            args["text"], self.clock.now()))

        self.post(actions, list(self.opts.owners) if shared else [speaker],
            NOTES, "%s noted%s: %s" % (self.store.name(speaker),
            ", for everyone" if shared else "", args["text"]))

        return {"id": id, "kept": True, "shared": shared}

    def do_find_notes(self, speaker, args, actions):
        limit = max(1, min(args.get("limit", 20), 100))
        query = "%%%s%%" % args.get("query", "")
        rows = self.store.rows("select * from notes where (author = ? or "
            "shared = 1) and text like ? order by created desc, id desc "
            "limit ?",
            (speaker, query, limit))

        return [{"id": r["id"], "text": r["text"],
            "by": self.store.name(r["author"]), "shared": bool(r["shared"]),
            "written": self.clock.text(r["created"])} for r in rows]

    def do_delete_note(self, speaker, args, actions):
        note = self.store.row("select * from notes where id = ?",
            (args["id"],))

        if note is None or not (note["author"] == speaker or note["shared"]):
            raise Refused("there is no note %d of theirs" % args["id"])

        self.store.write("delete from notes where id = ?", (args["id"],))
        self.post(actions, list(self.opts.owners) if note["shared"] else
            [speaker], NOTES, "%s threw away: %s" % (self.store.name(speaker),
            note["text"]))

        return {"deleted": args["id"], "text": note["text"]}

    #
    # The calendar.
    #

    def summary(self, event):
        line = "%s, %s" % (event["title"], self.clock.text(event["start"]))

        if event["ends"]:
            line += "-%s" % self.clock.hm(event["ends"])

        if event["location"]:
            line += ", at %s" % event["location"]

        return line

    def describe(self, event):
        out = {"id": event["id"], "title": event["title"],
            "start": self.clock.stamp(event["start"]),
            "when": self.clock.text(event["start"]),
            "owner": self.store.name(event["owner"]),
            "shared_with": self.names(self.store.attendees(event["id"])),
            "remind_minutes": json.loads(event["remind"]),
            "remind_via": event["via"]}

        for name in ("location", "details"):
            if event[name]:
                out[name] = event[name]

        if event["ends"]:
            out["end"] = self.clock.stamp(event["ends"])

        return out

    def times(self, args, start=None, end=None):
        if "start" in args:
            start = self.clock.parse(args["start"], "start")

        if "end" in args:
            end = self.clock.parse(args["end"], "end")

        if end is not None and end <= start:
            raise Refused("it ends before it starts")

        return start, end

    def reminds(self, args, minutes=None, via=None):
        minutes = args.get("remind_minutes", minutes)

        if minutes is None:
            minutes = list(self.opts.remind)

        if any(n < 0 or n > 60 * 24 * 31 for n in minutes):
            raise Refused("reminders go from 0 minutes to a month before")

        return json.dumps(sorted(set(minutes), reverse=True)), \
            args.get("remind_via", via or "text")

    def visible(self, id, speaker):
        event = self.store.event(id)

        if event is None or not self.store.sees(event, speaker):
            raise Refused("there is no booking %d they can see" % id)

        return event

    def do_add_event(self, speaker, args, actions):
        start, end = self.times(args)
        remind, via = self.reminds(args)
        guests = [id for id in self.who(args.get("share_with"), speaker)
            if id != speaker] if args.get("share_with") else []

        with self.store.lock, self.store.db:
            id = self.store.db.execute("insert into events (owner, title, "
                "start, ends, location, details, remind, via, created) "
                "values (?, ?, ?, ?, ?, ?, ?, ?, ?)", (speaker, args["title"],
                start, end, args.get("location"), args.get("details"),
                remind, via, self.clock.now())).lastrowid

            for guest in guests:
                self.store.db.execute("insert into attendees (event, peer) "
                    "values (?, ?)", (id, guest))

        self.store.schedule(id, self.clock.now())

        event = self.store.event(id)
        self.post(actions, [speaker] + guests, CALENDAR, "%s booked: %s" % (
            self.store.name(speaker), self.summary(event)))

        return self.describe(event)

    def do_find_events(self, speaker, args, actions):
        now = self.clock.now()
        start, end = self.times(args, now, None)

        if end is None:
            end = start + WINDOW_DAYS * 86400

        query = "%%%s%%" % args.get("query", "")
        rows = self.store.rows("select distinct e.* from events e left join "
            "attendees a on a.event = e.id where (e.owner = ? or a.peer = ?) "
            "and coalesce(e.ends, e.start) >= ? and e.start < ? and "
            "(e.title like ? or coalesce(e.location, '') like ? or "
            "coalesce(e.details, '') like ?) order by e.start limit 50",
            (speaker, speaker, start, end, query, query, query))

        return [self.describe(r) for r in rows]

    def do_update_event(self, speaker, args, actions):
        event = self.visible(args["id"], speaker)
        start, end = self.times(args, event["start"], event["ends"])
        remind, via = self.reminds(args, json.loads(event["remind"]),
            event["via"])

        self.store.write("update events set title = ?, start = ?, ends = ?, "
            "location = ?, details = ?, remind = ?, via = ? where id = ?",
            (args.get("title", event["title"]), start, end,
            args.get("location", event["location"]),
            args.get("details", event["details"]), remind, via, event["id"]))
        self.store.schedule(event["id"], self.clock.now())

        event = self.store.event(event["id"])
        self.post(actions, [speaker, event["owner"]] +
            self.store.attendees(event["id"]), CALENDAR, "%s changed: %s" % (
            self.store.name(speaker), self.summary(event)))

        return self.describe(event)

    def do_delete_event(self, speaker, args, actions):
        event = self.visible(args["id"], speaker)
        others = self.store.attendees(event["id"])

        if event["owner"] != speaker:
            self.store.write("delete from attendees where event = ? and "
                "peer = ?", (event["id"], speaker))
            self.store.write("delete from reminders where event = ? and "
                "peer = ? and sent is null", (event["id"], speaker))
            self.post(actions, [speaker, event["owner"]], CALENDAR,
                "%s will not be at %s" % (self.store.name(speaker),
                self.summary(event)))

            return {"left": event["id"], "title": event["title"]}

        self.store.write("delete from events where id = ?", (event["id"],))
        self.post(actions, [speaker] + others, CALENDAR, "%s cancelled: %s" % (
            self.store.name(speaker), self.summary(event)))

        return {"cancelled": event["id"], "title": event["title"]}

    def do_share_event(self, speaker, args, actions):
        event = self.visible(args["id"], speaker)
        have = set([event["owner"]] + self.store.attendees(event["id"]))
        new = [id for id in self.who(args["with"], speaker) if id not in have]

        for peer in new:
            self.store.write("insert into attendees (event, peer) values "
                "(?, ?)", (event["id"], peer))

        self.store.schedule(event["id"], self.clock.now())

        if not new:
            return self.describe(event)

        text = "%s shared with %s: %s" % (self.store.name(speaker),
            ", ".join(self.names(new)), self.summary(event))

        if args.get("message"):
            text += "\n%s" % args["message"]

        self.post(actions, [speaker] + new, CALENDAR, text)

        return self.describe(self.store.event(event["id"]))

    #
    # Reminders and messages.
    #

    def do_add_reminder(self, speaker, args, actions):
        now = self.clock.now()
        at = self.clock.parse(args["at"], "at") if "at" in args else now
        via = args.get("via", "text")
        peers = self.who(args.get("to"), speaker)
        words = getattr(actions, "words", "")
        others = self.named(words, speaker)

        if peers == [speaker] and others and not SELF.search(words.lower()):
            raise Refused("the request names %s and not the speaker, so it "
                "is likely for them: put them in to, or ask who it is for"
                % " and ".join(self.names(others)))

        if at < now - 60:
            raise Refused("%s has already been" % self.clock.text(at))

        made = []

        for peer in peers:
            id = self.store.write("insert into reminders (author, peer, at, "
                "text, via, repeat) values (?, ?, ?, ?, ?, ?)", (speaker,
                peer, max(at, now), args["text"], via, args.get("repeat")))
            made.append({"id": id, "to": self.store.name(peer)})

        out = {"reminders": made, "when": self.clock.text(max(at, now)),
            "via": via}

        if args.get("repeat"):
            out["repeat"] = args["repeat"]

        if via == "call" and not self.opts.hear:
            out["note"] = "calls are not set up here, it goes as a text"

        return out

    def do_find_reminders(self, speaker, args, actions):
        rows = self.store.rows("select r.*, e.title from reminders r left "
            "join events e on e.id = r.event where r.sent is null and "
            "(r.peer = ? or r.author = ?) order by r.at limit 40",
            (speaker, speaker))

        return [{"id": r["id"], "text": r["text"] or "booking: %s" %
            r["title"], "when": self.clock.text(r["at"]),
            "to": self.store.name(r["peer"]), "via": r["via"],
            "repeat": r["repeat"]} for r in rows]

    def do_cancel_reminder(self, speaker, args, actions):
        found = self.store.row("select * from reminders where id = ? and "
            "sent is null and (peer = ? or author = ?)", (args["id"],
            speaker, speaker))

        if found is None:
            raise Refused("there is no reminder %d of theirs" % args["id"])

        self.store.write("delete from reminders where id = ?", (args["id"],))

        return {"cancelled": args["id"]}

    def do_send_message(self, speaker, args, actions):
        peers = self.who(args["to"], speaker)

        self.post(actions, peers, None, "From %s: %s" % (
            self.store.name(speaker), args["text"]))

        return {"sent_to": self.names(peers)}

    #
    # Questions.
    #

    def waiting(self, peer):
        """The open questions someone has yet to answer, the oldest first."""

        return self.store.rows("select q.* from questions q join answers a "
            "on a.question = q.id where q.closed is null and a.peer = ? and "
            "a.text is null order by q.id", (peer,))

    def record(self, id, peer, text, actions):
        self.store.write("update answers set text = ?, at = ? where "
            "question = ? and peer = ?", (text, self.clock.now(), id, peer))
        self.settle(id, actions)

    def settle(self, id, actions):
        """
        Close a question everyone has answered or whose time is up, and
        post what came of it for whoever asked. Whether it closed.
        """

        now = self.clock.now()

        with self.store.lock, self.store.db:
            question = self.store.db.execute("select * from questions where "
                "id = ? and closed is null", (id,)).fetchone()

            if question is None:
                return False

            rows = self.store.db.execute("select * from answers where "
                "question = ? order by at is null, at, rowid",
                (id,)).fetchall()

            if question["expires"] > now and any(r["text"] is None
                for r in rows):
                return False

            self.store.db.execute("update questions set closed = ? where "
                "id = ?", (now, id))

        lines = ["Question: %s" % question["text"]]

        for r in rows:
            if r["text"] is None:
                lines.append("%s %s" % (UNANSWERED, self.store.name(
                    r["peer"])))
            else:
                lines.append("%s %s: %s" % (ANSWERED, self.store.name(
                    r["peer"]), r["text"]))

        self.post(actions, [question["author"]], ANSWERS, "\n".join(lines))

        return True

    def do_ask_question(self, speaker, args, actions):
        now = self.clock.now()
        until = self.clock.parse(args["until"], "until") \
            if "until" in args else now + ANSWER_WITHIN
        peers = [peer for peer in self.who(args["to"], speaker)
            if peer != speaker]

        if not peers:
            raise Refused("a question goes to other people, say who to ask")

        if until <= now:
            raise Refused("%s has already been" % self.clock.text(until))

        text = "%s asks: %s\nAnswer by replying to this message, before %s." \
            % (self.store.name(speaker), args["question"],
            self.clock.text(until))
        first = pygospel.Message(chunk(text, CHUNK)[0])

        with self.store.lock, self.store.db:
            id = self.store.db.execute("insert into questions (author, "
                "text, hash, asked, expires) values (?, ?, ?, ?, ?)",
                (speaker, args["question"], str(first.hash), now,
                until)).lastrowid

            for peer in peers:
                self.store.db.execute("insert into answers (question, peer) "
                    "values (?, ?)", (id, peer))

        self.post(actions, peers, None, text)

        return {"id": id, "asked": self.names(peers),
            "answers_until": self.clock.text(until)}

    def do_find_questions(self, speaker, args, actions):
        out = []

        for q in self.store.rows("select * from questions where author = ? "
            "order by id desc limit 10", (speaker,)):
            rows = self.store.rows("select * from answers where question = ? "
                "order by at is null, at, rowid", (q["id"],))
            out.append({"id": q["id"], "question": q["text"],
                "asked": self.clock.text(q["asked"]),
                "open_until": None if q["closed"] else
                self.clock.text(q["expires"]),
                "answers": {self.store.name(r["peer"]): r["text"]
                for r in rows if r["text"] is not None},
                "no_answer_from": [self.store.name(r["peer"]) for r in rows
                if r["text"] is None]})

        return out

    def do_answer_question(self, speaker, args, actions):
        found = self.store.row("select q.* from questions q join answers a "
            "on a.question = q.id where q.id = ? and q.closed is null and "
            "a.peer = ?", (args["id"], speaker))

        if found is None:
            raise Refused("there is no open question %d put to them"
                % args["id"])

        self.record(found["id"], speaker, args["answer"], actions)

        return {"answered": found["id"],
            "passed_on_to": self.store.name(found["author"])}

    #
    # The shopping list.
    #

    def shopping(self):
        return self.store.rows("select * from shopping order by id")

    def matching(self, items, rows):
        """The rows the items name, each found alone or by part of it."""

        found = []
        missing = []

        for item in items:
            key = item.strip().lower()
            hits = [r for r in rows if r["item"].lower() == key] or \
                [r for r in rows if key in r["item"].lower() or
                r["item"].lower() in key]

            if len(hits) == 1:
                found.append(hits[0])
            else:
                missing.append(item)

        return found, missing

    def listing(self):
        items = [r["item"] for r in self.shopping()]

        return "Still to get:\n%s" % "\n".join("- %s" % item
            for item in items) if items else "Nothing left to get."

    def do_add_shopping(self, speaker, args, actions):
        have = set(r["item"].lower() for r in self.shopping())
        added = []

        for item in args["items"]:
            item = item.strip()

            if item and item.lower() not in have:
                have.add(item.lower())
                added.append(item)
                self.store.write("insert into shopping (item, author, "
                    "added) values (?, ?, ?)", (item, speaker,
                    self.clock.now()))

        if added:
            self.post(actions, self.opts.owners, SHOPPING, "%s added %s.\n%s"
                % (self.store.name(speaker), ", ".join(added),
                self.listing()))

        return {"added": added, "list": [r["item"] for r in self.shopping()]}

    def do_find_shopping(self, speaker, args, actions):
        return [{"item": r["item"], "by": self.store.name(r["author"]),
            "added": self.clock.text(r["added"])} for r in self.shopping()]

    def do_remove_shopping(self, speaker, args, actions):
        found, missing = self.matching(args["items"], self.shopping())

        for r in found:
            self.store.write("delete from shopping where id = ?", (r["id"],))

        if found:
            self.post(actions, self.opts.owners, SHOPPING,
                "%s took off %s.\n%s" % (self.store.name(speaker),
                ", ".join(r["item"] for r in found), self.listing()))

        out = {"removed": [r["item"] for r in found],
            "list": [r["item"] for r in self.shopping()]}

        if missing:
            out["not_on_the_list"] = missing

        return out

    def do_shopping_done(self, speaker, args, actions):
        rows = self.shopping()
        keep, _ = self.matching(args.get("keep", []), rows)
        kept = set(r["id"] for r in keep)

        for r in rows:
            if r["id"] not in kept:
                self.store.write("delete from shopping where id = ?",
                    (r["id"],))

        self.post(actions, self.opts.owners, SHOPPING, "%s did the "
            "shopping.\n%s" % (self.store.name(speaker), self.listing()))

        return {"bought": [r["item"] for r in rows if r["id"] not in kept],
            "list": [r["item"] for r in self.shopping()]}

    #
    # Preferences.
    #

    def preferences(self, speaker):
        return self.store.rows("select * from preferences where author = ? "
            "or shared = 1 order by id", (speaker,))

    def do_add_preference(self, speaker, args, actions):
        id = self.store.write("insert into preferences (author, shared, "
            "text, created) values (?, ?, ?, ?)", (speaker,
            int(args.get("shared", False)), args["text"].strip(),
            self.clock.now()))

        return {"id": id, "kept": args["text"].strip()}

    def do_find_preferences(self, speaker, args, actions):
        return [{"id": r["id"], "text": r["text"],
            "by": self.store.name(r["author"]), "shared": bool(r["shared"])}
            for r in self.preferences(speaker)]

    def do_delete_preference(self, speaker, args, actions):
        found = self.store.row("select * from preferences where id = ?",
            (args["id"],))

        if found is None or not (found["author"] == speaker or
            found["shared"]):
            raise Refused("there is no preference %d of theirs" % args["id"])

        self.store.write("delete from preferences where id = ?",
            (args["id"],))

        return {"forgotten": found["text"]}

    def do_find_contacts(self, speaker, args, actions):
        return [{"name": r["name"], "device": "%02x" % r["id"],
            "owner": bool(r["owner"])} for r in self.store.rows(
            "select * from people order by owner desc, name")]

    def do_add_contact(self, speaker, args, actions):
        try:
            id = int(args["device"].removeprefix("0x"), 16)
        except ValueError:
            id = 0

        if not 1 <= id <= 0xfe or not args["name"].strip():
            raise Refused("a contact needs a name and a device from 01 to fe")

        self.store.person(id, args["name"].strip(), False)

        return {"name": args["name"].strip(), "device": "%02x" % id}


class Trouble(Exception):
    """The model server failing us, said so it fits a chat."""


class Endpoint:
    """
    An OpenAI compatible server, as vLLM, llama.cpp and Ollama run one,
    spoken to with nothing but the standard library.
    """

    def __init__(self, url, key=None, timeout=TIMEOUT):
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout

    def request(self, path, body=None):
        headers = {"content-type": "application/json"}

        if self.key:
            headers["authorization"] = "Bearer %s" % self.key

        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
            headers=headers)

        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            detail = e.read(300).decode("utf-8", "replace").strip()
            raise Trouble("the model server said %d %s" % (e.code, detail))
        except (urllib.error.URLError, OSError) as e:
            raise Trouble("cannot reach the model server at %s: %s" % (
                self.url, getattr(e, "reason", e)))

    def models(self):
        with self.request("/models") as res:
            return [m["id"] for m in json.load(res).get("data", [])]

    def stream(self, body):
        """The chunks of a streamed chat completion, as they arrive."""

        with self.request("/chat/completions", body) as res:
            try:
                for line in res:
                    line = line.strip()

                    if not line.startswith(b"data:"):
                        continue

                    data = line[5:].strip()

                    if data == b"[DONE]":
                        return

                    yield json.loads(data)
            except (OSError, ValueError) as e:
                raise Trouble("the model server broke off: %s" % e)


class Called:
    """A tool call as the model made it, its arguments parsed if they were."""

    def __init__(self, id, name, arguments):
        self.id = id
        self.name = name

        try:
            self.input = json.loads(arguments or "{}")
        except ValueError:
            self.input = arguments


class Brain:
    """
    Asks the model, in worker threads so a slow answer never holds up the
    loop. Whatever a worker has to say goes into a queue, and a byte down
    a pipe wakes the loop to come and get it.

    The system prompt and the tools never change while we run, so a server
    that caches prefixes, as vLLM does, only has to read them once.
    """

    def __init__(self, chat, desk, opts, client=None):
        self.chat = chat
        self.desk = desk
        self.opts = opts
        self.client = client or Endpoint(opts.api, opts.api_key)
        self.events = queue.SimpleQueue()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.rfd, self.wfd = os.pipe()

        os.set_blocking(self.rfd, False)
        os.set_blocking(self.wfd, False)
        chat.add_reader(self.rfd, self.wake)

        names = list(opts.owners.values())
        partners = "" if len(names) != 2 else (" %s and %s are partners: to "
            "one of them, \"my husband\", \"my wife\" or \"my partner\" is "
            "the other." % tuple(names))

        self.system = {"role": "system", "content": SYSTEM % {
            "nick": opts.nickname, "tz": opts.tz.key, "partners": partners,
            "owners": " and ".join(names)}}

    def instructions(self, speaker):
        """
        The system prompt, with what the speaker asked for at its end, so
        the part every request shares stays a cached prefix.
        """

        kept = self.desk.preferences(speaker)
        asked = self.desk.waiting(speaker)
        name = self.desk.store.name(speaker)

        if not kept and not asked:
            return self.system

        content = self.system["content"]

        if kept:
            content += "\n\nHow %s wants things done, follow it:\n%s" % (
                name, "\n".join("- %s (#%d)" % (r["text"], r["id"])
                for r in kept))

        if asked:
            content += "\n\nQuestions waiting for %s to answer:\n%s" % (
                name, "\n".join("- #%d from %s: %s" % (r["id"],
                self.desk.store.name(r["author"]), r["text"])
                for r in asked))

        return {"role": "system", "content": content}

    def body(self, messages, speaker=None):
        return {"model": self.opts.model, "max_tokens": MAX_TOKENS,
            "messages": [self.system if speaker is None else
            self.instructions(speaker)] + messages, "tools": TOOLS,
            "stream": True, "stream_options": {"include_usage": True},
            "chat_template_kwargs": {"enable_thinking": self.opts.think}}

    def think(self, conv, messages):
        self.pool.submit(self.turn, conv, conv.peer, messages,
            conv.running.text)

    def post(self, *event):
        self.events.put(event)

        try:
            os.write(self.wfd, b"!")
        except BlockingIOError:
            pass

    def wake(self, source):
        try:
            while os.read(self.rfd, 4096):
                pass
        except BlockingIOError:
            pass

        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return

            kind, conv = event[0], event[1]

            if kind == "delta":
                conv.delta(event[2])
            else:
                conv.done(*event[2:])

    def ask(self, conv, messages):
        """
        One completion, streamed, its text passed on as it comes. Returns
        what was said, the tool calls and why it stopped.
        """

        text = []
        calls = {}
        finish = None
        usage = {}

        for chunk in self.client.stream(self.body(messages, conv.peer)):
            usage = chunk.get("usage") or usage

            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                finish = choice.get("finish_reason") or finish

                if delta.get("content"):
                    text.append(delta["content"])
                    self.post("delta", conv, delta["content"])

                for part in delta.get("tool_calls") or []:
                    call = calls.setdefault(part.get("index", 0),
                        {"id": "", "name": "", "arguments": ""})
                    function = part.get("function") or {}
                    call["id"] = part.get("id") or call["id"]
                    call["name"] += function.get("name") or ""
                    call["arguments"] += function.get("arguments") or ""

        return "".join(text).strip(), [calls[n] for n in sorted(calls)], \
            finish, usage

    def turn(self, conv, speaker, messages, words=""):
        """
        A whole turn in a worker: the model, its tools, the model again,
        until it has answered. The history it built comes back with the
        answer and only then replaces the conversation's own.
        """

        actions = Turn(words)
        text = []
        final = ""
        started = time.monotonic()
        usage = {}
        used = False

        try:
            for _ in range(TOOL_ROUNDS):
                said, calls, finish, usage = self.ask(conv, messages)
                final = said

                if said:
                    text.append(said)

                reply = {"role": "assistant", "content": said or None}

                if calls:
                    reply["tool_calls"] = [{"id": call["id"],
                        "type": "function", "function": {
                        "name": call["name"],
                        "arguments": call["arguments"]}} for call in calls]

                messages.append(reply)

                if not calls and not used and CLAIM.search(said):
                    used = True
                    log("%02x: claimed without a tool: %r" % (speaker, said))
                    messages.append({"role": "user", "content": UNDONE})
                    continue

                if not calls:
                    break

                used = True

                if finish == "length":
                    raise Trouble("the answer was cut off")

                for call in calls:
                    done = self.desk.run(Called(call["id"], call["name"],
                        call["arguments"]), speaker, actions)
                    content = done["content"]

                    if done.get("is_error"):
                        content = "error: %s" % content

                    messages.append({"role": "tool",
                        "tool_call_id": call["id"], "content": content})
            else:
                final = ("That took more steps than I allow myself, ask "
                    "again in smaller pieces.")

            cached = (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens") or 0
            log("%02x: answered in %.1fs, %d in, %d cached, %d out" % (
                speaker, time.monotonic() - started,
                usage.get("prompt_tokens") or 0, cached,
                usage.get("completion_tokens") or 0))
        except Exception as e:
            self.post("done", conv, None, "\n".join(text), actions,
                self.trouble(e))
            return

        self.post("done", conv, messages, final or "\n".join(text), actions,
            None)

    def trouble(self, error):
        """What went wrong, short enough for a chat."""

        if isinstance(error, (Trouble, Refused)):
            return str(error)

        log("".join(traceback.format_exception(error)).rstrip())

        return "something broke, the log says what"

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.chat.remove_reader(self.rfd)
        os.close(self.rfd)
        os.close(self.wfd)


class Conversation:
    """
    One device talking to the assistant, by chat or on a call. It is the
    agent a base.Voice expects: busy, running and voice are what a call
    looks at, and it gets one message at a time like agent.py does.
    """

    def __init__(self, chat, peer):
        self.chat = chat
        self.peer = peer
        self.history = []
        self.busy = False
        self.running = None
        self.waiting = []
        self.voice = None
        self.last = time.monotonic()

    def feed(self, msg):
        if self.busy:
            self.waiting.append(msg)
        else:
            self.begin(msg)

    def prompt(self, msg):
        how = "chat"

        if msg.text.startswith(base.TRANSCRIPTS[0]):
            how = "voice message"
        elif msg.text.startswith(base.TRANSCRIPTS[1]):
            how = "phone call"

        if msg.topic is not None:
            how += " in their %s topic" % msg.topic.name

        clock = self.chat.clock

        return "[%s, %s (%02x), %s; coming days %s] %s" % (
            clock.full(clock.now()), self.chat.store.name(self.peer),
            self.peer, how, clock.week(clock.now()), msg.text)

    def begin(self, msg):
        now = time.monotonic()

        if now - self.last > self.chat.opts.forget or \
            len(self.history) > HISTORY_MAX:
            self.history = []

        self.last = now
        self.running = msg
        self.busy = True
        self.typing(True)

        messages = list(self.history)
        messages.append({"role": "user", "content": self.prompt(msg)})
        self.chat.brain.think(self, messages)

    def delta(self, text):
        if self.voice is not None and self.voice.owns(self.running):
            self.voice.add(text)

    def done(self, history, text, actions, error):
        msg = self.running

        if history is not None:
            self.history = history

        if error is not None:
            text = (text + "\n" if text else "") + "(%s)" % error
            self.delta("Sorry, that did not work, the chat says why.")

        self.chat.answer(msg, text or "Done.")

        for action in actions:
            self.chat.act(action, msg)

        if self.voice is not None and self.voice.owns(msg):
            self.voice.finish_turn()

        self.typing(False)
        self.running = None
        self.busy = False
        self.last = time.monotonic()
        self.chat.due()

        if self.waiting:
            self.begin(self.waiting.pop(0))

    def forget(self):
        self.history = []

    def typing(self, on):
        msg = self.running

        try:
            self.chat.typing(on, msg.topic if msg is not None and
                msg.topic is not None else self.peer)
        except pygospel.GospelError:
            pass


class Ringing(base.Voice):
    """
    A call we make to say a reminder. It says it once the other side picks
    up, listens in case they want something changed, and hangs up once
    things have been quiet for a while.
    """

    def __init__(self, chat, call, opts, text, hear=None, speak=None):
        super().__init__(chat, call, opts, hear, speak)

        self.reminder = text
        self.reached = False
        self.quiet = None

    def talking(self):
        self.reached = True
        self.add(self.reminder + " ")
        self.finish_turn()

    def tick(self, now):
        super().tick(now)

        if not self.reached or self.gave_up:
            return

        if self.saying is not None or self.lines or self.call.queued or \
            self.listening or self.working():
            self.quiet = None
            return

        if self.quiet is None:
            self.quiet = now
        elif now - self.quiet >= CALL_LINGER:
            log("%02x: done talking, hanging up" % self.call.peer.id)
            self.call.hangup()


class AssistantChat(pygospel.GospelChat):
    """The gospel chat the assistant answers in, and keeps time on."""

    COMMANDS = ("/help", "/agenda", "/notes", "/reminders", "/shopping",
        "/prefs", "/contacts", "/new", "/status")

    def __init__(self, config, opts, store=None, client=None):
        self.opts = opts
        self.clock = Clock(opts.tz)
        self.store = store or Store(opts.db)
        self.desk = Desk(self.store, self.clock, opts)
        self.convs = {}
        self.voice = None
        self.calls = []
        self.checked = 0
        self.voices = None
        self.working_sound = base.working_sound()

        self.store.write("update people set owner = 0")

        for id, name in opts.owners.items():
            self.store.person(id, name, True)

        for id, name in opts.contacts.items():
            self.store.person(id, name, False)

        if opts.transcribe:
            self.voices = base.Transcriber(self, shlex.split(opts.transcribe))

        super().__init__(config, nickname=opts.nickname,
            signal_all=opts.signal_all, take_data=True,
            discoverable=opts.liturgy is not None,
            take_calls=bool(opts.hear))

        self.brain = Brain(self, self.desk, opts, client)

    #
    # Messages.
    #

    def allowed(self, msg):
        if msg.group is not None or msg.author not in self.opts.owners:
            return False

        self.topics(msg.peer)

        return True

    def topics(self, peer):
        """Every topic of ours in an owner's chat, the missing ones set up."""

        for name in TOPICS:
            try:
                self.topic(peer, name)
            except pygospel.GospelError as e:
                log("%02x: no %s topic, %s" % (peer, name, e))

    def on_message(self, msg):
        text = msg.text.strip()

        if not text:
            return

        if self.answered(msg):
            return

        if not self.allowed(msg):
            log("%s says %r, and is not someone we answer" % (msg.where,
                text))
            return

        head, _, rest = text.partition(" ")

        if head.lower() in self.COMMANDS:
            self.command(msg, head.lower(), rest.strip())
            return

        self.conversation(msg).feed(msg)

    def answered(self, msg):
        """
        Whether a message was its author's answer to a question, kept if
        so. A reply to the question is one from anybody. Whatever else a
        contact writes is one too while a question waits for them, but an
        owner may be asking for something, and that is the model's to tell.
        """

        if msg.group is not None:
            return False

        who = msg.author
        found = None

        if msg.quote is not None and msg.quote.author == self.spi:
            found = self.store.row("select q.* from questions q join "
                "answers a on a.question = q.id where q.closed is null and "
                "a.peer = ? and q.hash = ? order by q.id desc", (who,
                str(msg.quote.hash)))

        if found is None and who not in self.opts.owners:
            waiting = self.desk.waiting(who)
            found = waiting[0] if waiting else None

        if found is None:
            return False

        actions = []
        text = msg.text.strip()

        log("%02x: answers question %d: %s" % (who, found["id"], text))
        self.desk.record(found["id"], who, text, actions)
        self.answer(msg, "Thanks, I am passing that on to %s."
            % self.store.name(found["author"]))

        for action in actions:
            self.act(action)

        return True

    def on_data(self, msg):
        if not self.allowed(msg):
            return

        if msg.media != "voice":
            self.answer(msg, "I only keep text, tell me what is in it")
            return

        if self.voices is None:
            self.answer(msg, "I cannot listen to voice messages, I was "
                "started without --transcribe")
            return

        self.typing(True, msg.peer)
        self.voices.add(msg)

    def heard(self, msg, text, error):
        self.typing(False, msg.peer)

        if error is not None or not text:
            self.answer(msg, "I could not make that out%s" % (
                ": %s" % error if error else ""))
            return

        msg.text = "%s %s" % (base.TRANSCRIPTS[0], text)
        self.on_message(msg)

    def conversation(self, msg):
        conv = self.convs.get(msg.peer)

        if conv is None:
            conv = self.convs[msg.peer] = Conversation(self, msg.peer)

        return conv

    def answer(self, msg, text):
        """
        Text back to whoever sent msg, in the topic it came in, quoting it
        when it has words.
        """

        target = msg.topic or msg.peer

        for n, piece in enumerate(chunk(text, CHUNK)):
            try:
                if n == 0 and msg.hash:
                    self.reply(target, piece, msg)
                else:
                    self.send(target, piece)
            except pygospel.GospelError as e:
                log("%02x: cannot send: %s" % (msg.peer, e))
                return

    def topic(self, peer, name):
        """Our topic of that name in a chat, set up the first time."""

        for topic in self.peer(peer).topics.values():
            if topic.name.lower() == name.lower():
                return topic

        log("%02x: setting up the %s topic" % (peer, name))

        return self.topic_create(peer, name, color=TOPICS.get(name, 0))

    def place(self, peer, topic):
        """Where text for someone goes: an owner's topic, or their chat."""

        if topic is None or peer not in self.opts.owners:
            return peer

        try:
            return self.topic(peer, topic)
        except pygospel.GospelError as e:
            log("%02x: no %s topic, %s" % (peer, topic, e))
            return peer

    def tell(self, peer, text, topic=None):
        """
        Text for someone, where it belongs. A list in a topic comes after a
        blank message, so one list stands apart from the one before.
        """

        target = self.place(peer, topic)
        pieces = chunk(text, CHUNK)

        if topic is not None and target is not peer and "\n" in text:
            pieces = [SPACER] + list(pieces)

        for piece in pieces:
            try:
                self.send(target, piece)
            except pygospel.GospelError as e:
                log("%02x: cannot send: %s" % (peer, e))
                return

    def act(self, action, msg=None):
        """
        Send what a request asked for, but not into the topic the request
        was made in, where its answer already says it.
        """

        kind, peer, topic, text = action

        if msg is not None and msg.peer == peer and msg.topic is not None \
            and topic is not None and msg.topic.name.lower() == topic.lower():
            return

        if kind == "post":
            self.tell(peer, text, topic)

    #
    # Commands that need no model.
    #

    def command(self, msg, head, rest):
        who = msg.author

        if head == "/help":
            self.answer(msg, HELP)
        elif head == "/agenda":
            self.answer(msg, self.agenda(who, int(rest) if rest.isdigit()
                else 7))
        elif head == "/notes":
            notes = self.desk.do_find_notes(who, {"query": rest}, [])
            self.answer(msg, "\n".join("#%d %s%s" % (n["id"], n["text"],
                " (shared)" if n["shared"] else "") for n in notes)
                or "no notes")
        elif head == "/reminders":
            found = self.desk.do_find_reminders(who, {}, [])
            self.answer(msg, "\n".join("#%d %s, %s to %s by %s%s" % (r["id"],
                r["when"], r["text"], r["to"], r["via"],
                ", %s" % r["repeat"] if r["repeat"] else "")
                for r in found) or "no reminders set")
        elif head == "/shopping":
            items = self.desk.do_find_shopping(who, {}, [])
            self.answer(msg, "\n".join("- %s" % i["item"] for i in items)
                or "the shopping list is empty")
        elif head == "/prefs":
            self.answer(msg, "\n".join("#%d %s%s" % (p["id"], p["text"],
                " (everyone)" if p["shared"] else "") for p in
                self.desk.do_find_preferences(who, {}, [])) or
                "no preferences, tell me how you want things done")
        elif head == "/contacts":
            self.answer(msg, "\n".join("%s %s%s" % (c["device"], c["name"],
                " (owner)" if c["owner"] else "")
                for c in self.desk.do_find_contacts(who, {}, [])))
        elif head == "/new":
            self.conversation(msg).forget()
            self.answer(msg, "forgot this conversation, nothing stored")
        else:
            conv = self.conversation(msg)
            self.answer(msg, "%s%s, %s, %d messages in this "
                "conversation" % (self.opts.model,
                ", thinking first" if self.opts.think else "",
                "thinking" if conv.busy else "idle", len(conv.history)))

    def agenda(self, who, days, since=None):
        since = self.clock.now() if since is None else since
        until = self.clock.midnight(since, max(1, days))
        events = self.desk.do_find_events(who, {
            "start": self.clock.stamp(since),
            "end": self.clock.stamp(until)}, [])
        out = []
        day = None

        for event in events:
            start = self.clock.parse(event["start"])

            if self.clock.day(start) != day:
                day = self.clock.day(start)
                out.append(day)

            line = "  %s %s" % (self.clock.hm(start), event["title"])

            if event.get("location"):
                line += ", %s" % event["location"]

            if event["shared_with"] or event["owner"] != self.store.name(who):
                people = [event["owner"]] + event["shared_with"]
                line += " (%s)" % ", ".join(people)

            out.append(line)

        return "\n".join(out) or "nothing booked"

    #
    # Keeping time.
    #

    def tick(self):
        super().tick()

        now = time.monotonic()

        if self.voices is not None:
            self.voices.check(now)

        if self.voice is not None:
            self.voice.tick(now)

        if now - self.checked >= DUE_EVERY:
            self.checked = now
            self.due()
            self.morning()

        self.dial()

    def due(self):
        """
        Every reminder whose time has come, out it goes, and every question
        whose time is up, with the answers it got.
        """

        now = self.clock.now()
        actions = []

        for row in self.store.rows("select id from questions where closed "
            "is null and expires <= ?", (now,)):
            self.desk.settle(row["id"], actions)

        for action in actions:
            self.act(action)

        for row in self.store.rows("select * from reminders where sent is "
            "null and at <= ? order by at", (now,)):
            text = self.reminder_text(row, now)

            with self.store.lock, self.store.db:
                self.store.db.execute("update reminders set sent = ? where "
                    "id = ?", (now, row["id"]))

                if row["repeat"]:
                    at = row["at"]

                    while at <= now:
                        at = self.clock.next(at, row["repeat"])

                    self.store.db.execute("insert into reminders (author, "
                        "peer, at, text, via, repeat) values (?, ?, ?, ?, ?, "
                        "?)", (row["author"], row["peer"], at, row["text"],
                        row["via"], row["repeat"]))

            if text is None:
                continue

            log("%02x: reminding by %s: %s" % (row["peer"], row["via"], text))

            if row["via"] == "call" and self.opts.hear:
                self.calls.append((row["peer"], text))
                text += " (calling you about it)"

            self.tell(row["peer"], text, REMINDERS)

    def reminder_text(self, row, now):
        if row["event"] is not None:
            event = self.store.event(row["event"])

            if event is None:
                return None

            text = "Reminder: %s %s" % (self.desk.summary(event),
                self.clock.ago(event["start"], now))
        else:
            text = "Reminder: %s" % row["text"]

            if row["author"] != row["peer"]:
                text += " (from %s)" % self.store.name(row["author"])

        if now - row["at"] > LATE:
            text += " (due %s, I was not running)" % self.clock.text(
                row["at"])

        return text

    def morning(self):
        """Each owner's day, once a day, at --morning."""

        if self.opts.morning is None:
            return

        now = self.clock.now()
        local = self.clock.local(now)

        if (local.hour, local.minute) < self.opts.morning:
            return

        today = self.clock.date(now)

        for who in self.opts.owners:
            key = "morning-%02x" % who

            if self.store.get(key) == today:
                continue

            self.store.put(key, today)
            day = self.agenda(who, 1, self.clock.midnight(now))

            if day != "nothing booked":
                self.tell(who, "Good morning, today:\n%s" % day, CALENDAR)

    #
    # Calls.
    #

    def dial(self):
        """Make the next reminder call, when no other call is going on."""

        if not self.calls or self.voice is not None or \
            self.active_call is not None:
            return

        peer, text = self.calls.pop(0)

        try:
            call = self.call(peer)
        except pygospel.GospelError as e:
            log("%02x: cannot call: %s" % (peer, e))
            return

        try:
            self.voice = Ringing(self, call, self.opts, text)
        except OSError as e:
            log("%02x: cannot talk on a call: %s" % (peer, e))
            call.hangup()

    def on_call_ring(self, call):
        id = call.peer.id

        if id not in self.opts.owners or self.voice is not None:
            log("%02x is calling, not taking it" % id)
            call.hangup()
            return

        log("%02x is calling, loading the speech models" % id)

        try:
            self.voice = base.Voice(self, call, self.opts)
        except OSError as e:
            log("%02x: cannot take the call: %s" % (id, e))
            call.hangup()

    def on_call_talking(self, call):
        if self.voice is not None:
            self.voice.talking()

    def on_call_audio(self, call, pcm):
        if self.voice is not None:
            self.voice.audio(pcm)

    def on_call_end(self, call, reason):
        log("%02x: call ended, %s" % (call.peer.id, reason))

        if self.voice is not None:
            self.voice.close()
            self.voice = None

    def on_peer(self, peer):
        log("%02x (%s) is around, %s" % (peer.id, peer.best_name,
            self.link(peer.id)))

    def on_offline(self):
        log("the cathedral stopped answering")

    def close(self):
        if self.voice is not None:
            self.voice.close()
            self.voice = None

        if self.voices is not None:
            self.voices.close()

        self.brain.close()

        super().close()


def main():
    ap = argparse.ArgumentParser(description="a household assistant on "
        "gospel: notes, a shared calendar and reminders")
    ap.add_argument("-c", "--config", required=True,
        help="a Vigil configuration in gospel mode")
    ap.add_argument("-n", "--nickname", default="home",
        help="the name peers see, up to 16 letters and digits")
    ap.add_argument("-p", "--person", action="append", type=parse_person,
        default=[], help="a device that may use the assistant, as 02=name")
    ap.add_argument("--contact", action="append", type=parse_person,
        default=[], help="a device reminders can go to, as 05=name")
    ap.add_argument("--tz", help="the time zone people live in, like "
        "Europe/Stockholm, this machine's by default")
    ap.add_argument("--api", default=os.environ.get("ASSISTANT_API"),
        help="an OpenAI compatible API, like http://host:8000/v1, "
        "ASSISTANT_API by default")
    ap.add_argument("--model", help="the model to ask, the first one the "
        "API lists by default")
    ap.add_argument("--think", action="store_true",
        help="let the model think before it answers, slower")
    ap.add_argument("--remind", default=",".join(str(n) for n in REMIND),
        help="minutes before a booking to remind at, as 60,15")
    ap.add_argument("--morning", type=parse_clock,
        help="send each person their day at this time, as 07:30")
    ap.add_argument("--forget", type=int, default=FORGET,
        help="minutes of quiet after which a conversation starts over")
    ap.add_argument("--db", help="where to keep everything, by default "
        "assistant.db under the vigil-python state directory")
    ap.add_argument("-l", "--liturgy", nargs="?", const="config",
        help="show up as a peer in this liturgy_group, in hex, or in the one "
        "from the configuration if none is given")
    ap.add_argument("--no-signal-all", dest="signal_all",
        action="store_false",
        help="stay out of the flock's peer lists, as Vigil does")
    ap.add_argument("--transcribe",
        help="a command that prints the words of an audio file, for voice "
        "messages, see tools/transcribe.py")
    ap.add_argument("--hear", help="a command that listens to a call, see "
        "tools/hear.py")
    ap.add_argument("--speak", help="a command that talks on a call, see "
        "tools/speak.py")
    ap.add_argument("--avatar",
        help="a picture to show peers for this device, a PNG, JPEG, GIF or "
        "WebP of at most 32 KiB")

    args = ap.parse_args()
    args.api_key = os.environ.get("ASSISTANT_API_KEY")

    args.owners = dict(args.person)
    args.contacts = dict(args.contact)
    args.forget = max(1, args.forget) * 60
    state = os.path.join(os.environ.get("XDG_STATE_HOME") or
        os.path.expanduser("~/.local/state"), "vigil-python")
    args.db = args.db or os.path.join(state, "assistant.db")
    args.inbox = os.path.join(state, "inbox")

    try:
        args.remind = [int(n) for n in args.remind.split(",") if n.strip()]
    except ValueError:
        sys.exit("--remind wants minutes, as 60,15")

    try:
        args.tz = ZoneInfo(args.tz) if args.tz else local_zone()
    except (ZoneInfoNotFoundError, ValueError):
        sys.exit("no time zone called %s" % args.tz)

    if not args.owners:
        sys.exit("nobody to answer, pass --person 02=name")

    if not args.api:
        sys.exit("no model to ask, pass --api or set ASSISTANT_API")

    if bool(args.hear) != bool(args.speak):
        sys.exit("calls need both --hear and --speak")

    if args.liturgy is not None:
        args.signal_all = False

    if not args.model:
        try:
            models = Endpoint(args.api, args.api_key, 10).models()
        except Trouble as e:
            sys.exit(str(e))

        if not models:
            sys.exit("%s lists no models, pass --model" % args.api)

        args.model = models[0]

    try:
        config = pygospel.GospelConfig.load(args.config)

        if args.liturgy not in (None, "config"):
            config.group = int(args.liturgy, 16)
            config._validate()

        chat = AssistantChat(config, args)

        if args.avatar:
            chat.set_avatar(args.avatar)
    except ValueError:
        sys.exit("--liturgy wants a group in hex, not %s" % args.liturgy)
    except (pygospel.GospelError, OSError, sqlite3.Error) as e:
        sys.exit(str(e))

    log("assistant on %02x as %s, %s at %s, in %s, for %s" % (
        chat.spi, args.nickname, args.model, args.api, args.tz.key,
        ", ".join("%s (%02x)" % (name, id)
        for id, name in sorted(args.owners.items()))))

    if chat.presence is not None:
        log("a peer in liturgy_group %04x" % config.group)

        if args.liturgy == "config" and config.group == DEFAULT_GROUP:
            log("that is the group a configuration without liturgy_group "
                "gets, if your phones use another one say --liturgy <group>")
    else:
        log("not in any liturgy_group, Vigil will not show us as online "
            "without --liturgy")

    log("%s the flock's peer lists" % ("in" if args.signal_all
        else "not in"))

    if args.hear:
        log("taking and making calls")

    try:
        chat.run()
    except KeyboardInterrupt:
        pass
    finally:
        chat.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
