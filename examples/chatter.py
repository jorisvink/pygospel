#!/usr/bin/env python3

"""
A terminal gospel client: one-to-one chats, topics and roster groups.

    $ make
    $ PYTHONPATH=build/host/libkyrka/obj/python:src \
        python3 examples/chatter.py -c gospel.conf -n alice

Point it with /to 02, /create crew 02 03 or /in 1, and what you type goes
where you are pointed. /help lists the rest.
"""

import os
import sys
import signal
import argparse

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import pygospel  # noqa: E402


HELP = """\
  <text>                send to wherever we are pointed
  /to <id>              talk to a device, e.g. /to 02
  /groups               the groups we know, numbered for /in
  /create <name> [ids]  set up a group we own, e.g. /create crew 02 03
  /in <n>               point at group n from /groups
  /add <n> <id>         add a member to a group we own
  /remove <n> <id>      take a member out of a group we own
  /name <n> <name>      rename a group we own
  /end <n>              end a group we own
  /leave                leave the group we are pointed at
  /topics               the topics of the chat we are pointed at
  /topic <name>         set up a topic there, and point at it
  /untopic <id>         remove a topic, by the id /topics shows
  /base                 the chat without a topic, after /topic
  /peers                who we can reach, and how
  /open <id>            keep signaling a device, e.g. while its chat is open
  /close <id>           stop signaling it
  /forget <id>          drop the messages you still hold for it
  /outbox <id>          what we still hold for a device
  /status               what this chat is doing
  /typing on|off        let them know you are typing
  /quiet on|off         hold messages back until you type
  /quit                 leave
"""


class Chatter(pygospel.GospelChat):
    """A gospel chat that also has a prompt."""

    def __init__(self, config, nickname):
        self.where = 0
        self.hold = []
        self.quiet = False

        super().__init__(config, nickname=nickname)

    #
    # The chat talking to us.
    #

    def line(self, text):
        """Print something without wrecking the prompt."""

        if self.quiet:
            self.hold.append(text)
            return

        sys.stdout.write("\r\033[K" + text + "\r\n")
        self.prompt()

    def prompt(self):
        where = self.where

        if isinstance(where, int):
            where = "%02x" % where if where else "?"
        else:
            where = where.where

        sys.stdout.write("\r\033[K(%s) %s> " % (where, self.nickname or "*"))
        sys.stdout.flush()

    def on_message(self, msg):
        who = self.peer(msg.author).best_name

        self.line("[%s] %s: %s" % (msg.where, who, msg.text))

    def on_delivered(self, ref, msg):
        self.line("  . %02x has it" % msg.peer)

    def on_group_delivered(self, ref, group, acked, pending):
        if pending:
            self.line("  . %d in %s have it, %d to go"
                % (acked, group.where, pending))
        else:
            self.line("  . all of %s has it" % group.where)

    def on_peer(self, peer):
        self.line("  ~ %02x (%s) is around" % (peer.id, peer.best_name))

    def on_name(self, peer):
        self.line("  ~ %02x now goes by %s" % (peer.id, peer.best_name))

    def on_roster(self, group):
        self.line("  = %s is %s, %s, %d of them" % (group.where,
            group.state, group.name or "unnamed", len(group.members)))

    def on_name_change(self, group, name):
        self.line("  = %s is now called %s" % (group.where, name))

    def on_member_join(self, group, peer):
        self.line("  + %s joined %s" % (peer.best_name, group.where))

    def on_member_leave(self, group, peer):
        self.line("  - %s left %s" % (peer.best_name, group.where))

    def on_group_state(self, group):
        self.line("  = %s is %s" % (group.where, group.state))

    def on_topic_create(self, topic):
        self.line("  # %s: %s" % (topic.where, topic.name))

    def on_topic_delete(self, topic):
        self.line("  # %s is gone" % topic.where)

    def on_typing(self, peer, typing, where):
        if typing:
            self.line("  ... %s is typing" % peer.best_name)

    def on_offline(self):
        self.line("  ! the cathedral stopped answering")

    #
    # Us talking to the chat.
    #

    def on_input(self, source):
        line = source.readline()

        if not line:
            self.stop()
            return

        self.command(line.rstrip("\r\n"))

    def command(self, line):
        if not line.strip():
            self.prompt()
            return

        parts = line.split(None, 3)
        head = parts[0].lower()
        rest = line.strip().partition(" ")[2].strip()

        if head in ("/quit", "/exit", "/q"):
            self.stop()
        elif head == "/help":
            sys.stdout.write(HELP)
            self.prompt()
        elif head in ("/to", "/open", "/close", "/forget", "/outbox"):
            self.device_command(head, parts)
        elif head in ("/groups", "/create", "/in", "/add", "/remove",
            "/name", "/end", "/leave"):
            self.group_command(head, parts, rest)
        elif head in ("/topics", "/topic", "/untopic", "/base"):
            self.topic_command(head, parts, rest)
        elif head == "/peers":
            self.show_peers()
        elif head == "/status":
            for key, value in sorted(self.status().items()):
                sys.stdout.write("  %-10s %s\r\n" % (key, value))
            self.prompt()
        elif head == "/typing":
            self.typing(len(parts) > 1 and parts[1] in ("on", "yes", "1"),
                self.where or None)
            self.prompt()
        elif head == "/quiet":
            self.quiet = len(parts) > 1 and parts[1] in ("on", "yes", "1")

            if not self.quiet:
                for text in self.hold:
                    sys.stdout.write(text + "\r\n")
                self.hold = []
                self.prompt()
        elif head.startswith("/"):
            sys.stdout.write("  unknown, /help lists the commands\r\n")
            self.prompt()
        else:
            self.say(line)

    def device_command(self, head, parts):
        if len(parts) < 2:
            sys.stdout.write("  %s wants a device id, like 02\r\n" % head)
            self.prompt()
            return

        try:
            peer = int(parts[1], 16)
        except ValueError:
            sys.stdout.write("  not a device id: %s\r\n" % parts[1])
            self.prompt()
            return

        try:
            if head == "/to":
                self.where = peer
            elif head == "/open":
                self.open(peer)
            elif head == "/close":
                self.close_chat(peer)
            elif head == "/forget":
                self.forget(peer)
            elif head == "/outbox":
                for msg in self.outbox(peer):
                    sys.stdout.write("  %s\r\n" % msg)
        except pygospel.GospelError as e:
            sys.stdout.write("  %s\r\n" % e)

        self.prompt()

    def group_list(self):
        return sorted(self.groups.values(), key=lambda g: g.where)

    def group_at(self, rest):
        try:
            return self.group_list()[int(rest) - 1]
        except (IndexError, ValueError):
            return None

    def group_command(self, head, parts, rest):
        if head == "/groups":
            for n, grp in enumerate(self.group_list(), 1):
                sys.stdout.write("  %d %s %-10s %-16s %s\r\n" % (n,
                    grp.where, grp.state, grp.name or "-",
                    "ours" if grp.owned else "of %02x" % grp.owner))
            self.prompt()
            return

        if head == "/create":
            if not rest:
                sys.stdout.write("  /create wants a name and members\r\n")
                self.prompt()
                return

            words = rest.split(None, 1)

            try:
                members = [int(a, 16) for a in words[1].split()] \
                    if len(words) > 1 else []
                grp = self.group_create(name=words[0], members=members)
            except (ValueError, pygospel.GospelError) as e:
                sys.stdout.write("  %s\r\n" % e)
                self.prompt()
                return

            self.where = grp
            self.prompt()
            return

        if head == "/in":
            grp = self.group_at(parts[1]) if len(parts) > 1 else None

            if grp is None:
                sys.stdout.write("  /in wants a number from /groups\r\n")
            else:
                self.where = grp

            self.prompt()
            return

        if head == "/leave":
            if not isinstance(self.where, pygospel.Group):
                sys.stdout.write("  we are not pointed at a group\r\n")
                self.prompt()
                return

            try:
                self.group_leave(self.where)
                self.where = 0
            except pygospel.GospelError as e:
                sys.stdout.write("  %s\r\n" % e)

            self.prompt()
            return

        grp = self.group_at(parts[1]) if len(parts) > 1 else None

        if grp is None:
            sys.stdout.write("  %s wants a number from /groups\r\n" % head)
            self.prompt()
            return

        try:
            if head == "/add":
                self.group_edit(grp, add=[int(parts[2], 16)])
            elif head == "/remove":
                self.group_edit(grp, remove=[int(parts[2], 16)])
            elif head == "/name":
                self.group_edit(grp, name=rest.partition(" ")[2].strip())
            elif head == "/end":
                self.group_edit(grp, end=True)
        except (ValueError, IndexError, pygospel.GospelError) as e:
            sys.stdout.write("  %s\r\n" % e)

        self.prompt()

    def topic_command(self, head, parts, rest):
        chat = self.where if not isinstance(self.where, pygospel.Topic) \
            else self.where.group or self.where.peer

        if head == "/base":
            if isinstance(self.where, pygospel.Topic):
                self.where = self.where.group or self.where.peer
            self.prompt()
            return

        if head == "/topics":
            topics = chat.topics.values() if not isinstance(chat, int) \
                else self.peer(chat).topics.values()

            for topic in topics:
                sys.stdout.write("  %016x %s\r\n" % (topic.id, topic.name))

            self.prompt()
            return

        if head == "/topic":
            if not rest:
                sys.stdout.write("  /topic wants a name\r\n")
                self.prompt()
                return

            try:
                self.where = self.topic_create(chat, rest)
            except pygospel.GospelError as e:
                sys.stdout.write("  %s\r\n" % e)

            self.prompt()
            return

        try:
            tid = int(parts[1], 16)
            known = (chat.topics if not isinstance(chat, int)
                else self.peer(chat).topics)

            if tid not in known:
                sys.stdout.write("  no such topic here, /topics lists them"
                    "\r\n")
            else:
                self.topic_delete(known[tid])

                if isinstance(self.where, pygospel.Topic) and \
                    self.where.id == tid:
                    self.where = chat
        except (ValueError, IndexError, pygospel.GospelError) as e:
            sys.stdout.write("  %s\r\n" % e)

        self.prompt()

    def show_peers(self):
        for peer in self.roster():
            sys.stdout.write("  %02x %-14s %-14s %-8s %s\r\n" % (peer.id,
                peer.nick or "-", peer.name or "-", peer.link,
                "group" if peer.member else ""))

        self.prompt()

    def say(self, text):
        try:
            if self.where:
                self.send(self.where, text)
            else:
                sys.stdout.write("  say /to 02 or /in 1 first\r\n")
        except pygospel.GospelError as e:
            sys.stdout.write("  %s\r\n" % e)

        self.prompt()


def main():
    ap = argparse.ArgumentParser(description="a gospel chat client")
    ap.add_argument("-c", "--config", required=True,
        help="a Vigil configuration in gospel mode")
    ap.add_argument("-n", "--nickname", default="",
        help="the name peers see, up to 16 letters and digits")

    args = ap.parse_args()

    chat = Chatter(args.config, args.nickname)

    try:
        chat.add_reader(sys.stdin, chat.on_input)
    except (OSError, ValueError):
        sys.exit("this client needs to read from a terminal or a pipe")

    signal.signal(signal.SIGINT, lambda signum, frame: chat.stop())

    chat.prompt()

    while chat.running:
        chat.poll(0.5)

    chat.remove_reader(sys.stdin)
    chat.close()
    sys.stdout.write("\r\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
