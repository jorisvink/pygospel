"""
Gospel chats, driven by the libkyrka python module.

Gospel is the protocol Vigil uses for calls and messages over sanctum
tunnels. This module sends and receives text messages, sends images and with
take_data receives images, files and voice messages, in one-to-one chats, in
topics and in group chats. It also makes and with take_calls takes voice
calls, the only part that needs anything extra, opuslib. It is compatible
with Vigil, and it claims no other ability.

A group is owned by whoever created it and is known by its owner and a
random 64-bit id. The owner sends a roster to every member, everything in a
group rides the one-to-one tunnels as a group frame. Group chat needs the
rosters from restart to restart, so they are kept in a small JSON file, see
roster_cache.

The fastest way in:

    import pygospel

    class Chats(pygospel.GospelChat):
        def on_message(self, msg):
            print("%s: %s" % (msg.where, msg.text))

    chat = Chats(config="gospel.conf", nickname="alice")
    chat.send(0x02, "blessed sanctum")
    chat.run()

Hooks can be plain functions instead of subclass methods:

    chat = pygospel.GospelChat(config="gospel.conf", nickname="alice")
    chat.on_message = lambda msg: print(msg.text)
    chat.run()

One send() reaches all three kinds of chat:

    chat.send(0x02, "hello you")             # one-to-one
    chat.send(group, "hello all")            # every member of a group
    chat.send(topic, "hello here")           # a topic, in a group or not

A chat needs a gospel configuration: a KEK, a cathedral secret, a COSK, a
flock and a device id (the `spi`, 01 to fe). All of it is read from a Vigil
configuration file, so a `mode gospel` config written for Vigil or Covenant
works as-is.

Nothing here opens a network interface. A received message is handed to the
application and acknowledged as soon as it arrives, unless auto_ack is off,
in which case the application calls ack() on the Message once it has kept
it. Rosters, leaves and topic changes are applied and acknowledged by the
library itself, whatever auto_ack says. The one thing written to disk is
the roster cache: the groups we know, their members and their topics, which
a member cannot ask for again.
"""

import os
import re
import stat
import sys
import json
import time
import socket
import struct
import hashlib
import selectors

opuslib = None


class KyrkaMissing(ImportError):
    """
    libkyrka is not on the path.

    pygospel is only the top half of a tunnel: libkyrka is the C extension
    that does the key exchange and the crypto, and it has to be built
    before any of this works.
    """

    def __init__(self):
        super().__init__(
            "the libkyrka python module is required\n"
            "\n"
            "  libkyrka is a C extension, so build vigil-python, which\n"
            "  fetches and patches it for you:\n"
            "\n"
            "      $ git clone https://github.com/jorisvink/vigil-python\n"
            "      $ cd vigil-python && make\n"
            "      $ sudo make install\n"
            "\n"
            "  or point PYTHONPATH at a libkyrka you already built:\n"
            "\n"
            "      $ PYTHONPATH=/path/to/libkyrka/obj/python python3 ...\n")


try:
    import libkyrka
except ImportError:
    raise KyrkaMissing()

__all__ = [
    "Call", "Group", "GospelChat", "GospelConfig", "GospelError",
    "KyrkaMissing", "Message", "Peer", "Quote", "Topic",
    "frame_pack", "frame_unpack", "heartbeat_pack", "heartbeat_unpack",
    "voice_pack", "voice_unpack",
]

#
# The wire. Every chat frame goes out at full size so that a text message,
# an acknowledgement and a heartbeat look the same to whoever watches.
#
#   struct vigil_chat_frame {
#     uint64 id; uint16 len; uint8 type; uint8 data[512];
#   }
#

MESSAGE_MAX = 512
FRAME_SIZE  = 8 + 2 + 1 + MESSAGE_MAX
FRAME_ID    = struct.Struct("!QHB")

# What a frame carries. An id of 0 is reserved, an id of all ones is a
# heartbeat. Roster and leave only go inside a group frame.
TYPE_TEXT       = 1
TYPE_ACK        = 2
TYPE_HEARTBEAT  = 3
TYPE_DATA_ACK   = 4
TYPE_REPLY      = 5
TYPE_TOPIC      = 6
TYPE_TOPIC_TEXT = 7
TYPE_GROUP      = 8
TYPE_ROSTER     = 9
TYPE_LEAVE      = 10

# The features we tell our peers about. DATA follows take_data and the name
# bit follows whether we have a name that verifies, see GospelChat._own_name,
# the rest we always have.
FEATURE_DATA     = 0x01
FEATURE_REPLY    = 0x02
FEATURE_NAME     = 0x04
FEATURE_AVATAR   = 0x08
FEATURE_TOPIC    = 0x10
FEATURE_GROUP    = 0x20
FEATURES         = FEATURE_REPLY | FEATURE_TOPIC | FEATURE_GROUP

NICK_MAX         = 16
INSTANCE_MAX     = 64
SIGNATURE_LEN    = 64
HEARTBEAT_ID     = b"\xff" * 8
HEARTBEAT_UID    = 8
HEARTBEAT_BODY   = struct.Struct("!16sBB")
HEARTBEAT_MIN    = HEARTBEAT_UID + HEARTBEAT_BODY.size
HEARTBEAT_HAVE   = struct.Struct("!Q")
HEARTBEAT_TYPING = struct.Struct("!BQQ")

# A reply carries who wrote the message it answers and that message's hash.
REPLY_HEAD = struct.Struct("!BQ")
REPLY_MAX  = MESSAGE_MAX - REPLY_HEAD.size

# A topic of its own carries its random id, a color and a name, an empty
# name removed it. Its text carries the topic it is in and, like a reply,
# the message it answers.
TOPIC_HEAD      = struct.Struct("!QI")
TOPIC_NAME_MAX  = 32
TOPIC_TEXT_HEAD = struct.Struct("!QBQ")
TOPIC_MAX       = MESSAGE_MAX - TOPIC_TEXT_HEAD.size

# A group frame carries the owner and the random id the group is known by,
# the serial of the roster the sender knows and the type of what it holds.
# A roster carries its state, a bit per member and the name of the group.
GROUP_HEAD      = struct.Struct("!BQIB")
GROUP_MAX       = MESSAGE_MAX - GROUP_HEAD.size
GROUP_REPLY_MAX = GROUP_MAX - REPLY_HEAD.size
GROUP_TOPIC_MAX = GROUP_MAX - TOPIC_TEXT_HEAD.size
GROUP_NAME_MAX  = 32
ROSTER_HEAD     = struct.Struct("!B")
ROSTER_BITS     = 32
GROUP_OPEN      = 0
GROUP_ENDED     = 1

# What a parcel in a topic or a group sets in its kind, the ids follow the
# head, the group before the topic.
DATA_TOPIC = 0x80
DATA_GROUP = 0x40

# Data goes out as chunks, told apart from a frame by their size. The blob
# they carve up starts with a head that says what it is and what it is called.
DATA_IMAGE    = 1
DATA_FILE     = 2
DATA_VOICE    = 3
DATA_AVATAR   = 4
DATA_KINDS    = {DATA_IMAGE: "image", DATA_FILE: "file", DATA_VOICE: "voice"}
AVATAR_NAME   = b"avatar"
DATA_NAME_MAX = 126
DATA_MAX      = 4096 * 1024
DATA_HEAD     = struct.Struct("!BB%ds" % DATA_NAME_MAX)
DATA_ACK_HEAD = struct.Struct("!II")
DATA_ACK_BITS = MESSAGE_MAX - DATA_ACK_HEAD.size
AVATAR_MAX    = 32 * 1024
WIRE_MAX      = DATA_MAX + DATA_HEAD.size
CHUNK_DATA    = 1152
CHUNK_HEAD    = struct.Struct("!QIII")
CHUNK_SIZE    = CHUNK_HEAD.size + CHUNK_DATA
CHUNKS_MAX    = (WIRE_MAX + CHUNK_DATA - 1) // CHUNK_DATA
RXFERS_MAX    = 4
ACK_CHUNKS    = 16

# What a peer that takes no data gets instead, the same words Vigil uses.
DATA_NOTICE = ("I sent you an image, but you are on gospel so you cannot open "
    "it, too bad.")

# Flock domains. Chats, liturgies and calls live in different ones, so the
# same two devices never share a key between a chat and a call. Everything
# in a group rides the one-to-one chat tunnels, there is no key of its own.
CALL_DOMAIN  = 0x0a
FLOCK_DOMAIN = 0x0b
GROUP_DOMAIN = 0x0c

# The group the signaling liturgy runs in, every other one is a chat.
SIGNAL_GROUP    = 0x0000

PEERS_PER_FLOCK = 255
CATHEDRALS_MAX  = 32
SEEN_MAX        = 64

# How far our own id is shifted to make a tunnel id, a 1:1 tunnel between
# device 01 and device 02 is numbered 0x0102 from one side and 0x0201 back.
TUNNEL_SHIFT = 8

# The hops a commixtion tunnel takes, if our configuration asks for one.
COMMIXTION_HOPS = 2

# What Vigil will accept as a nickname.
NICK_RE = re.compile(rb"^[A-Za-z0-9]{2,16}$")

#
# Signed names. Covenant signs the `instance` of a device with the ed25519
# key of the flock and puts the signature in the configuration, together
# with the public half so every device can check what the others claim.
# The cathedrals never see a name, it only travels inside a tunnel.
#
#   m = "COVENANT.NAME" || flock || kek || len(name) || name
#
# The flock is 64-bit big endian, the KEK id and the length are one byte
# each. The KEK id is taken from the tunnel the name arrived on and the
# flock from our own configuration, so a device cannot spend the signed
# name of another device.
#

NAME_LABEL      = b"COVENANT.NAME"
NAME_MSG        = struct.Struct("!QBB")
INSTANCE_RE     = re.compile(rb"^[A-Za-z0-9._\- ]{1,63}$")
NAME_PUBKEY_LEN = 32

# Timings in milliseconds, the same Vigil uses.
HEARTBEAT_INTERVAL     = 12 * 1000
RESEND_INTERVAL        = 5 * 1000
TUNNEL_IDLE            = 60 * 1000
RX_TIMEOUT             = 30 * 1000
MANAGE_INTERVAL        = 1 * 1000
NOTIFY_INTERVAL        = 5 * 1000
PRESENT_EXPIRE         = 9 * 1000
CATHEDRAL_TIMEOUT_INIT = 20 * 1000
CATHEDRAL_TIMEOUT      = 45 * 1000
LITURGY_NOTIFY         = 3 * 1000
P2P_VERIFY             = 30 * 1000
P2P_RETRY              = 30 * 1000
P2P_RETRY_MAX          = 1800 * 1000
P2P_SILENT             = 1 * 1000
HOLEPUNCH              = 10 * 1000
HOLEPUNCH_INTERVAL     = 1 * 1000
STORE_WAIT             = 10 * 1000
DATA_PROBE             = 2 * 1000
DATA_STALL             = 20 * 1000
DATA_WAIT              = 60 * 1000
ACK_DELAY              = 20
RTT_START              = 300

# How a group copy asks for attention when its member is away: all the time
# for five minutes, then one minute out of every ten, twenty, forty, sixty.
GROUP_RETRY_EAGER  = 5 * 60 * 1000
GROUP_RETRY_WINDOW = 60 * 1000
GROUP_RETRY_START  = 5 * 60 * 1000
GROUP_RETRY_MAX    = 60 * 60 * 1000
GROUP_GIVEUP       = 3 * 24 * 60 * 60 * 1000

# Chunks per second, and how many we send in one go.
RATE_START  = 200
RATE_MIN    = 50
RATE_MAX    = 8000
CHUNK_BURST = 48

# How long the loop may sleep in seconds while data is on its way.
BUSY_POLL = 0.01

# Where a Vigil configuration ends up if it does not say.
MTU_DEFAULT = 1408

# A voice frame, which is the same size whether it carries speech, silence or
# a hangup.
#
#   struct vigil_voice_hdr {
#     uint8 type; uint8 rfu; uint16 seq; uint16 length;
#   }
#
VOICE_HEAD     = struct.Struct("!BBHH")
VOICE_PAYLOAD  = 160
VOICE_OPUS_MAX = VOICE_PAYLOAD - VOICE_HEAD.size
VOICE_AUDIO    = 1
VOICE_HANGUP   = 2

# The audio on a call: 16 bit signed mono, in frames of 20 milliseconds.
VOICE_RATE     = 48000
VOICE_SAMPLES  = 960
VOICE_BYTES    = VOICE_SAMPLES * 2
VOICE_INTERVAL = 20
VOICE_LOSS     = 5
VOICE_SILENCE  = bytes(VOICE_BYTES)

# What a call is doing: we dialed, it rings here, we picked up, we want out.
CALL_DIAL    = 1
CALL_RING    = 2
CALL_ANSWER  = 3
CALL_DECLINE = 4

# In milliseconds, these are the ones a call in Vigil lives by.
CALL_CONNECT     = 60 * 1000
CALL_RING_VERIFY = 10 * 1000
CALL_DECLINE_MAX = 5 * 1000
CALL_LINGER      = 1000
CALL_HANGUP_NEXT = 200
CALL_RX_TIMEOUT  = 20 * 1000
CALL_GRACE       = 5 * 1000
CALL_P2P_VERIFY  = 10 * 1000

# Hangups sent at a time, the largest packet of a call, the frames a stalled
# call catches up on and the bytes of audio we are willing to hold.
CALL_HANGUPS   = 3
CALL_MTU_MAX   = 1100
CALL_CATCHUP   = 5
CALL_AUDIO_MAX = 5 * 60 * VOICE_RATE * 2


class GospelError(Exception):
    """Something in a gospel configuration, or on a tunnel, went wrong."""


def _ms():
    return int(time.monotonic() * 1000)


def _fnv1a(data):
    """The 64 bit FNV-1a hash Vigil uses to spot a message it already had."""

    hash = 0xcbf29ce484222325

    for byte in data:
        hash ^= byte
        hash = (hash * 0x100000001b3) & 0xffffffffffffffff

    return hash


def _avatar_hash(data):
    """The hash of an avatar in a heartbeat, 0 means none."""

    return _fnv1a(data) or 1


def _cache_path():
    """The vigil-python state directory, where the caches live."""

    base = os.environ.get("XDG_STATE_HOME")

    if not base:
        base = os.path.expanduser("~/.local/state")

    return os.path.join(base, "vigil-python")


def _quote_hash(data):
    """The first eight bytes of the SHA-256 of a media type, LF and text."""

    return struct.unpack("!Q", hashlib.sha256(b"\n" + data).digest()[:8])[0]


def _normalize(data):
    """Replace what Vigil replaces: control codes and broken UTF-8."""

    out = bytearray(data)
    idx = 0
    end = len(out)

    while idx < end:
        head = out[idx]

        if head < 0x80:
            if head < 0x20 and head not in (0x0a, 0x09):
                out[idx] = 0x3f
            idx += 1
            continue

        if (head & 0xe0) == 0xc0:
            need, minimum, cp = 1, 0x80, head & 0x1f
        elif (head & 0xf0) == 0xe0:
            need, minimum, cp = 2, 0x800, head & 0x0f
        elif (head & 0xf8) == 0xf0:
            need, minimum, cp = 3, 0x10000, head & 0x07
        else:
            out[idx] = 0x3f
            idx += 1
            continue

        if need >= end - idx:
            out[idx] = 0x3f
            idx += 1
            continue

        off = 1

        while off <= need:
            if (out[idx + off] & 0xc0) != 0x80:
                break
            cp = (cp << 6) | (out[idx + off] & 0x3f)
            off += 1

        if off <= need or cp < minimum or cp > 0x10ffff or \
            0xd800 <= cp <= 0xdfff:
            out[idx] = 0x3f
            idx += 1
            continue

        idx += need + 1

    return bytes(out)


def image_type(data):
    """The kind of image these bytes hold if every Vigil can show it."""

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"

    return None


def _data_name_valid(raw):
    """Whether these bytes are a plain file name Vigil will accept."""

    if not raw or len(raw) > DATA_NAME_MAX:
        return False

    if raw[:1] == b".":
        return False

    for byte in raw:
        if byte < 0x20 or byte == 0x7f or byte in b"/\\":
            return False

    return True


def _data_name(name):
    """The name as bytes, or an error if Vigil would not accept it."""

    if not isinstance(name, str):
        raise GospelError("an image name is a str")

    raw = _normalize(name.encode("utf-8"))

    if not _data_name_valid(raw):
        raise GospelError("%r is not a plain file name of 1 to %d bytes"
            % (name, DATA_NAME_MAX))

    return raw


def _mentions(text, names):
    """An @ of one of the given names, which is how Vigil spells a mention."""

    for name in names:
        if re.search(r"(?<![A-Za-z0-9_\-])@%s(?![A-Za-z0-9_\-])"
            % re.escape(name), text, re.IGNORECASE):
            return True

    return False


def name_message(flock, kek, name):
    """
    The bytes Covenant signed for a name: the label, the flock, the KEK id
    of the device and the name itself, prefixed by its length.
    """

    if isinstance(name, str):
        name = name.encode("utf-8")

    return NAME_LABEL + NAME_MSG.pack(flock, kek, len(name)) + name


def _instance_valid(name):
    """Whether this is a name Vigil would put in a configuration."""

    return bool(INSTANCE_RE.match(name))


class _Verifier:
    """
    The ed25519 check, from whichever library is around.

    A signed name is only worth showing once it verifies, so if nothing is
    installed to check one we say so and show no names at all rather than
    showing a name somebody picked for themselves.
    """

    fn = None
    why = "not looked yet"
    looked = False

    @classmethod
    def get(cls):
        if cls.looked:
            return cls.fn

        cls.looked = True

        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import \
                Ed25519PublicKey

            def verify(signature, message, pubkey):
                try:
                    Ed25519PublicKey.from_public_bytes(pubkey).verify(
                        signature, message)
                    return True
                except Exception:
                    return False

            cls.fn = verify
            cls.why = ""
        except ImportError:
            try:
                import nacl.signing

                def verify(signature, message, pubkey):
                    try:
                        nacl.signing.VerifyKey(pubkey).verify(message,
                            signature)
                        return True
                    except Exception:
                        return False

                cls.fn = verify
                cls.why = ""
            except ImportError:
                cls.fn = None
                cls.why = ("no ed25519 verifier, install 'cryptography' or "
                    "'PyNaCl' to check signed names")

        return cls.fn

    @classmethod
    def reason(cls):
        cls.get()

        return cls.why


def voice_pack(vtype, seq=0, opus=b""):
    """A voice frame, padded to the size every one of them has."""

    if len(opus) > VOICE_OPUS_MAX:
        raise GospelError("a voice frame carries at most %d bytes"
            % VOICE_OPUS_MAX)

    frame = VOICE_HEAD.pack(vtype, 0, seq, len(opus)) + opus

    return frame.ljust(VOICE_PAYLOAD, b"\x00")


def voice_unpack(buf):
    """The type, sequence and opus of a voice frame, None if it is not one."""

    if len(buf) != VOICE_PAYLOAD:
        return None

    vtype, _, seq, length = VOICE_HEAD.unpack_from(buf)

    if length > VOICE_OPUS_MAX:
        return None

    return vtype, seq, bytes(buf[VOICE_HEAD.size:VOICE_HEAD.size + length])


def frame_pack(msgid, ftype, payload=b"", length=None):
    """
    Build one full-size chat frame, the way Vigil puts it on the wire.

    msgid is an integer or eight raw bytes, length defaults to the payload
    size and the payload is padded out to a whole frame.
    """

    if length is None:
        length = len(payload)

    if isinstance(msgid, int):
        msgid = struct.pack("!Q", msgid)

    if len(msgid) != 8:
        raise GospelError("a frame id is eight bytes")

    if len(payload) > MESSAGE_MAX:
        raise GospelError("a frame carries at most %d bytes" % MESSAGE_MAX)

    return (msgid + struct.pack("!HB", length & 0xffff, ftype) +
        payload.ljust(MESSAGE_MAX, b"\x00"))


def frame_unpack(buf):
    """Split a chat frame into its id, length, type and payload."""

    if len(buf) != FRAME_SIZE:
        raise GospelError("a chat frame is %d bytes" % FRAME_SIZE)

    msgid, length, ftype = FRAME_ID.unpack_from(buf, 0)

    return msgid, length, ftype, buf[FRAME_ID.size:]


def heartbeat_pack(uid, nickname, typing, features=FEATURES,
    instance=b"", signature=b"", avatar_have=0, typing_owner=0,
    typing_group=0, typing_topic=0):
    """Build a heartbeat frame, which carries no length of its own."""

    nick = nickname.encode("utf-8")[:NICK_MAX].ljust(NICK_MAX, b"\x00")
    body = uid + HEARTBEAT_BODY.pack(nick, 1 if typing else 0, features)
    body += instance.ljust(INSTANCE_MAX, b"\x00")
    body += signature.ljust(SIGNATURE_LEN, b"\x00")
    body += HEARTBEAT_HAVE.pack(avatar_have)
    body += HEARTBEAT_TYPING.pack(typing_owner, typing_group, typing_topic)

    return frame_pack(HEARTBEAT_ID, TYPE_HEARTBEAT, body, 0)


def heartbeat_unpack(payload):
    """Take what a heartbeat says, as far as the payload reaches."""

    uid = payload[:HEARTBEAT_UID]
    nick, typing, features = HEARTBEAT_BODY.unpack_from(payload, HEARTBEAT_UID)
    instance = signature = b""
    avatar_have = 0
    typing_owner = 0
    typing_group = typing_topic = 0
    off = HEARTBEAT_MIN

    if len(payload) >= off + INSTANCE_MAX + SIGNATURE_LEN:
        instance = payload[off:off + INSTANCE_MAX]
        off += INSTANCE_MAX
        signature = payload[off:off + SIGNATURE_LEN]
        off += SIGNATURE_LEN

        if len(payload) >= off + HEARTBEAT_HAVE.size:
            avatar_have = HEARTBEAT_HAVE.unpack_from(payload, off)[0]
            off += HEARTBEAT_HAVE.size

        if len(payload) >= off + HEARTBEAT_TYPING.size:
            typing_owner, typing_group, typing_topic = \
                HEARTBEAT_TYPING.unpack_from(payload, off)

    return (uid, nick, bool(typing), features, instance, signature,
        avatar_have, typing_owner, typing_group, typing_topic)


class GospelConfig:
    """
    A parsed Vigil configuration, keeping what a text chat needs.

    Use load() with a path or parse() with the contents of a file. Options
    this module has no use for (routes, dns, tunnel addresses) are read and
    ignored.
    """

    def __init__(self):
        self.mode = "gospel"
        self.instance = ""
        self.spi = 0
        self.kek = b""
        self.mtu = MTU_DEFAULT
        self.shroud = False
        self.p2p = True
        self.commixtion = False
        self.group = 0x0001
        self.cathedral_host = ""
        self.cathedral_port = 0
        self.cathedral_nat_port = 0
        self.cathedral_id = 0
        self.cathedral_flock = 0
        self.cathedral_secret = b""
        self.cathedral_cosk = b""
        self.name_pubkey = b""
        self.name_signature = b""

    @classmethod
    def load(cls, path):
        """Read a Vigil configuration from a file."""

        with open(path, "rb") as f:
            return cls.parse(f.read())

    @classmethod
    def parse(cls, data):
        """Parse a Vigil configuration held in a string or in bytes."""

        if isinstance(data, (bytes, bytearray)):
            data = data.decode("utf-8", "replace")

        cfg = cls()
        version = 0

        for line in data.split("\n"):
            line = line.strip().rstrip("\r").strip()

            if line == "" or line.startswith("#"):
                continue

            if not re.match(r"\S+\s+\S", line):
                raise GospelError("option is missing a value: %s" % line)

            key, value = line.split(None, 1)
            value = value.strip()

            if version == 0:
                if key != "vigil":
                    raise GospelError("not a vigil configuration")
                if not value.isdigit() or int(value) == 0:
                    raise GospelError("not a vigil configuration")
                if int(value) != 1:
                    raise GospelError("unsupported configuration version %s"
                        % value)
                version = 1
                continue

            cfg._option(key, value)

        if version == 0:
            raise GospelError("not a vigil configuration")

        cfg._validate()

        return cfg

    def _option(self, key, value):
        try:
            if key == "mode":
                if value not in ("gospel", "voice"):
                    raise GospelError("mode is '%s', this is not gospel",
                        value)
                self.mode = "gospel"
            elif key == "instance":
                self.instance = value
            elif key == "spi":
                self.spi = int(value, 16)
            elif key == "kek":
                self.kek = self._hex(key, value, 32)
            elif key == "mtu":
                self.mtu = MTU_DEFAULT if value == "auto" else int(value)
            elif key == "shroud":
                self.shroud = self._yesno(key, value)
            elif key == "p2p":
                self.p2p = self._yesno(key, value)
            elif key == "cathedral_commixtion":
                self.commixtion = self._yesno(key, value)
            elif key == "liturgy_group":
                self.group = int(value, 16)
            elif key == "cathedral":
                host, _, port = value.rpartition(":")
                self.cathedral_host = host
                self.cathedral_port = int(port)
            elif key == "cathedral_nat_port":
                self.cathedral_nat_port = int(value)
            elif key == "cathedral_id":
                self.cathedral_id = int(value, 16)
            elif key == "cathedral_flock":
                self.cathedral_flock = int(value, 16)
            elif key == "cathedral_secret":
                self.cathedral_secret = self._hex(key, value, 32)
            elif key == "cathedral_cosk":
                self.cathedral_cosk = self._hex(key, value, 64)
            elif key == "name_pubkey":
                self.name_pubkey = bytes.fromhex(value)
            elif key == "name_signature":
                self.name_signature = bytes.fromhex(value)
            # Anything else is not ours to fail on.
        except ValueError:
            raise GospelError("%s has an invalid value '%s'" % (key, value))

    @staticmethod
    def _hex(key, value, length):
        if len(value) != length * 2:
            raise GospelError("%s must be %d hex characters"
                % (key, length * 2))

        try:
            return bytes.fromhex(value)
        except ValueError:
            raise GospelError("%s is not valid hex" % key)

    @staticmethod
    def _yesno(key, value):
        if value == "yes":
            return True
        if value == "no":
            return False

        raise GospelError("invalid %s option '%s', accepted: yes|no"
            % (key, value))

    def _validate(self):
        if not 1 <= self.spi < PEERS_PER_FLOCK:
            raise GospelError("spi must be between 01 and %02x"
                % (PEERS_PER_FLOCK - 1))
        if len(self.kek) != 32:
            raise GospelError("no kek was configured")
        if len(self.cathedral_secret) != 32:
            raise GospelError("no cathedral_secret was configured")
        if len(self.cathedral_cosk) != 64:
            raise GospelError("no cathedral_cosk was configured")
        if self.cathedral_flock == 0:
            raise GospelError("no cathedral_flock was configured")
        if self.cathedral_id == 0:
            raise GospelError("no cathedral_id was configured")
        if not self.cathedral_host or self.cathedral_port == 0:
            raise GospelError("no cathedral was configured")
        if self.mtu < 576 or self.mtu > 1500:
            raise GospelError("mtu %d is out of range" % self.mtu)
        if not 0 <= self.group < 0xffff:
            raise GospelError("liturgy_group must be below ffff")


class Quote:
    """Points at the message a reply answers: who wrote it, and its hash."""

    __slots__ = ("author", "hash")

    def __init__(self, author=0, hash=0):
        self.author = author
        self.hash = hash

    def __bool__(self):
        return self.hash != 0

    def __repr__(self):
        return "Quote(author=%02x, hash=%016x)" % (self.author, self.hash)


class Message:
    """
    One text message, either one that arrived or one we are holding.

    Attributes:
        text        the message, as a str
        peer        the device id it came from or goes to, 01 .. fe
        group       the Group it belongs to, or None
        topic       the Topic it is in, or None
        ref         a token of your choosing that identifies the message
                    back to you in on_sent and on_delivered
        id          the wire id, only meaningful on the tunnel it rode
        hash        the digest of the text, what a reply points at
        name        the file name if this carries data, else None
        media       what the data is: image, file or voice, else None
        data        the bytes that arrived, handed to on_data
        quote       the Quote this message answers, or None; its author is a
                device id, ours if we wrote the message being answered
        author      who wrote it: our own spi, or the peer that sent it
        ts          when we saw it, in seconds since the epoch
        delivered   whether the peer has stored it
        mentions_me whether the text names us with an @
    """

    __slots__ = ("text", "peer", "group", "topic", "ref", "id", "hash",
        "quote", "author", "ts", "delivered", "name", "media", "data",
        "_chat", "_ack")

    def __init__(self, text="", peer=0, group=None, topic=None, ref=0,
        quote=None, author=None):
        self.text = text
        self.peer = peer
        self.group = group
        self.topic = topic
        self.ref = ref
        self.id = 0
        self.hash = _quote_hash(text.encode("utf-8")) if text else 0
        self.quote = quote
        self.author = peer if author is None else author
        self.ts = time.time()
        self.delivered = False
        self.name = None
        self.media = None
        self.data = None
        self._chat = None
        self._ack = None

    @property
    def where(self):
        """A short label of where this lives: '02', a group, a topic."""

        if self.topic is not None:
            return self.topic.where

        if self.group is not None:
            return self.group.where

        return "%02x" % self.peer

    @property
    def mentions_me(self):
        if self._chat is None:
            return False

        return _mentions(self.text, self._chat._mention_names())

    def ack(self):
        """
        Acknowledge this message once you have kept it. Only does anything
        when the chat runs with auto_ack turned off.
        """

        entry = self._ack

        if entry is None:
            return

        tunnel, slot = entry

        if slot.token == 0:
            return

        slot.token = 0
        slot.msg = None
        tunnel.send_ack(slot.msgid)

    def __repr__(self):
        return "Message(%s: %r)" % (self.where, self.text)


class Topic:
    """
    A chat of its own inside a one-to-one chat or a group.

    Either side of a one-to-one chat sets one up, in a group only the owner
    can; every member can write in it. Attributes:

        id      the random 64-bit id it is known by
        name    what it shows as, empty after a removal
        color   0xRRGGBB, chosen by whoever set it up
        peer    the device its chat belongs to, or None in a group
        group   the Group it is under, or None in a one-to-one chat
    """

    __slots__ = ("chat", "id", "name", "color", "peer", "group")

    def __init__(self, chat, id, name="", color=0, peer=None, group=None):
        self.chat = chat
        self.id = id
        self.name = name
        self.color = color
        self.peer = peer
        self.group = group

    @property
    def where(self):
        if self.group is not None:
            return "%s#%016x" % (self.group.where, self.id)

        return "%02x#%016x" % (self.peer, self.id)

    def send(self, text, ref=None):
        return self.chat.send(self, text, ref)

    def reply(self, text, to, ref=None):
        return self.chat.reply(self, text, to, ref)

    def typing(self, on):
        self.chat.typing(on, self)

    def __repr__(self):
        return "Topic(%s, %r)" % (self.where, self.name)


class Group:
    """
    A group chat, known by its owner and a random 64-bit id.

    The owner decides the members and the name and sends the roster around;
    everyone else knows the group through the rosters that arrive. Members
    is the set of device ids in the roster, our own included when it is
    there. Attributes:

        owner    the device that set the group up
        id       the random id the owner gave it
        serial   the serial of the roster we last heard of
        name     what the owner called it last
        state    open, ended, left or removed
        members  the device ids the roster lists
        topics   its topics, by id

    A group that ended, that we left or that removed us freezes: nothing
    can be sent in it anymore.
    """

    __slots__ = ("chat", "owner", "id", "serial", "name", "state",
        "members", "topics", "stale")

    def __init__(self, chat, owner, id, serial=0, name="", state="open",
        members=()):
        self.chat = chat
        self.owner = owner
        self.id = id
        self.serial = serial
        self.name = name
        self.state = state
        self.members = set(members)
        self.topics = {}
        self.stale = set()

    @property
    def owned(self):
        """Whether we are the owner, the only one that can change this."""

        return self.owner == self.chat.spi

    @property
    def key(self):
        return (self.owner, self.id)

    @property
    def where(self):
        return "g%02x%016x" % (self.owner, self.id)

    @property
    def others(self):
        """The members we can send to, ourselves left out."""

        return sorted(self.members - {self.chat.spi})

    def send(self, text, ref=None, topic=None):
        return self.chat.send(self, text, ref, topic=topic)

    def reply(self, text, to, ref=None, topic=None):
        return self.chat.reply(self, text, to, ref, topic=topic)

    def typing(self, on, topic=None):
        self.chat.typing(on, self if topic is None else topic)

    def __repr__(self):
        return "Group(%s, %r, %d)" % (self.where, self.name, self.serial)


def _roster_bits(members):
    """The roster a wire carries for these device ids."""

    bits = bytearray(ROSTER_BITS)

    for id in members:
        if 0 < id < PEERS_PER_FLOCK:
            bits[id // 8] |= 1 << (id % 8)

    return bytes(bits)


def _roster_members(bits):
    """The device ids a roster's bits list."""

    return set(id for id in range(1, PEERS_PER_FLOCK)
        if id < len(bits) * 8 and bits[id // 8] & (1 << (id % 8)))


class Peer:
    """
    A device in our flock, as far as this chat knows it.

    Attributes:
        id        its device id
        nick      the nickname it last sent, chosen by it and checked by no
                  one, or "" if it sent nothing worth showing
        name      the name Covenant signed for it, once that verifies;
                  empty if it has no name or if we could not check one
        present   it told the cathedral it is around
        member    it is in one of our groups
        online    a live tunnel reaches it right now
        typing    it said it is typing
        opened    you marked its chat open, so we keep signaling it
        link      how we reach it: none, connecting, relay or p2p
        topics    its one-to-one topics, by id
        avatar    the bytes it last sent us as its picture, None if it has
                  none or has taken it away
    """

    def __init__(self, chat, id):
        self.id = id
        self.nick = ""
        self.name = ""
        self.signed = False
        self._dirty = False
        self.present = False
        self.typing = False
        self.typing_out = False
        self.typed_topic = 0
        self.typed_where = None
        self.opened = False
        self.pushed = 0
        self.active = 0
        self.outbox = []
        self.tunnel = None
        self.topics = {}
        self.avatar = None
        self._chat = chat

    @property
    def member(self):
        """Whether one of our open groups lists this device."""

        for group in self._chat.groups.values():
            if group.state == "open" and self.id in group.members:
                return True

        return False

    @property
    def avatar(self):
        return self._avatar

    @avatar.setter
    def avatar(self, data):
        self._avatar = data
        self.avatar_held = 0 if data is None else _avatar_hash(data)

    @property
    def best_name(self):
        """What a user should call this peer: its name, its nick, its id."""

        return self.name or self.nick or "%02x" % self.id

    @property
    def online(self):
        return self._chat.tunnel_online(self.id)

    @property
    def link(self):
        return self._chat.link(self.id)

    def set_nick(self, nick):
        """Record a nickname, to be reported once the heartbeat is read."""

        if self.nick == nick:
            return False

        self.nick = nick
        self._dirty = True

        return True

    def set_name(self, name, signed):
        """
        Take the name a peer now goes under. signed tells us whether the
        flock key actually backed it up, which is the only kind of name a
        user should be shown as more than a nickname.
        """

        if self.name == name and self.signed == signed:
            return False

        self.name = name
        self.signed = signed
        self._dirty = True

        return True

    def report_name(self):
        """Tell the application once what a peer is now called."""

        if not self._dirty:
            return

        self._dirty = False
        self._chat._emit("on_name", self)

    def open(self):
        self._chat.open(self.id)

    def send(self, text, ref=None):
        return self._chat.send(self.id, text, ref)

    def __repr__(self):
        return "Peer(%02x, %r)" % (self.id, self.best_name)


class _Seen:
    """
    One slot of the small table that drops duplicated messages.

    A token of zero means the message is acked and we are done with it,
    anything else means we handed it to the application and are waiting for
    it to say it kept the message. A held slot came in for a group whose
    roster had not arrived yet: it waits for that, acked nothing.
    """

    __slots__ = ("msgid", "hash", "size", "token", "age", "msg", "hold")

    def __init__(self):
        self.msgid = 0
        self.hash = 0
        self.size = 0
        self.token = 0
        self.age = 0
        self.msg = None
        self.hold = None


class _GTag:
    """What a held message says about its group on the wire."""

    __slots__ = ("kind", "owner", "id", "serial", "state", "bits")

    def __init__(self, kind, owner, id, serial, state=None, bits=None):
        self.kind = kind
        self.owner = owner
        self.id = id
        self.serial = serial
        self.state = state
        self.bits = bits


class _Held:
    """A message we hold for a peer until its copy has been acked."""

    __slots__ = ("ref", "text", "quote", "blob", "name", "msgid", "age",
        "pending", "sent", "group", "topic", "tally", "internal",
        "since", "signal", "retry", "backoff", "delivered")

    def __init__(self, ref, text, quote=None, blob=None, name=None):
        self.ref = ref
        self.text = text
        self.quote = quote
        self.blob = blob
        self.name = name
        self.msgid = 0
        self.age = 0
        self.pending = False
        self.sent = False
        self.group = None
        self.topic = None
        self.tally = None
        self.internal = False
        self.since = _ms()
        self.signal = 0
        self.retry = 0
        self.backoff = 0
        self.delivered = False


class _Xfer:
    """How far along a held blob is on its way to the peer of a tunnel."""

    __slots__ = ("held", "count", "acked", "sent", "base", "next", "scan",
        "done", "probe", "tick", "last_ack", "rtt", "rtt_min", "rate",
        "credit")

    def __init__(self, held, now):
        self.held = held
        self.count = (len(held.blob) + CHUNK_DATA - 1) // CHUNK_DATA
        self.acked = bytearray(self.count)
        self.sent = [0] * self.count
        self.base = 0
        self.next = 0
        self.scan = 0
        self.done = False
        self.probe = 0
        self.tick = now
        self.last_ack = now
        self.rtt = RTT_START
        self.rtt_min = 0
        self.rate = RATE_START
        self.credit = 0

    def restart(self, now):
        self.acked = bytearray(self.count)
        self.sent = [0] * self.count
        self.base = 0
        self.next = 0
        self.credit = 0
        self.rtt_min = 0
        self.rtt = RTT_START
        self.rate = RATE_START
        self.last_ack = now

    def pick(self, now):
        """The next chunk to send, an old one first, None if there is none."""

        rto = self.rtt + self.rtt // 2 + 30

        while self.scan < self.next:
            idx = self.scan
            self.scan += 1

            if not self.acked[idx] and now - self.sent[idx] >= rto:
                return idx

        if self.next >= self.count:
            return None

        flight = (self.rate * self.rtt * 2) // 1000 + CHUNK_BURST

        if self.next - self.base >= flight:
            return None

        self.next += 1

        return self.next - 1

    def pace(self, rtt):
        """Adjust the rate to the round trip time we just saw."""

        if self.rtt_min == 0 or rtt < self.rtt_min:
            self.rtt_min = rtt

        self.rtt = (self.rtt * 7 + rtt) // 8

        if rtt <= self.rtt_min + self.rtt_min // 4 + 10:
            self.rate = min(self.rate + self.rate // 8 + 8, RATE_MAX)
        elif rtt > self.rtt_min * 2 + 20:
            self.rate = max(self.rate - self.rate // 8, RATE_MIN)


class _Rxfer:
    """A blob a peer is sending us, as far as it got."""

    __slots__ = ("msgid", "size", "count", "data", "have", "got", "base",
        "latest", "last", "ack_due", "unacked")

    def __init__(self, msgid, size, count, now):
        self.msgid = msgid
        self.size = size
        self.count = count
        self.data = bytearray(size)
        self.have = bytearray(count)
        self.got = 0
        self.base = 0
        self.latest = 0
        self.last = now
        self.ack_due = 0
        self.unacked = 0


class _Tally:
    """How many members of a group still owe us an ack for one message."""

    __slots__ = ("ref", "group", "pending", "acked", "report")

    def __init__(self, ref, group):
        self.ref = ref
        self.group = group
        self.pending = 0
        self.acked = 0
        self.report = False


class _Cathedral:
    """One cathedral a single context uses, and how well it is treating us."""

    __slots__ = ("addr", "last", "alive", "timeout")

    def __init__(self, addr, timeout=CATHEDRAL_TIMEOUT_INIT):
        self.addr = addr
        self.last = _ms()
        self.alive = False
        self.timeout = timeout

    def __repr__(self):
        return "Cathedral(%s:%d)" % self.addr


class _Liturgy:
    """
    A libkyrka context that only ever talks to a cathedral.

    The signaling liturgy tells us which peers are around and lets us say
    which peers we want; the presence liturgy puts us in the list Vigil
    shows for a liturgy_group.
    """

    def __init__(self, chat, group, remembrance, domain=GROUP_DOMAIN):
        self.chat = chat
        self.group = group
        self.domain = domain
        self.remembrance = remembrance
        self.sock = chat._new_socket()
        self.ctx = chat._new_context(self, kek=False)
        self.cathedral = _Cathedral(chat.cathedrals[0],
            CATHEDRAL_TIMEOUT_INIT if remembrance else CATHEDRAL_TIMEOUT)
        self.addr = self.cathedral.addr
        self.source = None
        self.alive = False
        self.last = 0
        self.updated = 0
        self.notify = 0
        self.want = None
        self.closed = False

        chat._register(self.sock, self)

    def configure(self):
        self.ctx.cathedral_configure(**self.chat._cathedral_cfg(
            self, self.chat.spi, self.group,
            self.chat.flock | self.domain, self.remembrance, 0))

    def signal(self, want):
        """
        Tell the cathedral which peers we are interested in, want being a
        KYRKA_PEERS_PER_FLOCK byte array, or None for everyone.
        """

        now = _ms()
        want = None if want is None else bytes(want)

        # Inside our own notify window a liturgy is only worth sending
        # again if what we want has actually changed.
        if self.notify != 0 and now < self.notify and self.want == want:
            return

        self.updated = now
        self.notify = now + LITURGY_NOTIFY
        self.want = want

        self.chat._liturgy(self.ctx, want)

    def poll_all(self):
        """Ask the cathedral about the whole flock, as presence does."""

        self.signal(None)

    def check(self, now):
        """Drop to another cathedral if this one stopped answering us."""

        if (now - self.cathedral.last) <= self.cathedral.timeout:
            return

        was = self.cathedral.alive

        self.cathedral.alive = False
        self.cathedral.timeout = CATHEDRAL_TIMEOUT
        self.last = 0

        if was and self is self.chat.signaling:
            for target in self.chat.peers.values():
                target.present = False
            self.chat._emit("on_offline")

        self.chat._cathedral_pick(self.cathedral)

    def close(self):
        if self.closed:
            return

        self.closed = True
        self.chat._forget(self)


class _Link:
    """
    A libkyrka context with its own socket to one peer, and the path to it:
    relayed through a cathedral, or direct when the cathedral says we can
    try that. A chat tunnel and a call are both one of these.
    """

    VERIFY = P2P_VERIFY

    def __init__(self, chat, addr=None, mtu=None):
        self.chat = chat
        self.sock = chat._new_socket()
        self.ctx = chat._new_context(self, kek=True, mtu=mtu)

        self.cathedral = _Cathedral(addr or chat.cathedrals[0])
        self.addr = self.cathedral.addr
        self.source = None
        self.online = 0
        self.last_rx = 0

        self.next_heartbeat = 0
        self.next_notify = 0
        self.next_manage = 0

        self.holepunch = 0
        self.p2p_addr = None
        self.p2p_failed = None
        self.p2p_rx = 0
        self.p2p_verify = 0
        self.p2p_retry = 0
        self.p2p_backoff = 0
        self.closed = False

        chat._register(self.sock, self)

    @property
    def relay(self):
        return self.addr == self.cathedral.addr

    def hops(self):
        """Commixtion rides the shroud, so it needs the shroud turned on."""

        if self.chat.commixtion and self.chat.shroud:
            return COMMIXTION_HOPS

        return 0

    def send_frame(self, data):
        shroud = libkyrka.KYRKA_PACKET_SHROUD_CATHEDRAL if self.relay \
            else libkyrka.KYRKA_PACKET_SHROUD_PEER

        return self.chat._heaven_input(self.ctx, data, shroud)

    def upkeep(self, now):
        """The cathedral, the path and the keys, whatever else we carry."""

        self._cathedral_check(now)

        if self.p2p_verify != 0 and now >= self.p2p_verify:
            self._p2p_fail()

        if now >= self.next_notify:
            self.next_notify = now + NOTIFY_INTERVAL
            self.chat._notify(self.ctx)

            if self.chat.p2p:
                self.chat._nat_detection(self.ctx)

        if now >= self.next_manage:
            self.next_manage = now + MANAGE_INTERVAL
            self.chat._manage(self.ctx)

    def went_online(self):
        pass

    #
    # Working out where to send things.
    #

    def _cathedral_check(self, now):
        if (now - self.cathedral.last) <= self.cathedral.timeout:
            return

        if self.cathedral.alive:
            self.cathedral.alive = False

        relayed = self.relay

        self.chat._cathedral_pick(self.cathedral)
        self.next_notify = 0

        if relayed:
            self.addr = self.cathedral.addr

    def _follow_p2p(self):
        """Traffic that did not come from the cathedral is a path to use."""

        if not self.chat.p2p or self.source is None:
            return

        if self.source == self.addr:
            self.p2p_backoff = 0
            self.p2p_rx = _ms()
            self.p2p_verify = 0
            self.p2p_retry = 0
            return

        if not self.relay or self.source != self.p2p_addr:
            return

        self.addr = self.source
        self.p2p_rx = _ms()
        self.p2p_retry = 0
        self.p2p_verify = _ms() + self.VERIFY
        self.holepunch = _ms() + HOLEPUNCH
        self.next_heartbeat = _ms()

        self.chat._p2p_active(self.ctx, 1)

    def _abandon_p2p(self):
        if self.relay or self.p2p_verify != 0:
            return

        if (_ms() - self.p2p_rx) < P2P_SILENT:
            return

        self._p2p_fail()

    def _p2p_fail(self):
        if self.p2p_backoff == 0:
            self.p2p_backoff = P2P_RETRY
        else:
            self.p2p_backoff = min(self.p2p_backoff * 2, P2P_RETRY_MAX)

        self.p2p_verify = 0
        self.p2p_retry = _ms() + self.p2p_backoff
        self.p2p_failed = self.addr
        self.addr = self.cathedral.addr

        self.chat._p2p_active(self.ctx, 0)


class _Tunnel(_Link):
    """
    A chat tunnel to one peer. Everything for or from a peer rides this one
    tunnel, group frames and topics included; a group is a wrapper, not a
    path of its own.
    """

    def __init__(self, chat, peer):
        super().__init__(chat)

        self.peer = peer

        self.local_uid = os.urandom(8)
        self.remote_uid = None
        self.next_msgid = 1

        self.greeted = False
        self.heard = False
        self.features = 0
        self.typed_sent = (False, 0, 0, 0)

        self.sendq = []
        self.xfer = None
        self.rxfer = None
        self.avatar = None
        self.avatar_serial = 0
        self.avatar_have = 0
        self.seen = [_Seen() for _ in range(SEEN_MAX)]
        self.seen_next = 0

        peer.tunnel = self

        # Whatever we were already holding for this peer gets an id here.
        for held in peer.outbox:
            if not held.pending:
                self._queue(held)

    def configure(self):
        self.ctx.cathedral_configure(**self.chat._cathedral_cfg(
            self, (self.chat.spi << TUNNEL_SHIFT) | self.peer.id,
            0, self.chat.flock | FLOCK_DOMAIN, False, self.hops()))

    @property
    def alive(self):
        if not self.online:
            return False

        return (_ms() - self.last_rx) < RX_TIMEOUT

    def went_online(self):
        self.chat._emit("on_peer", self.peer)

    #
    # Getting things out.
    #

    def _queue(self, held):
        """Give a held message an id on this tunnel and put it in line."""

        if held.pending:
            return

        held.msgid = self.next_msgid
        self.next_msgid += 1

        # A blob leaves as chunks, see _xfer_run().
        if held.blob is not None:
            held.age = _ms()
            return

        # Due right away, _resend() decides when its turn has come.
        held.age = 0

    def send_heartbeat(self):
        typed = self.chat._typing_state(self.peer.id)

        self.greeted = True
        self.typed_sent = typed
        self.next_heartbeat = _ms() + (HOLEPUNCH_INTERVAL
            if _ms() < self.holepunch else HEARTBEAT_INTERVAL)

        return self.send_frame(heartbeat_pack(self.local_uid,
            self.chat.nickname, typed[0], self.chat.features,
            self.chat.name_instance, self.chat.name_proof,
            self.peer.avatar_held, typed[1], typed[2], typed[3]))

    def send_ack(self, msgid):
        return self.send_frame(frame_pack(msgid, TYPE_ACK))

    def transmit(self, held):
        """
        Put one held message on the wire. A peer that does not take topics
        gets an empty text for a topic and the text alone for its messages,
        a peer that does not take groups gets an empty text for anything
        in one, exactly like Vigil sends them.
        """

        data = held.text.encode("utf-8")
        held.age = _ms()

        if held.group is not None:
            if not self.features & FEATURE_GROUP:
                self.send_frame(frame_pack(held.msgid, TYPE_TEXT))
                return

            self.send_frame(frame_pack(held.msgid, TYPE_GROUP,
                self._group_payload(held, data)))
            return

        if held.topic is not None and held.topic[1] != 0:
            if not self.features & FEATURE_TOPIC:
                self._transmit_degraded(held, data)
                return

            if held.topic[0]:
                body = TOPIC_HEAD.pack(held.topic[1], held.topic[2]) + data
                self.send_frame(frame_pack(held.msgid, TYPE_TOPIC, body))
            else:
                author, hash = self._quote_wire(held)
                body = TOPIC_TEXT_HEAD.pack(held.topic[1], author, hash) + data
                self.send_frame(frame_pack(held.msgid, TYPE_TOPIC_TEXT, body))
            return

        if held.quote is not None and held.quote.hash != 0 and \
            (self.features & FEATURE_REPLY):
            self.send_frame(frame_pack(held.msgid, TYPE_REPLY,
                REPLY_HEAD.pack(*self._quote_wire(held)) + data))
        else:
            self.send_frame(frame_pack(held.msgid, TYPE_TEXT, data))

    def _transmit_degraded(self, held, data):
        if held.topic[0]:
            self.send_frame(frame_pack(held.msgid, TYPE_TEXT))
            return

        author, hash = self._quote_wire(held)

        if hash != 0 and self.features & FEATURE_REPLY:
            self.send_frame(frame_pack(held.msgid, TYPE_REPLY,
                REPLY_HEAD.pack(author, hash) + data))
        else:
            self.send_frame(frame_pack(held.msgid, TYPE_TEXT, data))

    def _quote_wire(self, held):
        """The quote as the wire wants it: an author of 0 in the API is us."""

        if held.quote is None:
            return (0, 0)

        if held.quote.author == 0:
            return (self.chat.spi, held.quote.hash)

        return (held.quote.author, held.quote.hash)

    def _group_payload(self, held, data):
        """One group frame: the head, then the frame it carries inside."""

        tag = held.group

        if tag.kind == "roster":
            inner = ROSTER_HEAD.pack(tag.state) + tag.bits + data
            itype = TYPE_ROSTER

        elif tag.kind == "leave":
            inner = b""
            itype = TYPE_LEAVE

        elif held.topic is not None and held.topic[1] != 0:
            if held.topic[0]:
                inner = TOPIC_HEAD.pack(held.topic[1], held.topic[2]) + data
                itype = TYPE_TOPIC
            else:
                author, hash = self._quote_wire(held)
                inner = TOPIC_TEXT_HEAD.pack(held.topic[1], author,
                    hash) + data
                itype = TYPE_TOPIC_TEXT
        elif held.quote is not None and held.quote.hash != 0:
            inner = REPLY_HEAD.pack(*self._quote_wire(held)) + data
            itype = TYPE_REPLY

        else:
            inner = data
            itype = TYPE_TEXT

        return GROUP_HEAD.pack(tag.owner, tag.id, tag.serial, itype) + inner

    def manage(self):
        """Keys, the cathedral, heartbeats, and everything waiting to go."""

        now = _ms()

        self.upkeep(now)

        if not self.online:
            return

        self._resend(now)
        self._avatar_push()
        self._xfer_run(now)
        self._rxfer_check(now)

        typed = self.chat._typing_state(self.peer.id)

        if not self.greeted or typed != self.typed_sent or \
            now >= self.next_heartbeat:
            self.send_heartbeat()

        while self.sendq:
            held = self.sendq.pop(0)
            held.pending = False
            self.transmit(held)

            if not held.sent:
                held.sent = True

                if held.group is None:
                    self.chat._emit("on_sent", held.ref,
                        self.chat._message_of(held, self.peer.id))

    def _resend(self, now):
        """
        Queue the oldest text our peer has not acked, once it is due. Only
        that one: a frame carries nothing a peer could put messages back in
        order with, so whatever overtakes a lost message or a reply waiting
        on a heartbeat is shown ahead of it for good.
        """

        for held in self.peer.outbox:
            if held.msgid == 0 or held.blob is not None:
                continue

            # Replies, topics and groups wait for a heartbeat first.
            if not held.pending and now - held.age >= RESEND_INTERVAL and \
                (not self._waits(held) or self.heard):
                held.pending = True
                self.sendq.append(held)

            return

    def _waits(self, held):
        """Whether this message waits until we heard a heartbeat."""

        if held.quote is not None and held.quote.hash != 0:
            return True

        if held.topic is not None and held.topic[1] != 0:
            return True

        return held.group is not None

    def _avatar_push(self):
        """
        Send our avatar once we know our peer takes data, and again whenever
        ours changes. It is not a message: it holds no place in an outbox,
        goes after any data waiting there, and a peer that takes no data
        never sees it.
        """

        if not self.online or not self.heard:
            return

        if not self.features & FEATURE_DATA:
            return

        if self.avatar_serial == self.chat.avatar_serial:
            return

        self.avatar_serial = self.chat.avatar_serial
        self._avatar_drop()

        if self.chat._avatar is None:
            return

        if self.avatar_have == self.chat._avatar_hash:
            return

        held = _Held(0, "", None, self.chat._avatar, AVATAR_NAME.decode())
        held.sent = True
        self._queue(held)
        self.avatar = held

    def _avatar_drop(self):
        """Stop sending the avatar we had queued, if we were."""

        if self.avatar is None:
            return

        if self.xfer is not None and self.xfer.held is self.avatar:
            self.xfer = None

        self.avatar = None

    def _avatar_arrived(self, data, msgid):
        """
        The picture a peer shows for itself. It goes to the peer record and
        not to on_data, and it does not count as the peer being active.
        """

        if len(data) > AVATAR_MAX:
            self.send_ack(msgid)
            return

        self.peer.avatar = data
        self.send_ack(msgid)
        self.chat._emit("on_avatar", self.peer)

    def _avatar_check(self, features):
        """A peer that stops announcing an avatar has taken it away."""

        if features & FEATURE_AVATAR or self.peer.avatar is None:
            return

        self.peer.avatar = None
        self.chat._emit("on_avatar", self.peer)

    def _xfer_run(self, now):
        """Start on the next blob if the peer takes them, then send chunks."""

        if self.xfer is None:
            if not self.heard:
                return

            for held in list(self.peer.outbox):
                if held.blob is None or held.msgid == 0:
                    continue

                if self.features & FEATURE_DATA:
                    self.xfer = _Xfer(held, now)
                    break

                held.blob = None
                held.pending = True
                self.sendq.append(held)

            if self.xfer is None and self.avatar is not None:
                self.xfer = _Xfer(self.avatar, now)

            if self.xfer is None:
                return

        self._xfer_pump(now)

    def _xfer_pump(self, now):
        """
        Send as many chunks as the rate allows. Once our peer has all of them
        the first one goes out now and then to get an ack out of it.
        """

        xfer = self.xfer

        if xfer.done:
            if now >= xfer.probe:
                xfer.probe = now + DATA_PROBE
                self._chunk_send(0, now)
            return

        if now - xfer.last_ack > DATA_STALL:
            xfer.restart(now)

        xfer.credit += (now - xfer.tick) * xfer.rate
        xfer.credit = min(xfer.credit, CHUNK_BURST * 1000)
        xfer.tick = now
        xfer.scan = xfer.base

        for _ in range(CHUNK_BURST):
            if xfer.credit < 1000:
                break

            idx = xfer.pick(now)

            if idx is None:
                break

            self._chunk_send(idx, now)
            xfer.credit -= 1000

    def _chunk_send(self, idx, now):
        xfer = self.xfer
        held = xfer.held
        data = held.blob[idx * CHUNK_DATA:(idx + 1) * CHUNK_DATA]

        self.send_frame(CHUNK_HEAD.pack(held.msgid, idx, xfer.count,
            len(held.blob)) + data.ljust(CHUNK_DATA, b"\x00"))

        xfer.sent[idx] = now

        if not held.sent and held.group is None:
            held.sent = True
            self.chat._emit("on_sent", held.ref,
                self.chat._message_of(held, self.peer.id))

    def _on_data_ack(self, msgid, length, payload):
        """Our peer told us which chunks of the blob it has."""

        xfer = self.xfer

        if xfer is None or xfer.held.msgid != msgid:
            return

        if length != MESSAGE_MAX:
            return

        base, latest = DATA_ACK_HEAD.unpack_from(payload, 0)
        bits = payload[DATA_ACK_HEAD.size:MESSAGE_MAX]

        if base > xfer.count:
            return

        for idx in range(xfer.base, base):
            xfer.acked[idx] = 1

        for idx in range(min(len(bits) * 8, xfer.count - base - 1)):
            if bits[idx // 8] & (1 << (idx % 8)):
                xfer.acked[base + 1 + idx] = 1

        xfer.base = max(xfer.base, base)
        xfer.next = max(xfer.next, xfer.base)

        now = _ms()
        xfer.last_ack = now

        if latest < xfer.count and xfer.sent[latest] != 0:
            xfer.pace(now - xfer.sent[latest])

        if xfer.base >= xfer.count and not xfer.done:
            xfer.done = True
            xfer.probe = now + DATA_PROBE

    #
    # Getting things in.
    #

    def on_frame(self, buf):
        self.last_rx = _ms()

        if len(buf) == CHUNK_SIZE:
            if self.chat.features & FEATURE_DATA:
                self._on_chunk(buf)
            return

        if len(buf) != FRAME_SIZE:
            return

        msgid, length, ftype, payload = frame_unpack(buf)

        if msgid == 0 or length > MESSAGE_MAX:
            return

        if ftype == TYPE_TEXT:
            self._on_text(msgid, length, payload, None, None, None)
        elif ftype == TYPE_REPLY:
            self._on_reply(msgid, length, payload, None)
        elif ftype == TYPE_TOPIC:
            self._on_topic(msgid, length, payload, None)
        elif ftype == TYPE_TOPIC_TEXT:
            self._on_topic_text(msgid, length, payload, None)
        elif ftype == TYPE_GROUP:
            self._on_group(msgid, length, payload)
        elif ftype == TYPE_ACK:
            self._on_ack(msgid)
        elif ftype == TYPE_HEARTBEAT:
            self._on_heartbeat(payload)
        elif ftype == TYPE_DATA_ACK:
            self._on_data_ack(msgid, length, payload)

    def _on_chunk(self, buf):
        """A chunk of a blob, which goes together with the ones before it."""

        msgid, index, count, size = CHUNK_HEAD.unpack_from(buf, 0)

        if msgid == 0 or count == 0 or count > CHUNKS_MAX:
            return

        if size <= DATA_HEAD.size or size > WIRE_MAX:
            return

        if size > count * CHUNK_DATA or size <= (count - 1) * CHUNK_DATA:
            return

        if index >= count:
            return

        slot = self._seen_data(msgid, size)

        if slot is not None:
            if slot.token == 0:
                self.send_ack(msgid)
                self._data_ack(msgid, None, count)
                return

            if _ms() - slot.age < DATA_WAIT:
                self._data_ack(msgid, None, count)
                return

            slot.msgid = 0

        xfer = self.rxfer

        if xfer is not None and (xfer.msgid != msgid or xfer.count != count or
            xfer.size != size):
            self._rxfer_free()
            xfer = None

        if xfer is None:
            if self.chat.rxfers >= RXFERS_MAX:
                return

            xfer = _Rxfer(msgid, size, count, _ms())
            self.rxfer = xfer
            self.chat.rxfers += 1

        if not xfer.have[index]:
            off = index * CHUNK_DATA
            length = min(CHUNK_DATA, size - off)
            xfer.data[off:off + length] = buf[CHUNK_HEAD.size:
                CHUNK_HEAD.size + length]
            xfer.have[index] = 1
            xfer.got += 1

        xfer.unacked += 1
        xfer.latest = index
        xfer.last = _ms()

        if xfer.ack_due == 0:
            xfer.ack_due = xfer.last + ACK_DELAY

        while xfer.base < count and xfer.have[xfer.base]:
            xfer.base += 1

        if xfer.got < count:
            if xfer.unacked >= ACK_CHUNKS:
                self._data_ack(msgid, xfer, count)
            return

        self._data_arrived(xfer)
        self._data_ack(msgid, None, count)
        self._rxfer_free()

    def _data_arrived(self, xfer):
        """All of it is here, hand it over or drop what we cannot use."""

        kind, length, raw = DATA_HEAD.unpack_from(xfer.data, 0)
        name = _normalize(raw[:length])
        flags = kind & (DATA_TOPIC | DATA_GROUP)
        base = kind & ~flags
        off = DATA_HEAD.size
        group = None
        topic = 0

        if base == DATA_AVATAR and flags != 0:
            self._data_discard(xfer)
            return

        if flags & DATA_GROUP:
            if xfer.size < off + 13:
                self._data_discard(xfer)
                return
            owner, gid, serial = struct.unpack_from("!BQI", xfer.data, off)
            if owner == 0 or owner >= PEERS_PER_FLOCK or gid == 0:
                self._data_discard(xfer)
                return
            group = (owner, gid, serial)
            off += 13

        if flags & DATA_TOPIC:
            if xfer.size < off + 8:
                self._data_discard(xfer)
                return
            topic = struct.unpack_from("!Q", xfer.data, off)[0]
            if topic == 0:
                self._data_discard(xfer)
                return
            off += 8

        slot = self._seen_slot(xfer.msgid, 0, None)
        slot.size = xfer.size

        if base != DATA_AVATAR and base not in DATA_KINDS:
            self.send_ack(xfer.msgid)
            return

        if length > DATA_NAME_MAX or not _data_name_valid(name):
            self.send_ack(xfer.msgid)
            return

        if base == DATA_AVATAR:
            self._avatar_arrived(bytes(xfer.data[off:]), xfer.msgid)
            return

        if group is not None:
            verdict = self.chat._group_check(self.peer.id, *group)
            if verdict == "hold":
                # Not stored and not acked, the chunk 0 probe starts it
                # over after a minute and we look at it again then.
                slot.token = self.chat._next_token()
                return
            if verdict == "drop":
                slot.token = 0
                self.send_ack(xfer.msgid)
                return

        grp = self.chat.groups.get((group[0], group[1])) \
            if group is not None else None
        topic_obj = self._topic_known(grp, topic)

        msg = Message("", peer=self.peer.id, group=grp, topic=topic_obj,
            author=self.peer.id)
        msg.id = xfer.msgid
        msg.name = name.decode("utf-8", "replace")
        msg.media = DATA_KINDS[base]
        msg.data = bytes(xfer.data[off:])
        msg._chat = self.chat

        slot.msg = msg
        slot.token = self.chat._next_token()

        if self.chat.auto_ack:
            slot.token = 0
            self.send_ack(xfer.msgid)
        else:
            msg._ack = (self, slot)

        self.peer.active = _ms()
        self.chat._emit("on_data", msg)

    def _data_discard(self, xfer):
        """Data in a bad group or topic, dropped and acked like Vigil does."""

        slot = self._seen_slot(xfer.msgid, 0, None)
        slot.size = xfer.size
        slot.token = 0
        self.send_ack(xfer.msgid)

    def _topic_known(self, grp, topic):
        """The Topic a message is in, made whole if we only know its id."""

        if not topic:
            return None

        if grp is not None:
            known = grp.topics.get(topic)
            if known is None:
                known = Topic(self.chat, topic, peer=None, group=grp)
                grp.topics[topic] = known
            return known

        known = self.peer.topics.get(topic)
        if known is None:
            known = Topic(self.chat, topic, peer=self.peer.id)
            self.peer.topics[topic] = known

        return known

    def _data_ack(self, msgid, xfer, count):
        """Tell our peer which chunks we have, all of them without an xfer."""

        bits = bytearray(DATA_ACK_BITS)

        if xfer is None:
            head = DATA_ACK_HEAD.pack(count, count - 1)
        else:
            head = DATA_ACK_HEAD.pack(xfer.base, xfer.latest)

            for idx in range(min(DATA_ACK_BITS * 8, count - xfer.base - 1)):
                if xfer.have[xfer.base + 1 + idx]:
                    bits[idx // 8] |= 1 << (idx % 8)

            xfer.ack_due = 0
            xfer.unacked = 0

        self.send_frame(frame_pack(msgid, TYPE_DATA_ACK, head + bytes(bits)))

    def _rxfer_check(self, now):
        """Ack what is due, drop the data if our peer stopped sending it."""

        xfer = self.rxfer

        if xfer is None:
            return

        if now - xfer.last > DATA_STALL:
            self._rxfer_free()
            return

        if xfer.ack_due != 0 and now >= xfer.ack_due:
            self._data_ack(xfer.msgid, xfer, xfer.count)

    def _rxfer_free(self):
        if self.rxfer is None:
            return

        self.rxfer = None
        self.chat.rxfers -= 1

    def _on_heartbeat(self, payload):
        uid, nick, typing, features, instance, signature, have, \
            typing_owner, typing_group, typing_topic = \
            heartbeat_unpack(payload)
        name = nick.split(b"\x00", 1)[0]

        if not NICK_RE.match(name):
            name = b""

        # Both halves of what a peer is called are settled before we say
        # anything, so a heartbeat is at most one on_name.
        self.peer.set_nick(name.decode("ascii", "replace"))
        self.chat._check_name(self.peer, features, instance, signature)
        self.peer.report_name()

        self.heard = True
        self.features = features
        self._avatar_check(features)

        if self.avatar_have != have:
            self.avatar_have = have
            self.avatar_serial = 0

        typed, where = self.chat._typing_seen(self.peer, typing,
            typing_owner, typing_group, typing_topic)

        if (self.peer.typing, self.peer.typed_where) != (typed, where):
            self.peer.typing = typed
            self.peer.typed_where = where
            self.chat._emit("on_typing", self.peer, typed, where)

        if self.remote_uid == uid:
            return

        if self.remote_uid is not None:
            # Our peer restarted, so its ids start over and what we hold
            # against them no longer means anything.
            for slot in self.seen:
                slot.msgid = 0
                slot.hash = 0
                slot.token = 0
                slot.msg = None
                slot.hold = None

            self._avatar_drop()
            self.avatar_serial = 0
            self._rxfer_free()

        self.remote_uid = uid

    def _on_text(self, msgid, length, payload, quote, gtag, tinfo):
        """
        One text, as it came out of a text, reply, topic text or group
        frame. gtag is the (owner, id, serial) it came in under, tinfo the
        topic id it names, both None in a plain one-to-one chat.
        """

        if length == 0:
            self.send_ack(msgid)
            return

        raw = payload[:length]

        # Duplicates are spotted on the bytes that arrived, like Vigil
        # does; the hash a reply points at is that of the text it quotes.
        slot = self._seen_find(msgid, _fnv1a(raw))

        if slot is not None:
            if slot.token == 0:
                # We have it and we acked it, say so again.
                self.send_ack(msgid)
                return

            if slot.hold is not None:
                # It waited for a roster; look at it again against ours.
                self._check_hold(slot)
                return

            if _ms() - slot.age < STORE_WAIT:
                # The application still has it in hand, do not spoil it.
                return

            # The application never took it back, so it gets it again.
            if gtag is not None:
                verdict = self.chat._group_check(self.peer.id, *gtag)

                if verdict == "hold":
                    slot.age = _ms()
                    slot.hold = ("message", gtag, tinfo)
                    return

                if verdict == "drop":
                    slot.token = 0
                    slot.msg = None
                    self.send_ack(msgid)
                    return

            msg = slot.msg
            slot.token = self.chat._next_token()
            slot.age = _ms()

            self.peer.active = _ms()
            self.chat._emit("on_message", msg)

            return

        grp = self.chat.groups.get(gtag[:2]) if gtag is not None else None
        data = _normalize(raw)

        msg = Message(data.decode("utf-8", "replace"), peer=self.peer.id,
            group=grp, quote=quote, author=self.peer.id)
        msg.id = msgid
        msg.hash = _quote_hash(data)
        msg.topic = self._topic_known(grp, tinfo) if gtag is None or \
            grp is not None else None
        msg._chat = self.chat

        slot = self._seen_slot(msgid, _fnv1a(raw), msg)
        slot.token = self.chat._next_token()

        if gtag is not None:
            verdict = self.chat._group_check(self.peer.id, *gtag)

            if verdict == "hold":
                slot.hold = ("message", gtag, tinfo)
                return

            if verdict == "drop":
                slot.token = 0
                slot.msg = None
                self.send_ack(msgid)
                return

        if self.chat.auto_ack:
            slot.token = 0
            self.send_ack(msgid)
        else:
            msg._ack = (self, slot)

        self.peer.active = _ms()
        self.chat.rx += length
        self.chat._emit("on_message", msg)

    def _check_hold(self, slot):
        """A held frame came again, see if our roster can deal with it now."""

        kind = slot.hold[0]
        gtag = slot.hold[1]
        verdict = self.chat._group_check(self.peer.id, *gtag)

        if verdict == "hold":
            slot.age = _ms()
            return

        if verdict == "drop":
            slot.hold = None
            slot.token = 0
            slot.msg = None
            self.send_ack(slot.msgid)
            return

        if kind == "message":
            msg = slot.msg
            msg.group = self.chat.groups.get(gtag[:2])
            msg.topic = self._topic_known(msg.group, slot.hold[2])
            slot.hold = None
            slot.token = self.chat._next_token()
            slot.age = _ms()

            if self.chat.auto_ack:
                slot.token = 0
                self.send_ack(slot.msgid)
            else:
                msg._ack = (self, slot)

            self.peer.active = _ms()
            self.chat._emit("on_message", msg)
            return

        tid, color, name = slot.hold[2], slot.hold[3], slot.hold[4]
        slot.hold = None
        slot.token = 0

        if name == b"":
            self.chat._topic_remove(self.peer, gtag, tid)
        else:
            self.chat._topic_set(self.peer, gtag, tid, color & 0xffffff,
                name.decode("utf-8", "replace"))

        self.send_ack(slot.msgid)

    def _on_reply(self, msgid, length, payload, gtag):
        if length < REPLY_HEAD.size:
            return

        author, hash = REPLY_HEAD.unpack_from(payload, 0)

        # On the wire an author of zero is us; the API keeps real ids.
        if author == 0 or author == self.chat.spi:
            author = self.chat.spi

        quote = Quote(author, hash) if hash != 0 else None

        self._on_text(msgid, length - REPLY_HEAD.size,
            payload[REPLY_HEAD.size:], quote, gtag, None)

    def _on_topic(self, msgid, length, payload, gtag):
        """Our peer set up a topic, or removed one with an empty name."""

        if length < TOPIC_HEAD.size:
            return

        if length - TOPIC_HEAD.size > TOPIC_NAME_MAX:
            self.send_ack(msgid)
            return

        tid, color = TOPIC_HEAD.unpack_from(payload, 0)

        if tid == 0:
            self.send_ack(msgid)
            return

        raw = payload[:length]
        slot = self._seen_find(msgid, _fnv1a(raw))

        self.peer.active = _ms()

        if slot is not None:
            if slot.token == 0:
                self.send_ack(msgid)
                return
            if slot.hold is not None:
                self._check_hold(slot)
                return
            return

        name = _normalize(payload[TOPIC_HEAD.size:length])

        if gtag is not None:
            verdict = self.chat._group_check(self.peer.id, *gtag)

            if verdict == "hold":
                slot = self._seen_slot(msgid, _fnv1a(raw), None)
                slot.token = self.chat._next_token()
                slot.hold = ("topic", gtag, tid, color, name)
                return

            if verdict == "drop":
                slot = self._seen_slot(msgid, _fnv1a(raw), None)
                self.send_ack(msgid)
                return

        if name == b"":
            self.chat._topic_remove(self.peer, gtag, tid)
        else:
            self.chat._topic_set(self.peer, gtag, tid, color & 0xffffff,
                name.decode("utf-8", "replace"))

        self.send_ack(msgid)

    def _on_topic_text(self, msgid, length, payload, gtag):
        if length < TOPIC_TEXT_HEAD.size:
            return

        tid, author, hash = TOPIC_TEXT_HEAD.unpack_from(payload, 0)

        if tid == 0:
            self.send_ack(msgid)
            return

        if author == 0 or author == self.chat.spi:
            author = self.chat.spi

        quote = Quote(author, hash) if hash != 0 else None

        self._on_text(msgid, length - TOPIC_TEXT_HEAD.size,
            payload[TOPIC_TEXT_HEAD.size:], quote, gtag, tid)

    def _on_group(self, msgid, length, payload):
        """
        A frame in a group. What we cannot use is acked right away so our
        peer stops sending it, like Vigil does.
        """

        if length < GROUP_HEAD.size:
            return

        owner, gid, serial, itype = GROUP_HEAD.unpack_from(payload, 0)
        off = GROUP_HEAD.size
        rest = length - off

        if owner == 0 or owner >= PEERS_PER_FLOCK or gid == 0:
            self.send_ack(msgid)
            return

        gtag = (owner, gid, serial)

        if itype == TYPE_TEXT:
            self._on_text(msgid, rest, payload[off:], None, gtag, None)
        elif itype == TYPE_REPLY:
            self._on_reply(msgid, rest, payload[off:], gtag)
        elif itype == TYPE_TOPIC:
            if owner != self.peer.id:
                self.send_ack(msgid)
                return
            self._on_topic(msgid, rest, payload[off:], gtag)
        elif itype == TYPE_TOPIC_TEXT:
            self._on_topic_text(msgid, rest, payload[off:], gtag)
        elif itype == TYPE_ROSTER:
            self._on_roster(msgid, rest, payload[off:], gtag)
        elif itype == TYPE_LEAVE:
            if owner != self.chat.spi:
                self.send_ack(msgid)
                return
            self.chat._member_left(self.peer.id, gid, msgid, self)
        else:
            self.send_ack(msgid)

    def _on_roster(self, msgid, length, payload, gtag):
        owner, gid, serial = gtag

        if length < ROSTER_HEAD.size:
            self.send_ack(msgid)
            return

        if owner != self.peer.id:
            self.send_ack(msgid)
            return

        if length < ROSTER_HEAD.size + ROSTER_BITS:
            self.send_ack(msgid)
            return

        if length - ROSTER_HEAD.size - ROSTER_BITS > GROUP_NAME_MAX:
            self.send_ack(msgid)
            return

        state = payload[0]

        if state not in (GROUP_OPEN, GROUP_ENDED):
            self.send_ack(msgid)
            return

        bits = payload[ROSTER_HEAD.size:ROSTER_HEAD.size + ROSTER_BITS]
        name = _normalize(payload[ROSTER_HEAD.size + ROSTER_BITS:length])

        self.chat._apply_roster(owner, gid, serial, state, bits,
            name.decode("utf-8", "replace"), msgid, self)

    def _on_ack(self, msgid):
        if self.avatar is not None and self.avatar.msgid == msgid:
            if self.xfer is not None and self.xfer.held is self.avatar:
                self.xfer = None

            self.avatar = None
            return

        for held in list(self.peer.outbox):
            if held.msgid != msgid:
                continue

            if held in self.sendq:
                self.sendq.remove(held)

            if self.xfer is not None and self.xfer.held is held:
                self.xfer = None

            self.peer.outbox.remove(held)
            held.delivered = True
            self.peer.active = _ms()

            if held.tally is not None:
                self.chat._tally_update(held.tally, 1)
            elif held.group is None:
                self.chat._emit("on_delivered", held.ref,
                    self.chat._message_of(held, self.peer.id))

            return

    def _seen_find(self, msgid, hash):
        for slot in self.seen:
            if slot.msgid != 0 and slot.msgid == msgid and slot.hash == hash:
                return slot

        return None

    def _seen_data(self, msgid, size):
        for slot in self.seen:
            if slot.msgid != 0 and slot.msgid == msgid and slot.size == size:
                return slot

        return None

    def _seen_slot(self, msgid, hash, msg):
        slot = self.seen[self.seen_next % SEEN_MAX]
        self.seen_next += 1
        slot.msgid = msgid
        slot.hash = hash
        slot.size = 0
        slot.token = 0
        slot.msg = msg
        slot.age = _ms()
        slot.hold = None

        return slot

    def close(self):
        if self.closed:
            return

        self.closed = True
        self.xfer = None
        self._rxfer_free()

        for held in self.sendq:
            held.pending = False

        # Unacked messages stay with the peer and get new ids on the next
        # tunnel, they are not this tunnel's to throw away.
        for held in self.peer.outbox:
            held.pending = False
            held.msgid = 0

        if self.peer.tunnel is self:
            self.peer.tunnel = None

        self.chat._forget(self)


def _opus():
    """opuslib, which only a program that makes calls has to have."""

    global opuslib

    if opuslib is None:
        try:
            import opuslib
            import opuslib.api.ctl
            import opuslib.api.decoder
            import opuslib.api.encoder
        except Exception as e:
            opuslib = None
            raise GospelError("calls need opuslib and libopus: %s" % e)

    return opuslib


class _Codec:
    """
    The Opus encoder and decoder of one call, set up the way Vigil does.

    This goes below the classes opuslib offers for three things they cannot
    do: their encoder allows a packet as large as its input and a voice frame
    has less room than that, their decoder cannot be asked to conceal a lost
    packet, and their inband_fec setter drops its value.
    """

    def __init__(self):
        opus = _opus()

        self.error = opus.OpusError
        self.encode_raw = opus.api.encoder.encode
        self.decode_raw = opus.api.decoder.decode

        try:
            self.encoder = opus.Encoder(VOICE_RATE, 1, opus.APPLICATION_VOIP)
            self.decoder = opus.Decoder(VOICE_RATE, 1)

            for ctl, value in ((opus.api.ctl.set_bitrate, opus.AUTO),
                (opus.api.ctl.set_signal, opus.SIGNAL_VOICE),
                (opus.api.ctl.set_inband_fec, 1),
                (opus.api.ctl.set_packet_loss_perc, VOICE_LOSS)):
                opus.api.encoder.encoder_ctl(self.encoder.encoder_state, ctl,
                    value)
        except self.error as e:
            raise GospelError("cannot set up opus: %s" % e)

    def encode(self, pcm):
        try:
            return self.encode_raw(self.encoder.encoder_state, pcm,
                VOICE_SAMPLES, VOICE_OPUS_MAX)
        except self.error:
            return None

    def decode(self, opus, fec=False):
        """A frame of audio, fec being the one before opus rebuilt from it."""

        try:
            pcm = self.decoder.decode(opus, VOICE_SAMPLES, decode_fec=fec)
        except self.error:
            return None

        return pcm if len(pcm) == VOICE_BYTES else None

    def conceal(self):
        """Something to play in place of a frame that never came."""

        try:
            pcm = self.decode_raw(self.decoder.decoder_state, None, 0,
                VOICE_SAMPLES, False, channels=1)
        except self.error:
            return None

        return pcm if len(pcm) == VOICE_BYTES else None


class Call(_Link):
    """
    A voice call with one peer. You get one from GospelChat.call() or from a
    hook, audio goes in and comes out as 16 bit signed mono PCM at 48 kHz.

    Once it is talking a call sends fifty frames a second whatever you do, so
    the other side sees a live call: send_audio() if you have something to
    say and silence if you do not.

    Attributes:
        peer        the Peer at the other end
        incoming    whether it called us
        state       connecting, ringing, online, talking, hanging up or ended
        reason      why it ended: local, remote, timeout or error
        talking     when audio first arrived, in milliseconds, 0 before that
        rx_frames   how many frames of audio arrived
        tx_frames   how many frames of audio left
    """

    VERIFY = CALL_P2P_VERIFY

    def __init__(self, chat, peer, mode, addr):
        codec = _Codec()

        super().__init__(chat, addr, min(chat.mtu, CALL_MTU_MAX))

        self.peer = peer
        self.incoming = mode == CALL_RING
        self.reason = None
        self.talking = 0
        self.rx_frames = 0
        self.tx_frames = 0
        self.serial = 0

        self._mode = mode
        self._codec = codec
        self._audio = bytearray()
        self._tx_seq = 0
        self._rx_seq = 0
        self._started = _ms()
        self._declined = 0
        self._next_frame = 0
        self._next_hangup = 0
        self._ending = None

    def __repr__(self):
        return "Call(%02x, %s)" % (self.peer.id, self.state)

    @property
    def state(self):
        if self.closed:
            return "ended"

        if self._mode == CALL_DECLINE:
            return "hanging up"

        if self.talking:
            return "talking"

        if not self.online:
            return "connecting"

        return "ringing" if self._mode == CALL_RING else "online"

    @property
    def link(self):
        return "relay" if self.relay else "p2p"

    @property
    def queued(self):
        """The milliseconds of audio still waiting for their turn."""

        return len(self._audio) * VOICE_INTERVAL // VOICE_BYTES

    def answer(self):
        """Pick up a call that is ringing."""

        if self.closed or self._ending or self._mode != CALL_RING:
            raise GospelError("this call is not ringing")

        self._mode = CALL_ANSWER

    def hangup(self):
        """End the call, or decline it if it is still ringing."""

        if self.closed or self._ending or self._mode == CALL_DECLINE:
            return

        now = _ms()

        if self._mode != CALL_RING:
            self._send_hangups()
            self._next_hangup = now + CALL_HANGUP_NEXT

        self._declined = now
        self._mode = CALL_DECLINE

    def send_audio(self, pcm):
        """
        Queue audio to be sent, of any length. A chunk that does not fill its
        last frame leaves that part waiting for the next chunk. This takes
        five minutes at most, so a long answer is fed in as queued goes down.
        """

        if self.closed or self._mode == CALL_DECLINE:
            return

        if len(pcm) % 2:
            raise GospelError("audio is 16 bit, this is half a sample short")

        if len(self._audio) + len(pcm) > CALL_AUDIO_MAX:
            raise GospelError("too much audio is waiting already")

        self._audio += pcm

    def clear_audio(self):
        """Forget what has not been sent, for when we get interrupted."""

        del self._audio[:]

    def configure(self):
        self.ctx.cathedral_configure(**self.chat._cathedral_cfg(
            self, (self.chat.spi << TUNNEL_SHIFT) | self.peer.id,
            0, self.chat.flock | CALL_DOMAIN, False, self.hops()))

    def went_online(self):
        if self._mode == CALL_RING:
            self.chat._emit("on_call_ring", self)

    def wants_signal(self):
        return self._mode == CALL_DIAL

    def manage(self):
        now = _ms()

        if self._ending is not None:
            return

        self.upkeep(now)
        self._timeouts(now)

        if self._ending is None:
            self._pump(now)

    @property
    def ending(self):
        """Why this call is over, once it is, for the chat to act on."""

        return self._ending

    def abort(self, reason):
        self._send_hangups()
        self._ending = reason

    def close(self):
        if self.closed:
            return

        self.closed = True
        self.chat._forget(self)

    def on_frame(self, buf):
        self.last_rx = _ms()

        if self._ending is not None:
            return

        frame = voice_unpack(buf)

        if frame is None:
            return

        vtype, seq, opus = frame

        if vtype == VOICE_HANGUP:
            self._ending = "remote"
        elif vtype == VOICE_AUDIO and self.online and \
            self._mode in (CALL_DIAL, CALL_ANSWER):
            self._on_audio(seq, opus)

    def _on_audio(self, seq, opus):
        self.rx_frames += 1

        if not self.talking:
            self.talking = _ms()
            self.chat._emit("on_call_talking", self)

        gap = 0

        if seq != 0:
            if self._rx_seq != 0:
                gap = (seq - self._rx_seq) & 0xffff

                # Overtaken by those after it, too late to play.
                if gap == 0 or gap >= 0x8000:
                    return

            self._rx_seq = seq

        if gap > 2:
            self._play(self._codec.conceal())

        if gap > 1:
            self._play(self._codec.decode(opus, fec=True))

        self._play(self._codec.decode(opus))

    def _play(self, pcm):
        if pcm is not None:
            self.chat._emit("on_call_audio", self, pcm)

    def _send_hangups(self):
        if not self.online:
            return

        for _ in range(CALL_HANGUPS):
            self.send_frame(voice_pack(VOICE_HANGUP))

    def _timeouts(self, now):
        since = now - self._started

        if self._mode == CALL_DECLINE:
            if self.online and now >= self._next_hangup:
                self._next_hangup = now + CALL_HANGUP_NEXT
                self._send_hangups()

            if self.online:
                if now - max(self.online, self._declined) >= CALL_LINGER:
                    self._ending = "local"
            elif now - self._declined >= CALL_DECLINE_MAX:
                self._ending = "local"

            return

        if not self.online:
            if since >= CALL_GRACE and not self.chat._call_signaled(self):
                self._ending = "remote"
            elif self.incoming and since >= CALL_RING_VERIFY:
                self._ending = "timeout"

        if self.talking:
            if now - self.last_rx >= CALL_RX_TIMEOUT:
                self._ending = "timeout"
        elif since >= CALL_CONNECT:
            self._ending = "timeout"

    def _pump(self, now):
        """Keep the stream going at its pace, catching up after a stall."""

        if not self.online or (self._mode != CALL_ANSWER and
            not self.talking):
            self._next_frame = 0
            return

        if self._next_frame == 0 or \
            now - self._next_frame > VOICE_INTERVAL * CALL_CATCHUP:
            self._next_frame = now

        while now >= self._next_frame:
            self._next_frame += VOICE_INTERVAL
            self._send_audio()

    def _send_audio(self):
        if len(self._audio) >= VOICE_BYTES:
            pcm = bytes(self._audio[:VOICE_BYTES])
            del self._audio[:VOICE_BYTES]
        else:
            pcm = VOICE_SILENCE

        opus = self._codec.encode(pcm)

        if opus is None:
            return

        self._tx_seq = self._tx_seq % 0xffff + 1
        self.send_frame(voice_pack(VOICE_AUDIO, self._tx_seq, opus))
        self.tx_frames += 1


class GospelChat:
    """
    A gospel chat: text both ways, images out, data in with take_data,
    topics, roster groups and voice calls, which ring here with take_calls.

    Arguments:
        config      a GospelConfig, the path to a Vigil configuration file,
                    or the contents of one as a string
        nickname    the 2..16 alphanumeric name peers see you under, or ""
                    to send no nickname
        auto_ack    acknowledge messages as they arrive, on by default; with
                    False you call ack() on a Message once you stored it
        p2p         try direct paths before relaying, overriding the config
        cathedrals  [(host, port), ...] to use instead of the configured one
        signal_all  signal every device in the flock rather than only the
                    ones you hold messages for or have a chat open with
        features    the feature bits to announce; reply, topic and group are
                    always on, plus the data bit with take_data and the
                    signed-name bit if our own name verifies against the
                    flock key in the configuration
        take_data   receive images, files and voice messages through on_data
                    and tell our peers we do. Avatars arrive the same way,
                    under peer.avatar and on_avatar rather than as data.
        discoverable
                    show up as a peer on Vigil devices using the same
                    `liturgy_group` as our configuration. Vigil also shows
                    those peers as callable, only take_calls answers that.
                    The devices there are in the callable attribute.
        take_calls  let devices call us, through on_call_ring. Needs opuslib,
                    as does call().
        roster_cache
                    the file the groups we know are kept in so a restart
                    does not lose its rosters; pass False to keep them in
                    memory only. Defaults to groups-<id>-<flock>.json under
                    the vigil-python state directory.

    Hooks, either overridden in a subclass or assigned as plain functions:

        on_message(msg)                 a message arrived
        on_data(msg)                    an image, file or voice message arrived
        on_sent(ref, msg)               one of our messages left for a peer
        on_delivered(ref, msg)          a peer stored one of our messages
        on_group_delivered(ref, group, acked, pending)
                                        members stored (or lost) our message
        on_peer(peer)                   a peer became reachable
        on_peer_gone(peer)              we can no longer reach a peer
        on_name(peer)                   a peer changed its nickname
        on_typing(peer, typing, where)  a peer started or stopped typing,
                                        where is the Topic or Group it is
                                        typing in, None in a one-to-one chat
        on_offline()                    the cathedral stopped answering
        on_topic_create(topic)          a topic was set up, in a chat or
                                        in a group
        on_topic_delete(topic)          a topic was removed
        on_roster(group)                the owner sent a new roster
        on_name_change(group, name)     a group we are in was renamed
        on_member_join(group, peer)     a peer joined a group we are in
        on_member_leave(group, peer)    a peer left one or was removed from it
        on_group_state(group)           a group became known to us, ended,
                                        we left it or it removed us
        on_call_ring(call)              a peer proved it is calling us, it
                                        rings until you answer() or hangup()
        on_call_talking(call)           the first audio of a call arrived
        on_call_audio(call, pcm)        20 ms of audio, on the clock of the
                                        peer. Do not block in this one.
        on_call_end(call, reason)       a call is over, see Call.reason
    """

    def __init__(self, config, nickname="", auto_ack=True, p2p=None,
        cathedrals=None, signal_all=False, features=None,
        discoverable=False, take_data=False, take_calls=False,
        roster_cache=None):
        if isinstance(config, GospelConfig):
            cfg = config
        elif isinstance(config, (bytes, bytearray)) or "\n" in str(config):
            cfg = GospelConfig.parse(config)
        else:
            cfg = GospelConfig.load(config)

        if cfg.mode != "gospel":
            raise GospelError("mode is '%s', this needs a gospel config"
                % cfg.mode)

        self.config = cfg
        self.spi = cfg.spi
        self.flock = cfg.cathedral_flock
        self.cathedral_id = cfg.cathedral_id
        self.shroud = cfg.shroud
        self.commixtion = cfg.commixtion
        self.p2p = cfg.p2p if p2p is None else bool(p2p)
        self.auto_ack = auto_ack
        self.signal_all = signal_all
        self.instance = cfg.instance
        self.mtu = cfg.mtu

        # A signed name is only announced when we actually have one that
        # checks out against the flock key, anything else would be us
        # claiming something a peer cannot confirm.
        self.name_proof = b""
        self.name_instance = b""
        self.named = False
        self.name_pubkey = cfg.name_pubkey
        self.name_status = self._own_name(cfg)

        if features is None:
            features = FEATURES | (FEATURE_NAME if self.named else 0)

        if take_data:
            features |= FEATURE_DATA

        self.features = features
        self.rxfers = 0

        # What we show ourselves as, ready for the wire, and the count that
        # says which tunnels already have it.
        self._avatar = None
        self._avatar_hash = 0
        self.avatar_serial = 0

        self.nickname = self._check_nick(nickname)

        self.peers = {}
        self.groups = {}
        self.cathedrals = []
        self.signaling = None
        self.presence = None
        self.call_signaling = None
        self.callable = set()
        self.active_call = None
        self.take_calls = take_calls
        self.tallies = []
        self.rx = 0
        self.tx = 0

        # The group we are typing in, if we are typing in one at all.
        self._typing_ctx = None

        self._refs = 0
        self._tokens = 0
        self._switch = 0
        self._call_serial = os.urandom(1)[0]
        self._callers = {}
        self._selector = selectors.DefaultSelector()
        self._owners = {}
        self._running = True
        self._closing = False

        if roster_cache is None:
            self.roster_cache = os.path.join(_cache_path(),
                "groups-%02x-%016x.json" % (cfg.spi, cfg.cathedral_flock))
        else:
            self.roster_cache = roster_cache and os.fspath(roster_cache)

        if self.roster_cache:
            self._load_cache()

        self._resolve(cathedrals or [(cfg.cathedral_host, cfg.cathedral_port)])

        self.nat_port = cfg.cathedral_nat_port or self.cathedrals[0][1] + 1

        self.signaling = _Liturgy(self, SIGNAL_GROUP, True)
        self.signaling.configure()

        # The discovery liturgy of calls is one up from liturgy_group.
        if discoverable:
            self.presence = _Liturgy(self, cfg.group + 1, False, CALL_DOMAIN)
            self.presence.configure()
            self.presence.poll_all()

        if take_calls:
            _opus()
            self._call_liturgy()

    #
    # What a program calls.
    #

    def send(self, target, text, ref=None, topic=None):
        """
        Send a text message and return the Message that describes it.

        The target says where it goes: a device id for a one-to-one chat,
        a Group for all of its members, or a Topic, which sits under one
        device or under a group. `topic` sends a group message in one of
        the group's topics, `ref` is yours to keep for on_sent and
        on_delivered.
        """

        if isinstance(target, Group):
            return self._send_group(target, text, None,
                self._topic_of(topic), ref)

        if isinstance(target, Topic):
            if target.group is not None:
                return self._send_group(target.group, text, None, target, ref)

            self._check_peer(target.peer)
            return self._send_topic_text(target, text, None, ref)

        self._check_peer(target)
        text = self._check_text(text)

        if target == self.spi:
            msg = Message(text, peer=target, ref=self._new_ref(ref),
                author=target)
            msg._chat = self

            return msg

        held = self._hold(target, text, None, ref)
        tunnel = self.peer(target).tunnel

        if tunnel is not None:
            tunnel._queue(held)

        self._signal()

        return self._message_of(held, target)

    def call(self, peer):
        """
        Call the device with the given id and return the Call, which lives
        until on_call_end. There is one call at a time.
        """

        self._check_peer(peer)

        if peer == self.spi:
            raise GospelError("a device cannot call itself")

        if self.active_call is not None:
            raise GospelError("already on a call with %02x"
                % self.active_call.peer.id)

        self._call_liturgy()

        call = self._call_open(peer, CALL_DIAL)

        self._call_serial = self._call_serial % 255 + 1
        call.serial = self._call_serial

        return call

    def reply(self, target, text, to, ref=None, topic=None):
        """
        Send a reply and return its Message, to the same kinds of target
        send() takes. `to` is the Message being answered, or a Quote for
        one of our own.
        """

        quote = self._quote_of(to)

        if isinstance(target, Group):
            return self._send_group(target, text, quote,
                self._topic_of(topic), ref)

        if isinstance(target, Topic):
            if target.group is not None:
                return self._send_group(target.group, text, quote, target,
                    ref)

            self._check_peer(target.peer)
            return self._send_topic_text(target, text, quote, ref)

        self._check_peer(target)
        text = self._check_text(text, REPLY_MAX)

        held = self._hold(target, text, quote, ref)
        tunnel = self.peer(target).tunnel

        if tunnel is not None:
            tunnel._queue(held)

        self._signal()

        return self._message_of(held, target)

    def _send_topic_text(self, topic, text, quote, ref):
        """A reply in a topic carries less, a text in one carries less too."""

        limit = REPLY_MAX if quote is not None else TOPIC_MAX
        text = self._check_text(text, limit)

        held = self._hold(topic.peer, text, quote, ref)
        held.topic = (0, topic.id, 0)

        tunnel = self.peer(topic.peer).tunnel

        if tunnel is not None:
            tunnel._queue(held)

        self._signal()

        return self._message_of(held, topic.peer)

    def _send_group(self, group, text, quote, topic, ref):
        """One message, one copy per member, all riding their own tunnels."""

        if group.state != "open":
            raise GospelError("%s is %s" % (group.where, group.state))

        limit = GROUP_TOPIC_MAX if topic is not None else \
            GROUP_REPLY_MAX if quote is not None else GROUP_MAX

        text = self._check_text(text, limit)

        members = group.others

        if not members:
            raise GospelError("no member of %s to send to" % group.where)

        tally = _Tally(self._new_ref(ref), group)

        for id in members:
            target = self.peer(id)
            held = _Held(self._new_ref(None), text, quote)
            held.tally = tally
            held.group = _GTag("text", group.owner, group.id, group.serial)
            held.topic = None if topic is None else (0, topic.id, 0)
            held.since = _ms()
            held.signal = _ms() + GROUP_RETRY_EAGER
            held.backoff = GROUP_RETRY_START
            held.retry = held.signal + held.backoff
            tally.pending += 1

            target.outbox.append(held)

            if target.tunnel is not None:
                target.tunnel._queue(held)

        self.tallies.append(tally)
        self._signal()

        msg = Message(text, peer=self.spi, group=group, topic=topic,
            ref=tally.ref, quote=quote, author=self.spi)
        msg._chat = self

        return msg

    def send_image(self, target, image, name=None, ref=None):
        """
        Send an image and return its Message, to a device id, a Group or a
        Topic: a path, or the bytes of a PNG, JPEG, GIF or WebP of at most
        4 MiB. name is the file name it arrives under, by default that of
        the path.

        It waits in the outbox like a message does, on_sent and on_delivered
        follow it, group copies move the tally. A peer that takes no data
        gets a message saying an image was sent instead.
        """

        if isinstance(target, (Group, Topic)):
            return self._send_group_image(target, image, name, ref)

        self._check_peer(target)
        blob, name = self._image_blob(image, name)

        if target == self.spi:
            msg = Message(DATA_NOTICE, peer=target, ref=self._new_ref(ref),
                author=target)
            msg.name = name
            msg._chat = self

            return msg

        held = self._hold(target, DATA_NOTICE, None, ref, blob, name)
        tunnel = self.peer(target).tunnel

        if tunnel is not None and held.msgid == 0:
            tunnel._queue(held)

        self._signal()

        return self._message_of(held, target)

    def _send_group_image(self, target, image, name, ref):
        if isinstance(target, Topic):
            group, topic = target.group, target
        else:
            group, topic = target, None

        if group is None:
            blob, name = self._image_blob(image, name)
            held = self._hold(target.peer, DATA_NOTICE, None, ref,
                self._tag_blob(blob, topic=target.id), name)
            held.topic = (0, target.id, 0)

            tunnel = self.peer(target.peer).tunnel

            if tunnel is not None and held.msgid == 0:
                tunnel._queue(held)

            self._signal()

            return self._message_of(held, target.peer)

        if group.state != "open":
            raise GospelError("%s is %s" % (group.where, group.state))

        blob, name = self._image_blob(image, name)
        members = group.others

        if not members:
            raise GospelError("no member of %s to send to" % group.where)

        tally = _Tally(self._new_ref(ref), group)

        for id in members:
            target = self.peer(id)
            held = _Held(self._new_ref(None), DATA_NOTICE, None, None, name)
            held.blob = self._tag_blob(blob,
                group=(group.owner, group.id, group.serial),
                topic=None if topic is None else topic.id)
            held.tally = tally
            held.group = _GTag("text", group.owner, group.id, group.serial)
            held.since = _ms()
            held.signal = _ms() + GROUP_RETRY_EAGER
            held.backoff = GROUP_RETRY_START
            held.retry = held.signal + held.backoff
            tally.pending += 1

            target.outbox.append(held)

            if target.tunnel is not None:
                target.tunnel._queue(held)

        self.tallies.append(tally)
        self._signal()

        msg = Message(DATA_NOTICE, peer=self.spi, group=group, topic=topic,
            ref=tally.ref, author=self.spi)
        msg.name = name
        msg._chat = self

        return msg

    @staticmethod
    def _tag_blob(blob, group=None, topic=0):
        """The parcel head for data in a group, a topic, or both."""

        kind = DATA_HEAD.unpack_from(blob, 0)[0]
        extra = b""

        if group is not None:
            kind |= DATA_GROUP
            extra += struct.pack("!BQI", group[0], group[1], group[2])

        if topic:
            kind |= DATA_TOPIC
            extra += struct.pack("!Q", topic)

        return struct.pack("!B", kind) + blob[1:DATA_HEAD.size] + extra + \
            blob[DATA_HEAD.size:]

    #
    # Topics.
    #

    def topic_create(self, target, name, color=0, id=None):
        """
        Set up a topic and return it, under the device with the given id or
        under a Group. id is the random 64-bit number the topic is known
        by, ours to pick when nobody names one. In a group only the owner
        can set one up.
        """

        name = self._check_text(name, TOPIC_NAME_MAX)
        tid = self._new_topic_id() if id is None else id

        if not isinstance(tid, int) or tid == 0 or tid > 0xffffffffffffffff:
            raise GospelError("a topic id is a 64 bit number, not %r" % id)

        if isinstance(target, Group):
            if not target.owned:
                raise GospelError("only the owner of %s sets its topics"
                    % target.where)
            if target.state != "open":
                raise GospelError("%s is %s" % (target.where, target.state))

            topic = Topic(self, tid, name, color & 0xffffff, group=target)

            target.topics[tid] = topic
            self._queue_topic(target, topic)

        else:
            self._check_peer(target)

            topic = Topic(self, tid, name, color & 0xffffff, peer=target)

            self.peer(target).topics[tid] = topic

            held = self._hold(target, name, None, self._new_ref(None))
            held.topic = (1, tid, color & 0xffffff)

            tunnel = self.peer(target).tunnel

            if tunnel is not None:
                tunnel._queue(held)

        self._save_cache()
        self._signal()

        return topic

    def topic_delete(self, topic):
        """
        Remove a topic, from a one-to-one chat or, for the owner, from a
        group. Whatever waits in it is our peers' business from now on.
        """

        if topic.group is not None:
            if not topic.group.owned:
                raise GospelError("only the owner of %s removes its topics"
                    % topic.group.where)

            if topic.group.state == "open":
                self._queue_topic(topic.group, topic, remove=True)

            topic.group.topics.pop(topic.id, None)

        else:
            held = self._hold(topic.peer, "", None, self._new_ref(None))
            held.topic = (1, topic.id, 0)

            tunnel = self.peer(topic.peer).tunnel

            if tunnel is not None:
                tunnel._queue(held)

            self.peer(topic.peer).topics.pop(topic.id, None)

        self._save_cache()
        self._signal()

    #
    # Groups.
    #

    def group_create(self, name="", members=()):
        """
        Set up a group we own and return it. The members are device ids;
        the roster goes out to each of them, and a member that is around
        takes it, learns the group and acks it.
        """

        name = self._check_group_name(name)
        ids = set()

        for id in members:
            self._check_peer(id)
            ids.add(id)

        grp = Group(self, self.spi, self._new_group_id(), serial=1,
            name=name, state="open", members=ids | {self.spi})

        self.groups[grp.key] = grp

        for id in sorted(ids):
            self._emit("on_member_join", grp, self.peer(id))

        self._queue_roster(grp)
        self._save_cache()
        self._signal()

        return grp

    def group_edit(self, group, name=None, members=None, add=None,
        remove=None, end=False):
        """
        Change a group we own: its name, its whole roster, or single
        members in and out, and end it when end is true. The new serial
        goes to everyone who is in it now and to anyone it just removed,
        so nobody keeps writing into a group that changed under them.
        """

        if not group.owned:
            raise GospelError("%s belongs to %02x" % (group.where,
                group.owner))

        if group.state != "open":
            raise GospelError("%s is %s" % (group.where, group.state))

        if name is not None:
            name = self._check_group_name(name)

        before = set(group.members)
        was_name = group.name
        gone = set()

        if end:
            gone = before
            group.state = "ended"

        else:
            if members is not None:
                for id in members:
                    self._check_peer(id)
                wanted = set(members) | {self.spi}
                gone |= before - wanted
                group.members = wanted

            if add:
                for id in add:
                    self._check_peer(id)
                group.members |= set(add) | {self.spi}

            if remove:
                for id in remove:
                    self._check_peer(id)
                gone |= group.members & set(remove)
                group.members -= set(remove)

            if name is not None:
                group.name = name

            gone -= group.members

        group.serial += 1

        if end:
            self._drop_copies(group, before)
        else:
            self._drop_copies(group, gone)

        self._queue_roster(group, also=gone)

        if not end:
            for id in sorted(gone):
                self._emit("on_member_leave", group, self.peer(id))
            for id in sorted(group.members - before):
                self._emit("on_member_join", group, self.peer(id))
            if name is not None and group.name != was_name:
                self._emit("on_name_change", group, group.name)

        if end:
            self._emit("on_group_state", group)

        self._save_cache()
        self._signal()

    def group_leave(self, group):
        """
        Leave a group we are a member of: the owner hears about it and
        sends the others a new roster, our copies wait nowhere.
        """

        if group.state != "open":
            raise GospelError("%s is %s" % (group.where, group.state))

        group.state = "left"

        self._drop_copies(group, group.members)

        held = _Held(self._new_ref(None), "")
        held.group = _GTag("leave", group.owner, group.id, group.serial)
        held.since = _ms()

        target = self.peer(group.owner)
        target.outbox.append(held)

        if target.tunnel is not None:
            target.tunnel._queue(held)

        self._save_cache()
        self._signal()
        self._emit("on_group_state", group)

    def group(self, owner, id):
        """The Group with this owner and id, None if we know no such group."""

        return self.groups.get((owner, id))

    def set_avatar(self, image=None):
        """
        Show peers this picture as ours: a path, or the bytes of a PNG, JPEG,
        GIF or WebP of at most 32 KiB. None, or empty bytes, takes ours away
        and peers drop the one they hold.

        An avatar is not a message: it holds no place in an outbox, gets no
        on_sent or on_delivered, and goes only to the tunnels that take data.
        """

        blob = None

        if image is not None:
            if isinstance(image, (bytes, bytearray, memoryview)):
                data = bytes(image)
            else:
                data = self._image_read(image, AVATAR_MAX)

            if data:
                if len(data) > AVATAR_MAX:
                    raise GospelError("an avatar is at most %d bytes"
                        % AVATAR_MAX)

                if image_type(data) is None:
                    raise GospelError("not a PNG, JPEG, GIF or WebP image")

                blob = DATA_HEAD.pack(DATA_AVATAR, len(AVATAR_NAME),
                    AVATAR_NAME) + data

        if blob == self._avatar:
            return

        self._avatar = blob

        if blob is None:
            self._avatar_hash = 0
            self.features &= ~FEATURE_AVATAR
        else:
            self._avatar_hash = _avatar_hash(data)
            self.features |= FEATURE_AVATAR

        self.avatar_serial += 1

        for target in self.peers.values():
            if target.tunnel is not None:
                target.tunnel._avatar_push()

    @property
    def avatar(self):
        """The bytes peers show for us, None if we show none."""

        if self._avatar is None:
            return None

        return self._avatar[DATA_HEAD.size:]

    def open(self, peer):
        """Say a chat is open, so we keep signaling its peer while it is."""

        self._check_peer(peer)
        self.peer(peer).opened = True
        self._signal()

    def close_chat(self, peer):
        """The mirror of open(); a closed chat still delivers its outbox."""

        self._check_peer(peer)
        self.peer(peer).opened = False
        self._signal()

    def typing(self, on, target=None):
        """
        Say we are typing, in the chat with the given device, in a Topic,
        or in a Group; no target stops typing everywhere at once. Only the
        owner and the members of a group learn that we type in it.
        """

        if target is None:
            self._typing_ctx = None

            for other in self.peers.values():
                other.typing_out = False
                other.typed_topic = 0

            return

        if isinstance(target, Group) or (isinstance(target, Topic)
            and target.group is not None):
            grp = target if isinstance(target, Group) else target.group

            if on and grp.state == "open":
                self._typing_ctx = (grp, 0 if isinstance(target, Group)
                    else target.id)
            else:
                self._typing_ctx = None

            return

        if isinstance(target, Topic):
            self._check_peer(target.peer)
            peer = self.peer(target.peer)
            peer.typing_out = bool(on)
            peer.typed_topic = target.id if on else 0
            return

        self._check_peer(target)
        peer = self.peer(target)
        peer.typing_out = bool(on)
        peer.typed_topic = 0

    def outbox(self, peer):
        """The messages we still hold for a peer, oldest first."""

        self._check_peer(peer)

        return [self._message_of(h, peer) for h in self.peer(peer).outbox]

    def forget(self, peer):
        """Drop everything we still hold for a peer."""

        self._check_peer(peer)
        target = self.peer(peer)
        tunnel = target.tunnel

        for held in list(target.outbox):
            if tunnel is not None and held in tunnel.sendq:
                tunnel.sendq.remove(held)
            if tunnel is not None and tunnel.xfer is not None and \
                tunnel.xfer.held is held:
                tunnel.xfer = None
            if held.tally is not None:
                self._tally_update(held.tally, 0)
            target.outbox.remove(held)

    def peer(self, id):
        """The Peer for a device id, creating it if we have not seen it."""

        self._check_peer(id)

        if id not in self.peers:
            self.peers[id] = Peer(self, id)

        return self.peers[id]

    def roster(self):
        """Peers worth showing: around, in a group of ours, or with history."""

        return [p for p in sorted(self.peers.values(), key=lambda x: x.id)
            if p.present or p.member or p.active or p.outbox]

    def tunnel_online(self, peer):
        """True if a live tunnel reaches this peer right now."""

        target = self.peer(peer)

        return target.tunnel is not None and target.tunnel.alive

    def link(self, peer):
        """How we reach a peer: 'none', 'connecting', 'relay' or 'p2p'."""

        tunnel = self.peer(peer).tunnel

        if tunnel is None:
            return "none"
        if not tunnel.alive:
            return "connecting"

        return "relay" if tunnel.relay else "p2p"

    def status(self):
        """A snapshot for a status line: who we can reach and how."""

        return {
            "id": "%02x" % self.spi,
            "nickname": self.nickname,
            "groups": [g.where for g in self.groups.values()
                if g.state == "open"],
            "cathedral": self.cathedrals[0] if self.cathedrals else None,
            "liturgy": self.signaling is not None and self.signaling.alive,
            "liturgy_group": "%04x" % self.config.group if self.presence
                else None,
            "present": sum(1 for p in self.peers.values() if p.present),
            "held": sum(len(p.outbox) for p in self.peers.values()),
            "callable": sorted("%02x" % p for p in self.callable),
            "call": None if self.active_call is None else {
                "peer": "%02x" % self.active_call.peer.id,
                "state": self.active_call.state,
                "link": self.active_call.link,
            },
            "rx": self.rx,
            "tx": self.tx,
        }

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    #
    # The loop.
    #

    def tick(self):
        """One timer pass: cathedrals, keys, tunnels, heartbeats, sending."""

        now = _ms()

        for lit in (self.signaling, self.presence, self.call_signaling):
            if lit is None:
                continue

            lit.check(now)

        if self.presence is not None:
            self.presence.poll_all()

        for id in range(1, PEERS_PER_FLOCK):
            if id == self.spi:
                continue

            target = self.peers.get(id)

            if target is None:
                continue

            if target.present and now - target.pushed >= PRESENT_EXPIRE:
                target.present = False

            self._tunnel_check(target)

        self._group_copies(now)

        self._tallies_report()
        self._signal()
        self._calls(now)

    def add_reader(self, fd, callback):
        """
        Watch a file descriptor with the chat's own loop, so a program can
        mix stdin, a pipe or a timerfd into run() without threads.
        """

        self._selector.register(fd, selectors.EVENT_READ,
            lambda source: callback(source))

    def remove_reader(self, fd):
        try:
            self._selector.unregister(fd)
        except (KeyError, ValueError):
            pass

    def poll(self, timeout=1.0):
        """Wait up to timeout for traffic, then run one tick()."""

        if self._busy():
            timeout = min(timeout, BUSY_POLL)

        try:
            for key, _ in self._selector.select(timeout):
                key.data(key.fileobj)
        except OSError:
            pass
        except ValueError:
            pass

        self.tick()

    def run(self):
        """Block serving the chat until stop() or close(), Ctrl-C included."""

        try:
            while self._running:
                self.poll(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
            self.close()

    def stop(self):
        """Ask a running run() to return."""

        self._running = False

    @property
    def running(self):
        """Whether the chat is live, which stops at stop() and close()."""

        return self._running

    def close(self):
        """Tear down every tunnel, liturgy, context and socket we opened."""

        if self._closing:
            return

        self._closing = True
        self._running = False

        if self.active_call is not None:
            self.active_call.abort("local")
            self._call_finish(self.active_call)

        if self.call_signaling is not None:
            self.call_signaling.close()
            self.call_signaling = None

        for target in list(self.peers.values()):
            if target.tunnel is not None:
                target.tunnel.close()

        if self.signaling is not None:
            self.signaling.close()
            self.signaling = None

        if self.presence is not None:
            self.presence.close()
            self.presence = None

        for owner in list(self._owners.values()):
            owner.close()

        self._owners.clear()

        try:
            self._selector.close()
        except Exception:
            pass

    #
    # Hooks, as no-ops a subclass may override or an instance may replace.
    #

    def on_message(self, msg):
        pass

    def on_data(self, msg):
        pass

    def on_avatar(self, peer):
        pass

    def on_sent(self, ref, msg):
        pass

    def on_delivered(self, ref, msg):
        pass

    def on_group_delivered(self, ref, group, acked, pending):
        pass

    def on_peer(self, peer):
        pass

    def on_peer_gone(self, peer):
        pass

    def on_name(self, peer):
        pass

    def on_typing(self, peer, typing, where):
        pass

    def on_topic_create(self, topic):
        pass

    def on_topic_delete(self, topic):
        pass

    def on_roster(self, group):
        pass

    def on_name_change(self, group, name):
        pass

    def on_member_join(self, group, peer):
        pass

    def on_member_leave(self, group, peer):
        pass

    def on_group_state(self, group):
        pass

    def on_offline(self):
        pass

    def on_call_ring(self, call):
        pass

    def on_call_talking(self, call):
        pass

    def on_call_audio(self, call, pcm):
        pass

    def on_call_end(self, call, reason):
        pass

    #
    # Plumbing: contexts, sockets, and the callbacks they call us on.
    #

    def _new_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.bind(("0.0.0.0", 0))

        return sock

    def _new_context(self, owner, kek, mtu=None):
        ctx = libkyrka.alloc()

        self._owners[id(ctx)] = owner

        if self.shroud:
            ctx.shroud_enable()

        ctx.mtu_size(mtu or self.mtu)
        ctx.event_callback(self._event, None)
        ctx.heaven_callback(self._heaven, owner)
        ctx.purgatory_callback(self._purgatory, owner)

        if kek:
            ctx.device_kek_load(self.config.kek)

        ctx.cathedral_secret_load(self.config.cathedral_secret)
        ctx.cathedral_cosk_load(self.config.cathedral_cosk)

        return ctx

    def _cathedral_cfg(self, owner, tunnel, group, flock, remembrance, hops):
        chat = self

        def cathedral_send(ctx, data, magic, udata):
            chat._cathedral_send(owner, magic, data)

        if tunnel == 0:
            raise GospelError("a tunnel id of 0 is reserved")

        return {
            "udata": None,
            "send": cathedral_send,
            "flock_src": flock,
            "flock_dst": flock,
            "group": group,
            "tunnel": tunnel,
            "identity": self.cathedral_id,
            "hidden": False,
            "remembrance": remembrance,
            "hops": hops,
        }

    def _cathedral_send(self, owner, magic, data):
        addr = owner.cathedral.addr

        if magic == libkyrka.KYRKA_CATHEDRAL_NAT_MAGIC:
            addr = (addr[0], self.nat_port)

        self._send(owner.sock, data, addr)

    def _register(self, sock, owner):
        self._selector.register(sock, selectors.EVENT_READ,
            lambda fd, owner=owner: self._read(fd, owner))

    def _read(self, sock, owner):
        ctx = owner.ctx

        if ctx is None:
            return

        for _ in range(64):
            try:
                data, from_addr = sock.recvfrom(1500)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return

            if not data:
                continue

            self.rx += len(data)
            owner.source = from_addr

            if isinstance(owner, _Link):
                if from_addr == owner.cathedral.addr:
                    owner.cathedral.last = _ms()
                    owner.cathedral.alive = True
                    owner.cathedral.timeout = CATHEDRAL_TIMEOUT

                    if self.p2p:
                        owner._abandon_p2p()
                elif self.p2p:
                    owner._follow_p2p()
            else:
                owner.cathedral.last = _ms()
                owner.cathedral.alive = True
                owner.cathedral.timeout = CATHEDRAL_TIMEOUT
                owner.alive = True

            shroud = libkyrka.KYRKA_PACKET_SHROUD_PEER \
                if isinstance(owner, _Link) and \
                from_addr != owner.cathedral.addr else \
                libkyrka.KYRKA_PACKET_SHROUD_CATHEDRAL

            self._purgatory_input(ctx, data, shroud)

    def _next_token(self):
        self._tokens += 1

        return self._tokens

    def _heaven(self, ctx, data, seq, owner):
        if isinstance(owner, _Link):
            owner.on_frame(data)

    def _purgatory(self, ctx, data, seq, owner):
        self._send(owner.sock, data, owner.addr)

    def _event(self, ctx, event, info, udata):
        owner = self._owners.get(id(ctx))

        if owner is None:
            return

        if isinstance(owner, _Liturgy):
            self._liturgy_event(owner, event, info)
        else:
            self._tunnel_event(owner, event, info)

    def _liturgy_event(self, lit, event, info):
        if event == libkyrka.KYRKA_EVENT_LITURGY_RECEIVED:
            peers = info.get("peers")

            if peers is None or len(peers) != PEERS_PER_FLOCK:
                return

            lit.alive = True
            lit.last = _ms()
            lit.cathedral.alive = True
            lit.cathedral.last = _ms()
            lit.cathedral.timeout = CATHEDRAL_TIMEOUT

            if lit is self.signaling:
                self._present(peers)
            elif lit is self.call_signaling:
                self._call_push(peers)
            elif lit is self.presence:
                self.callable = set(id for id in range(1, PEERS_PER_FLOCK)
                    if peers[id] and id != self.spi)
        elif event == libkyrka.KYRKA_EVENT_REMEMBRANCE_RECEIVED:
            self._more_cathedrals(info.get("cathedrals") or [])

    def _tunnel_event(self, tun, event, info):
        if event == libkyrka.KYRKA_EVENT_KEYS_INFO:
            if info.get("tx", 0) == 0 or tun.online:
                return

            tun.online = _ms()
            tun.last_rx = _ms()
            tun.next_notify = 0
            tun.went_online()
        elif event == libkyrka.KYRKA_EVENT_KEYS_ERASED:
            tun.p2p_verify = 0
            tun.addr = tun.cathedral.addr
            self._p2p_active(tun.ctx, 0)
        elif event == libkyrka.KYRKA_EVENT_PEER_DISCOVERY:
            self._peer_discovery(tun, info)

    def _peer_discovery(self, tun, info):
        """The cathedral told us where our peer is, maybe we can reach it."""

        if not self.p2p:
            return

        ip = info.get("ip", 0)
        port = info.get("port", 0)

        if ip == 0 or port == 0:
            return

        addr = self._addr(ip, port)

        hairpin = bool(info.get("flags", 0) &
            libkyrka.KYRKA_INFO_FLAG_SAME_EXTERNAL_IPV4)

        tun.p2p_addr = tun.cathedral.addr if hairpin or addr[0] \
            .startswith("127.") else addr

        if _ms() < tun.p2p_retry and tun.p2p_addr == tun.p2p_failed:
            tun.p2p_addr = tun.cathedral.addr

        if tun.p2p_addr == tun.addr:
            return

        tun.addr = tun.p2p_addr

        if tun.addr == tun.cathedral.addr:
            tun.p2p_verify = 0
            self._p2p_active(tun.ctx, 0)
            return

        tun.p2p_rx = _ms()
        tun.p2p_verify = _ms() + tun.VERIFY
        tun.holepunch = _ms() + HOLEPUNCH
        tun.next_heartbeat = _ms()
        self._p2p_active(tun.ctx, 1)

    #
    # Peers, presence and membership.
    #

    def _present(self, peers):
        """The cathedral says which peers signal us, so we can reach them."""

        for id in range(1, PEERS_PER_FLOCK):
            if id == self.spi:
                continue

            # The cathedral pushes each peer that signals us on its own.
            if not peers[id]:
                continue

            target = self.peer(id)
            target.pushed = _ms()

            if not target.present:
                target.present = True
                self._emit("on_peer", target)

    #
    # Groups: rosters in, rosters out, and what a roster means.
    #

    def _group_check(self, sender, owner, gid, serial):
        """
        What to do with a frame that came in for a group: store it, drop it
        without saying so, or hold it until the roster with its serial
        reaches us. The owner counts as a member, like Vigil's does.
        """

        grp = self.groups.get((owner, gid))

        if grp is None:
            return "hold"

        if grp.state != "open":
            return "drop"

        if serial > grp.serial:
            return "hold"

        if sender == owner or sender in grp.members:
            return "store"

        return "drop"

    def _apply_roster(self, owner, gid, serial, state, bits, name, msgid,
        tunnel):
        """
        A roster arrived from the owner of a group. Take it, tell the
        application what changed, and settle whatever its serial covers.
        """

        key = (owner, gid)
        grp = self.groups.get(key)
        members = _roster_members(bits)

        tunnel.peer.active = _ms()

        if grp is not None and serial <= grp.serial:
            tunnel.send_ack(msgid)
            return

        if grp is not None and grp.state in ("left", "ended"):
            tunnel.send_ack(msgid)
            return

        ours = state == GROUP_OPEN and self.spi in members

        if state == GROUP_ENDED:
            state_str = "ended"
        elif not ours:
            state_str = "removed"
        else:
            state_str = "open"

        if grp is None and state_str != "open":
            tunnel.send_ack(msgid)
            return

        before = set(grp.members) if grp is not None else set()
        old_name = grp.name if grp is not None else None
        first = grp is None or grp.state == "removed"

        if grp is None:
            grp = Group(self, owner, gid)
            self.groups[key] = grp

        grp.serial = serial
        grp.name = name
        grp.state = state_str
        grp.members = members

        self._emit("on_roster", grp)

        if not first:
            for peer_id in sorted(members - before):
                if peer_id != self.spi:
                    self._emit("on_member_join", grp, self.peer(peer_id))
            for peer_id in sorted(before - members):
                if peer_id != self.spi:
                    self._emit("on_member_leave", grp, self.peer(peer_id))
            if name != old_name:
                self._emit("on_name_change", grp, name)

        if first and state_str == "open":
            self._emit("on_group_state", grp)

        if state_str != "open":
            self._drop_copies(grp, before | members)
            self._emit("on_group_state", grp)
        else:
            self._drop_copies(grp, before - members)

        self._save_cache()
        tunnel.send_ack(msgid)
        self._check_held(grp)

    def _check_held(self, grp):
        """A roster moved, so look at what was waiting for one."""

        for target in self.peers.values():
            if target.tunnel is None:
                continue
            for slot in target.tunnel.seen:
                if slot.msgid != 0 and slot.hold is not None and \
                    slot.hold[1][:2] == grp.key:
                    target.tunnel._check_hold(slot)

    def _member_left(self, member, gid, msgid, tunnel):
        """One of our groups lost a member, its roster moves to the next."""

        grp = self.groups.get((self.spi, gid))

        tunnel.peer.active = _ms()

        if grp is None or not grp.owned or grp.state != "open":
            tunnel.send_ack(msgid)
            return

        if member not in grp.members:
            tunnel.send_ack(msgid)
            return

        grp.members.discard(member)
        grp.serial += 1

        self._drop_copies(grp, {member})
        self._queue_roster(grp)
        self._save_cache()
        self._signal()

        tunnel.send_ack(msgid)
        self._emit("on_member_leave", grp, self.peer(member))

    def _drop_copies(self, grp, ids):
        """Stop holding group copies for these members, they will not ack."""

        for id in ids:
            target = self.peers.get(id)

            if target is None:
                continue

            for held in list(target.outbox):
                if held.group is None or held.group.id != grp.id or \
                    held.group.owner != grp.owner:
                    continue

                if target.tunnel is not None:
                    if held in target.tunnel.sendq:
                        target.tunnel.sendq.remove(held)
                    if target.tunnel.xfer is not None and \
                        target.tunnel.xfer.held is held:
                        target.tunnel.xfer = None

                target.outbox.remove(held)

                if held.tally is not None:
                    self._tally_update(held.tally, 0)

    def _topic_set(self, peer, gtag, tid, color, name):
        """A topic was set up in a chat or a group, take it in and say so."""

        grp = self.groups.get(gtag[:2]) if gtag is not None else None

        if grp is not None:
            topic = grp.topics.get(tid)
            if topic is None:
                topic = Topic(self, tid, name, color, group=grp)
                grp.topics[tid] = topic
            topic.name, topic.color = name, color
        else:
            topic = peer.topics.get(tid)
            if topic is None:
                topic = Topic(self, tid, name, color, peer=peer.id)
                peer.topics[tid] = topic
            topic.name, topic.color = name, color

        self._save_cache()
        self._emit("on_topic_create", topic)

    def _topic_remove(self, peer, gtag, tid):
        """A topic is gone, whatever waits under it is out of reach now."""

        grp = self.groups.get(gtag[:2]) if gtag is not None else None
        known = grp.topics if grp is not None else peer.topics
        topic = known.get(tid)

        if topic is None:
            topic = Topic(self, tid, peer=None if grp is not None
                else peer.id, group=grp)

        known.pop(tid, None)

        self._save_cache()
        self._emit("on_topic_delete", topic)

    def _typing_state(self, peer):
        """What our heartbeats say about typing, for this peer's tunnel."""

        target = self.peers.get(peer)
        typed = target is not None and target.typing_out
        owner = group = 0
        topic = target.typed_topic if typed and target else 0

        if self._typing_ctx is not None:
            grp, tid = self._typing_ctx

            if peer == grp.owner or peer in grp.members:
                owner, group, topic = grp.owner, grp.id, tid

        return (typed, owner, group, topic)

    def _typing_seen(self, peer, typing, owner, group, topic):
        """Whether a peer is typing for us to see, and where it types."""

        where = None

        if group != 0:
            grp = self.groups.get((owner, group))

            if grp is None:
                return (typing, None)

            if peer.id != owner and peer.id not in grp.members:
                return (typing, None)

            where = grp.topics.get(topic) if topic != 0 else grp

            return (True, where)

        if typing and topic != 0:
            where = peer.topics.get(topic)

        return (typing, where)

    #
    # Outboxes, tunnels and signaling.
    #

    def _hold(self, peer, text, quote, ref, blob=None, name=None):
        """Add a message to a peer outbox, unless we already hold that ref."""

        target = self.peer(peer)
        ref = self._new_ref(ref)

        for held in target.outbox:
            if held.ref == ref:
                return held

        held = _Held(ref, text, quote, blob, name)
        target.outbox.append(held)
        target.active = _ms()

        return held

    def _image_blob(self, image, name):
        """What goes on the wire for an image, and the name it goes under."""

        if isinstance(image, (bytes, bytearray, memoryview)):
            data = bytes(image)
        else:
            data = self._image_read(image)

            if name is None:
                name = os.path.basename(os.fspath(image))

        if len(data) > DATA_MAX:
            raise GospelError("an image is at most %d bytes" % DATA_MAX)

        kind = image_type(data)

        if kind is None:
            raise GospelError("not a PNG, JPEG, GIF or WebP image")

        if name is None:
            name = "image.%s" % kind

        raw = _data_name(name)

        return DATA_HEAD.pack(DATA_IMAGE, len(raw), raw) + data, name

    @staticmethod
    def _image_read(path, limit=DATA_MAX):
        try:
            with open(path, "rb", opener=lambda p, flags: os.open(p,
                flags | os.O_NONBLOCK)) as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    raise GospelError("%s is not a file" % path)

                return f.read(limit + 1)
        except (OSError, TypeError) as e:
            raise GospelError("cannot read the image: %s" % e)

    def _new_ref(self, ref):
        if ref is not None:
            return ref

        self._refs += 1

        return self._refs

    @staticmethod
    def _new_group_id():
        """A random 64-bit id for a group, never zero."""

        while True:
            id = struct.unpack("!Q", os.urandom(8))[0]

            if id != 0:
                return id

    @staticmethod
    def _new_topic_id():
        """A random 64-bit id for a topic, never zero."""

        return GospelChat._new_group_id()

    @staticmethod
    def _check_group_name(name):
        if not isinstance(name, str):
            raise GospelError("a group name is text")

        raw = _normalize(name.encode("utf-8"))

        if len(raw) > GROUP_NAME_MAX:
            raise GospelError("a group name is at most %d bytes"
                % GROUP_NAME_MAX)

        return raw.decode("utf-8")

    @staticmethod
    def _topic_of(topic):
        if topic is None or isinstance(topic, Topic):
            return topic

        raise GospelError("a message in a topic needs that Topic")

    def _signal_want(self, target):
        """Do we want the cathedral to tell this peer we are around?"""

        if target.id == self.spi:
            return 0

        if self.signal_all:
            return 1

        if self._outbox_signal(target):
            return 1

        if target.opened:
            return 1

        if target.active and _ms() - target.active < TUNNEL_IDLE:
            return 1

        tunnel = target.tunnel

        if target.present and (tunnel is None or not tunnel.alive):
            return 1

        return 0

    def _outbox_signal(self, target):
        """
        Whether what we hold for this peer wants it signaled now. Plain
        messages do until they are acked; group copies ask again with a
        backoff, so a member that has been away for hours is not woken
        every minute for what it can miss anyway.
        """

        tunnel = target.tunnel

        if target.outbox and tunnel is not None and tunnel.alive:
            return 1

        for held in target.outbox:
            if held.group is None:
                return 1

            if _ms() < held.signal:
                return 1

            if _ms() >= held.retry:
                held.backoff = min(held.backoff * 2, GROUP_RETRY_MAX)
                held.signal = _ms() + GROUP_RETRY_WINDOW
                held.retry = _ms() + held.backoff
                return 1

        return False

    def _busy(self):
        """Whether data or a call is on its way to or from one of our peers."""

        if self.active_call is not None:
            return True

        for target in self.peers.values():
            tunnel = target.tunnel

            if tunnel is None:
                continue

            if tunnel.rxfer is not None:
                return True

            if tunnel.xfer is not None and not tunnel.xfer.done:
                return True

        return False

    def _signal(self):
        if self.signaling is None:
            return

        if self.signal_all:
            want = bytearray(b"\x01" * PEERS_PER_FLOCK)
            want[self.spi] = 0
        else:
            want = bytearray(PEERS_PER_FLOCK)

            for id, target in self.peers.items():
                want[id] = self._signal_want(target)

        self.signaling.signal(want)

    def _tunnel_check(self, target):
        """Have a tunnel with this peer if we should, and look after it."""

        current = target.tunnel
        want = target.present

        if current is not None and current.alive and \
            self._signal_want(target):
            want = True

        if not want:
            if current is not None:
                current.close()
            return

        if current is None:
            current = _Tunnel(self, target)
            current.configure()

        current.manage()

    def _cathedral_pick(self, cathedral):
        """Move a context to another cathedral, from the ones we know of."""

        if len(self.cathedrals) > 1:
            self._switch = (self._switch + 1) % len(self.cathedrals)
            cathedral.addr = self.cathedrals[self._switch]

        cathedral.last = _ms()
        cathedral.alive = False
        cathedral.timeout = CATHEDRAL_TIMEOUT_INIT

    def _more_cathedrals(self, entries):
        """Cathedrals a remembrance told us about, on top of our own."""

        for ip, port in entries:
            if port == 0 or len(self.cathedrals) >= CATHEDRALS_MAX:
                continue

            addr = self._addr(ip, port)

            if addr not in self.cathedrals:
                self.cathedrals.append(addr)

    #
    # Calls.
    #

    def _call_liturgy(self):
        """The liturgy calls signal in, which a Vigil has from the start."""

        if self.call_signaling is None:
            self.call_signaling = _Liturgy(self, self.config.group, True,
                CALL_DOMAIN)
            self.call_signaling.configure()

        return self.call_signaling

    def _call_open(self, peer, mode):
        call = Call(self, self.peer(peer), mode,
            self.call_signaling.cathedral.addr)
        call.configure()

        self.active_call = call

        return call

    def _call_push(self, peers):
        """The cathedral pushes each peer signaling us, with its call."""

        now = _ms()

        for id in range(1, PEERS_PER_FLOCK):
            if id == self.spi or not peers[id]:
                continue

            seen = self._callers.setdefault(id, [0, 0, 0])
            seen[0] = peers[id]
            seen[1] = now

    def _call_signaled(self, call):
        """Whether the signaling still says there is a call with this peer."""

        return call.wants_signal() or call.peer.id in self._callers

    def _calls(self, now):
        """Who is calling, the call we are on, what the cathedral hears."""

        lit = self.call_signaling

        if lit is None:
            return

        for id, seen in list(self._callers.items()):
            if now - seen[1] >= PRESENT_EXPIRE:
                del self._callers[id]

        if self.take_calls and self.active_call is None:
            self._call_incoming()

        call = self.active_call

        if call is not None:
            call.manage()

            if call.ending is not None:
                self._call_finish(call)

        call = self.active_call
        want = bytearray(PEERS_PER_FLOCK)

        if call is not None and call.wants_signal():
            want[call.peer.id] = call.serial

        lit.signal(want)

    def _call_incoming(self):
        """Start on a call we have not dealt with yet, the first in line."""

        for id, seen in self._callers.items():
            if seen[0] != seen[2]:
                self._call_open(id, CALL_RING)
                return

    def _call_finish(self, call):
        """It is over: whatever serial it signals now is not a new call."""

        seen = self._callers.get(call.peer.id)

        if seen is not None:
            seen[2] = seen[0]

        call.reason = call.ending
        call.close()

        if self.active_call is call:
            self.active_call = None

        self._emit("on_call_end", call, call.reason)

    #
    # Tallies and the copies behind them.
    #

    def _tally_update(self, tally, acked):
        if tally is None or tally.pending == 0:
            return

        tally.pending -= 1
        tally.report = True

        if acked:
            tally.acked += 1

    def _tallies_report(self):
        for tally in list(self.tallies):
            if not tally.report:
                continue

            tally.report = False

            if tally.pending == 0:
                self.tallies.remove(tally)

            self._emit("on_group_delivered", tally.ref, tally.group,
                tally.acked, tally.pending)

    def _group_copies(self, now):
        """
        Look after what we hold for members: give up on a copy after three
        days, and let an owner push a roster again to a member that missed
        one for that long.
        """

        for target in list(self.peers.values()):
            tunnel = target.tunnel

            for held in list(target.outbox):
                if held.group is None or now - held.since < GROUP_GIVEUP:
                    continue

                if tunnel is not None:
                    if held in tunnel.sendq:
                        tunnel.sendq.remove(held)
                    if tunnel.xfer is not None and tunnel.xfer.held is held:
                        tunnel.xfer = None

                target.outbox.remove(held)

                if held.tally is not None:
                    self._tally_update(held.tally, 0)
                    continue

                grp = self.groups.get((held.group.owner, held.group.id))

                if grp is not None and grp.owned and held.group.kind in (
                    "roster", "topic"):
                    grp.stale.add(target.id)

        for grp in self.groups.values():
            if not grp.owned or grp.state != "open" or not grp.stale:
                continue

            for id in sorted(grp.stale):
                target = self.peers.get(id)

                if target is None or not (target.present or
                    (target.tunnel is not None and target.tunnel.alive)):
                    continue

                grp.stale.discard(id)
                self._queue_roster(grp, only={id})

                for topic in grp.topics.values():
                    self._queue_topic(grp, topic, only={id})

    def _queue_roster(self, grp, also=(), only=None):
        """One roster copy for every member we should keep up to date."""

        state = GROUP_ENDED if grp.state == "ended" else GROUP_OPEN

        targets = (grp.members | set(also)) - {self.spi} if only is None \
            else set(only) - {self.spi}

        for id in sorted(targets):
            target = self.peer(id)
            held = _Held(self._new_ref(None), grp.name)
            held.group = _GTag("roster", grp.owner, grp.id, grp.serial,
                state, _roster_bits(grp.members))
            held.since = _ms()
            held.signal = _ms() + GROUP_RETRY_EAGER
            held.backoff = GROUP_RETRY_START
            held.retry = held.signal + held.backoff

            target.outbox.append(held)

            if target.tunnel is not None:
                target.tunnel._queue(held)

    def _queue_topic(self, grp, topic, remove=False, only=None):
        """One topic copy per member, the same framing as a group message."""

        targets = grp.others if only is None else \
            sorted(set(only) & grp.members - {self.spi})

        for id in targets:
            target = self.peer(id)
            held = _Held(self._new_ref(None), "" if remove else topic.name)
            held.topic = (1, topic.id, 0 if remove else topic.color)
            held.group = _GTag("topic", grp.owner, grp.id, grp.serial)
            held.since = _ms()
            held.signal = _ms() + GROUP_RETRY_EAGER
            held.backoff = GROUP_RETRY_START
            held.retry = held.signal + held.backoff

            target.outbox.append(held)

            if target.tunnel is not None:
                target.tunnel._queue(held)

    #
    # Messages on their way to the caller.
    #

    def _message_of(self, held, peer):
        msg = Message(held.text, peer=peer, ref=held.ref, quote=held.quote,
            author=self.spi)

        if held.group is not None:
            msg.group = self.groups.get((held.group.owner, held.group.id))

        if held.topic is not None and held.topic[1] != 0 and \
            msg.group is None:
            msg.topic = self.peers.get(peer).topics.get(held.topic[1]) \
                if peer in self.peers else None

        msg.id = held.msgid
        msg.delivered = held.delivered
        msg.name = held.name
        msg._chat = self

        if held.age != 0:
            msg.ts = time.time() - (_ms() - held.age) / 1000.0

        return msg

    def _quote_of(self, to):
        if isinstance(to, Quote):
            return to

        if isinstance(to, Message):
            return Quote(0 if to.author == self.spi else to.author, to.hash)

        raise GospelError("a reply needs the Message or Quote it answers")

    def _emit(self, hook, *args):
        getattr(self, hook)(*args)

    def _own_name(self, cfg):
        """
        Work out whether we have a signed name worth sending, and say why
        not when we do not. Only our own instance and our own KEK id go
        into this.
        """

        if not cfg.name_signature and not cfg.name_pubkey:
            return "no signed name in the configuration"

        if not cfg.name_signature or not cfg.name_pubkey:
            return "configuration has half of a signed name"

        if len(cfg.name_signature) != SIGNATURE_LEN or \
            len(cfg.name_pubkey) != NAME_PUBKEY_LEN:
            return "signed name is the wrong size"

        if not cfg.instance or not _instance_valid(cfg.instance.encode()):
            return "instance is not a name that can be signed"

        verify = _Verifier.get()

        if verify is None:
            return _Verifier.reason()

        try:
            good = verify(cfg.name_signature,
                name_message(cfg.cathedral_flock, cfg.spi, cfg.instance),
                cfg.name_pubkey)
        except Exception:
            return "the ed25519 check blew up"

        if not good:
            return "our signature does not verify against our instance"

        self.named = True
        self.name_instance = cfg.instance.encode("utf-8")
        self.name_proof = cfg.name_signature

        return "signed as %s" % cfg.instance

    def _check_name(self, peer, features, instance, signature):
        """
        Take the signed name off a heartbeat. What should have been signed
        is rebuilt from our own flock and the id of the peer that sent it,
        never from anything the peer tells us, so a device cannot spend the
        signed name of another device.
        """

        name = instance.split(b"\x00", 1)[0]

        if not (features & FEATURE_NAME):
            peer.set_name("", False)
            return

        if not name or len(signature) != SIGNATURE_LEN or \
            not _instance_valid(name) or not self.name_pubkey:
            peer.set_name("", False)
            return

        verify = _Verifier.get()

        if verify is None:
            return

        try:
            good = verify(signature,
                name_message(self.flock, peer.id, name), self.name_pubkey)
        except Exception:
            good = False

        if not good:
            peer.set_name("", False)
            return

        peer.set_name(name.decode("utf-8", "replace"), True)

    def _mention_names(self):
        names = [self.nickname, self.instance, "%02x" % self.spi]

        return set(n.lower() for n in names if n)

    def _forget(self, owner):
        ctx = getattr(owner, "ctx", None)

        if ctx is not None:
            self._owners.pop(id(ctx), None)

        try:
            self._selector.unregister(owner.sock)
        except (KeyError, ValueError):
            pass

        try:
            owner.sock.close()
        except OSError:
            pass

        owner.ctx = None

    def _resolve(self, hosts):
        for host, port in hosts:
            try:
                infos = socket.getaddrinfo(host, port, socket.AF_INET,
                    socket.SOCK_DGRAM)
            except socket.gaierror as e:
                raise GospelError("cathedral %s:%d does not resolve: %s"
                    % (host, port, e))

            for info in infos:
                addr = (info[4][0], info[4][1])

                if addr not in self.cathedrals:
                    self.cathedrals.append(addr)

        if not self.cathedrals:
            raise GospelError("no cathedral to talk to")

    @staticmethod
    def _addr(ip, port):
        """An address from libkyrka, which keeps it in network byte order."""

        return (socket.inet_ntoa(struct.pack("=I", ip & 0xffffffff)),
            socket.ntohs(port))

    #
    # The roster cache, the one thing this module keeps between runs. A
    # device's groups go into a file of their own under the state dir so
    # two chats in one process do not trample each other.
    #

    def _load_cache(self):
        """Take back the groups and topics we knew, rosters are not asked
        for again, a member that lost one is lost to its group."""

        try:
            with open(self.roster_cache, "rb") as f:
                data = json.loads(f.read().decode("utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            raise GospelError("%s is not a roster cache: %s" % (
                self.roster_cache, e))

        for entry in data.get("groups", []):
            grp = Group(self, int(entry["owner"], 16), int(entry["id"], 16),
                serial=entry["serial"], name=entry.get("name", ""),
                state=entry.get("state", "open"),
                members=set(int(m, 16) for m in entry.get("members", [])))

            for t in entry.get("topics", []):
                topic = Topic(self, int(t["id"], 16), t.get("name", ""),
                    int(t.get("color", "0"), 16), group=grp)
                grp.topics[topic.id] = topic

            grp.stale = set(int(s, 16) for s in entry.get("stale", []))
            self.groups[grp.key] = grp

        for key, topics in data.get("peer_topics", {}).items():
            target = self.peer(int(key, 16))

            for t in topics:
                topic = Topic(self, int(t["id"], 16), t.get("name", ""),
                    int(t.get("color", "0"), 16), peer=target.id)
                target.topics[topic.id] = topic

    def _save_cache(self):
        """Write the cache under a name and move it in, never half a file."""

        if not self.roster_cache:
            return

        groups = []

        for grp in self.groups.values():
            groups.append({
                "owner": "%02x" % grp.owner,
                "id": "%016x" % grp.id,
                "serial": grp.serial,
                "state": grp.state,
                "name": grp.name,
                "members": sorted("%02x" % m for m in grp.members),
                "topics": [{"id": "%016x" % t.id, "name": t.name,
                    "color": "%06x" % t.color} for t in grp.topics.values()],
                "stale": sorted("%02x" % s for s in grp.stale),
            })

        peers = {}

        for target in self.peers.values():
            if not target.topics:
                continue
            peers["%02x" % target.id] = [{"id": "%016x" % t.id,
                "name": t.name, "color": "%06x" % t.color}
                for t in target.topics.values()]

        tmp = self.roster_cache + ".tmp"
        data = json.dumps({"groups": groups, "peer_topics": peers})

        try:
            os.makedirs(os.path.dirname(self.roster_cache), exist_ok=True)

            with open(tmp, "wb") as f:
                f.write(data.encode("utf-8"))

            os.replace(tmp, self.roster_cache)
        except OSError as e:
            raise GospelError("cannot write the roster cache: %s" % e)

    #
    # libkyrka calls that are allowed to say no.
    #

    @staticmethod
    def _manage(ctx):
        try:
            ctx.key_manage()
        except RuntimeError:
            pass

    @staticmethod
    def _notify(ctx):
        try:
            ctx.cathedral_notify()
        except RuntimeError:
            pass

    @staticmethod
    def _liturgy(ctx, peers):
        try:
            if peers is None:
                ctx.cathedral_liturgy()
            else:
                ctx.cathedral_liturgy(bytes(peers))
        except RuntimeError:
            pass

    @staticmethod
    def _purgatory_input(ctx, data, shroud):
        try:
            ctx.purgatory_input(data, shroud)
        except RuntimeError:
            pass

    @staticmethod
    def _heaven_input(ctx, data, shroud):
        try:
            ctx.heaven_input(data, shroud)
            return True
        except RuntimeError:
            return False

    @staticmethod
    def _p2p_active(ctx, on):
        try:
            ctx.p2p_active(1 if on else 0)
        except RuntimeError:
            pass

    @staticmethod
    def _nat_detection(ctx):
        try:
            ctx.cathedral_nat_detection()
        except RuntimeError:
            pass

    def _send(self, sock, data, addr):
        try:
            sock.sendto(data, addr)
            self.tx += len(data)
            return True
        except OSError:
            return False

    #
    # Checks.
    #

    @staticmethod
    def _check_peer(peer):
        if not isinstance(peer, int) or not 1 <= peer < PEERS_PER_FLOCK:
            raise GospelError("a peer id is between 01 and %02x"
                % (PEERS_PER_FLOCK - 1))

    @staticmethod
    def _check_text(text, limit=MESSAGE_MAX):
        if isinstance(text, (bytes, bytearray)):
            raise GospelError("pass a str, bytes are not checked for UTF-8")

        if not isinstance(text, str):
            raise GospelError("a message is text")

        data = _normalize(text.encode("utf-8"))

        if not data:
            raise GospelError("a message is not empty")

        if len(data) > limit:
            raise GospelError("a message is at most %d bytes, this is %d"
                % (limit, len(data)))

        return data.decode("utf-8")

    @staticmethod
    def _check_nick(nickname):
        if not isinstance(nickname, str) or not nickname:
            return ""

        if not NICK_RE.match(nickname.encode("utf-8")):
            return ""

        return nickname
