# -*- coding: utf-8 -*-
"""BrickSDR — MeshCore channel database + GRP_TXT decryption.

Channel crypto (MeshCore firmware): payload =
[channel_hash 1B][cipher_mac 2B][ciphertext], where
channel_hash = SHA256(channel_key)[0], cipher_mac =
HMAC-SHA256(key=channel_key+16 zero bytes, ciphertext)[:2] and
the ciphertext is AES-128-ECB with the 16-byte channel key,
zero padded.  Plaintext = timestamp(4 LE) + flags(1) +
"sender: message".

Hashtag channels derive their key from the name:
key = SHA256("#name")[:16] (lowercase name) — anyone who knows
the name can read them, they are public by design.  The
built-in Public channel uses the fixed, published firmware key.
Private channels use a random 16-byte key shared out of band.

The default database below is names only (keys derived, Public
key is the published firmware constant).  The operator's own
channels live in meshcore-channels.json in the app folder
(gitignored, never in the repo) — manage it with
tools/add_meshcore_channel.py.  AES is implemented here in
pure Python: frames are rare and only channels whose hash byte
matches are tried, so speed does not matter and the Brick
needs no crypto library.
"""
import base64
import hashlib
import hmac
import json
import os
import struct

from .config import APP_DIR

CHANNELS_PATH = os.environ.get(
    "BRICKSDR_MESHCORE_CHANNELS",
    os.path.join(APP_DIR, "meshcore-channels.json"))

# published fixed key of the built-in Public channel (firmware)
PUBLIC_KEY = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")

# Known public hashtag channels: community/topic names and
# Polish cities/regions (the operator's network is in western
# Poland).  Names only — keys are derived from the name.
DEFAULT_CHANNELS = [
    # topics / community
    "#meshcore", "#lora", "#hamradio", "#radio", "#amateur",
    "#emergency", "#weather", "#pogoda", "#offgrid", "#preppers",
    "#survival", "#hiking", "#camping", "#wardriving", "#iot",
    "#tech", "#general", "#chat", "#random", "#announcements",
    "#help", "#support", "#dev", "#development", "#testing",
    "#bot", "#bots", "#ping", "#echo", "#news", "#alerts",
    "#gps", "#tracking", "#sensors", "#solar", "#repeater",
    "#repeaters", "#nodes", "#mesh", "#community",
    "#open", "#free", "#info", "#events", "#meetup",
    # Poland / regions
    "#polska", "#poland", "#pl", "#lubuskie", "#wielkopolska",
    "#dolnoslaskie", "#zachodniopomorskie", "#pomorskie",
    "#kujawsko-pomorskie", "#warminsko-mazurskie", "#podlaskie",
    "#mazowieckie", "#lodzkie", "#lubelskie", "#podkarpackie",
    "#malopolskie", "#slaskie", "#opolskie", "#swietokrzyskie",
    "#silesia", "#slask", "#mazury", "#kaszuby", "#podhale",
    "#bieszczady", "#sudetyc", "#sudety",
    # cities (contacts geography first)
    "#gorzowwielkopolski", "#zielonagora", "#wroclaw", "#poznan",
    "#leszno", "#szczecin", "#berlin", "#frankfurtoder",
    "#kostrzyn", "#slubice", "#swiebodzin", "#miedzyrzecz",
    "#sulechow", "#nowa-sol", "#nowasol", "#zagan", "#zary",
    "#glogow", "#legnica", "#jeleniagora", "#walbrzych",
    "#opole", "#katowice", "#krakow", "#warszawa", "#gdansk",
    "#gdynia", "#sopot", "#lodz", "#lublin", "#bialystok",
    "#rzeszow", "#kielce", "#olsztyn", "#torun", "#bydgoszcz",
    "#czestochowa", "#radom", "#sosnowiec", "#gliwice",
    "#zabrze", "#bytom", "#rybnik", "#tychy", "#plock",
    "#elblag", "#wloclawek", "#tarnow", "#chorzow", "#kalisz",
    "#koszalin", "#grudziadz", "#slupsk", "#jaworzno",
    "#nowysacz", "#konin", "#pila", "#inowroclaw", "#lubin",
    "#gniezno", "#stargard", "#siedlce", "#pabianice",
    "#ostrowwielkopolski", "#pila", "#przemysl", "#zamosc",
    "#lomza", "#suwalki", "#ełk", "#elk", "#tczew",
    "#swidnica", "#bedzin", "#zgierz", "#piekaryslaskie",
    "#raciborz", "#swietochlowice", "#wejherowo", "#starachowice",
    "#pulawy", "#wodzislawslaski", "#skierniewice", "#starogardgdanski",
    "#rumia", "#ketrzyn", "#dzialdowo", "#nowydwor",
    # neighbours
    "#deutschland", "#germany", "#brandenburg", "#sachsen",
    "#dresden", "#leipzig", "#hamburg", "#munchen", "#koln",
    "#frankfurt", "#stuttgart", "#dusseldorf", "#dortmund",
    "#essen", "#bremen", "#hannover", "#nurnberg", "#praha",
    "#cesko", "#slovensko", "#bratislava", "#wien", "#austria",
]


def hashtag_key(name):
    """Hashtag channel key: SHA256(lowercase '#name')[:16]."""
    name = name.strip().lower()
    if not name.startswith("#"):
        name = "#" + name
    return hashlib.sha256(name.encode("utf-8")).digest()[:16]


def channel_hash(key):
    return hashlib.sha256(key).digest()[0]


# ---------- AES-128 (decrypt + encrypt for tests) ----------
_SBOX = []
_INV_SBOX = [0] * 256


def _init_sbox():
    p = q = 1
    sbox = [0] * 256
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q = (q ^ (q << 1)) & 0xFF
        q = (q ^ (q << 2)) & 0xFF
        q = (q ^ (q << 4)) & 0xFF
        if q & 0x80:
            q ^= 0x09
        x = s = q
        for _ in range(4):
            x = ((x << 1) | (x >> 7)) & 0xFF
            s ^= x
        sbox[p] = (s ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _init_sbox()
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = [1, 2, 4, 8, 16, 32, 64, 128, 27, 54]


def _expand_key(key):
    w = list(key)
    for i in range(4, 44):
        temp = w[4 * (i - 1):4 * i]
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        for j in range(4):
            w.append(w[4 * (i - 4) + j] ^ temp[j])
    return [w[16 * r:16 * r + 16] for r in range(11)]


def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def aes128_encrypt_block(key, block):
    rk = _expand_key(key)
    s = [b ^ k for b, k in zip(block, rk[0])]
    for rnd in range(1, 11):
        s = [_SBOX[b] for b in s]
        s = [s[(i % 4) + 4 * ((i // 4 + i % 4) % 4)]
             for i in range(16)]          # ShiftRows (column-major)
        if rnd < 10:
            out = [0] * 16
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                out[4 * c + 0] = _mul(a[0], 2) ^ _mul(a[1], 3) \
                    ^ a[2] ^ a[3]
                out[4 * c + 1] = a[0] ^ _mul(a[1], 2) \
                    ^ _mul(a[2], 3) ^ a[3]
                out[4 * c + 2] = a[0] ^ a[1] ^ _mul(a[2], 2) \
                    ^ _mul(a[3], 3)
                out[4 * c + 3] = _mul(a[0], 3) ^ a[1] ^ a[2] \
                    ^ _mul(a[3], 2)
            s = out
        s = [b ^ k for b, k in zip(s, rk[rnd])]
    return bytes(s)


def aes128_decrypt_block(key, block):
    rk = _expand_key(key)
    s = [b ^ k for b, k in zip(block, rk[10])]
    for rnd in range(9, -1, -1):
        s = [s[(i % 4) + 4 * ((i // 4 - i % 4) % 4)]
             for i in range(16)]          # InvShiftRows
        s = [_INV_SBOX[b] for b in s]
        s = [b ^ k for b, k in zip(s, rk[rnd])]
        if rnd > 0:
            out = [0] * 16
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                out[4 * c + 0] = _mul(a[0], 14) ^ _mul(a[1], 11) \
                    ^ _mul(a[2], 13) ^ _mul(a[3], 9)
                out[4 * c + 1] = _mul(a[0], 9) ^ _mul(a[1], 14) \
                    ^ _mul(a[2], 11) ^ _mul(a[3], 13)
                out[4 * c + 2] = _mul(a[0], 13) ^ _mul(a[1], 9) \
                    ^ _mul(a[2], 14) ^ _mul(a[3], 11)
                out[4 * c + 3] = _mul(a[0], 11) ^ _mul(a[1], 13) \
                    ^ _mul(a[2], 9) ^ _mul(a[3], 14)
            s = out
    return bytes(s)


def aes128_ecb_decrypt(key, data):
    return b"".join(aes128_decrypt_block(key, data[i:i + 16])
                    for i in range(0, len(data) - 15, 16))


def aes128_ecb_encrypt(key, data):
    """Zero-padded ECB encrypt (synthetic frames / tests)."""
    pad = (-len(data)) % 16
    data = data + bytes(pad)
    return b"".join(aes128_encrypt_block(key, data[i:i + 16])
                    for i in range(0, len(data), 16))


def encrypt_channel_payload(key, plaintext):
    """[hash][mac][ciphertext] for a channel (tests/tools)."""
    cipher = aes128_ecb_encrypt(key, plaintext)
    mac = hmac.new(key + bytes(16), cipher,
                   hashlib.sha256).digest()[:2]
    return bytes([channel_hash(key)]) + mac + cipher


def decrypt_channel_payload(key, payload):
    """Verify MAC + decrypt; plaintext bytes or None."""
    if len(payload) < 19 or (len(payload) - 3) % 16:
        return None
    if payload[0] != channel_hash(key):
        return None
    mac, cipher = payload[1:3], payload[3:]
    want = hmac.new(key + bytes(16), cipher,
                    hashlib.sha256).digest()[:2]
    if not hmac.compare_digest(mac, want):
        return None
    return aes128_ecb_decrypt(key, cipher)


def parse_group_text(plain):
    """timestamp+flags+'sender: text' -> dict or None."""
    if plain is None or len(plain) < 6:
        return None
    ts, flags = struct.unpack_from("<IB", plain, 0)
    text = plain[5:].split(b"\x00")[0].decode("utf-8", "replace")
    text = text.strip()
    if not text:
        return None
    sender, sep, body = text.partition(": ")
    if not sep:
        sender, body = "", text
    return {"timestamp": ts, "flags": flags,
            "sender": sender.strip(), "text": body.strip()}


class ChannelBook:
    """Known channels: defaults + local meshcore-channels.json.

    Local file format:
      {"channels": [{"name": "#gorzow", "kind": "hashtag"},
                    {"name": "private", "key": "<32 hex>"}]}
    A hashtag entry without a key derives it from the name; a
    key may be hex or base64 (16 bytes)."""

    def __init__(self, path=None, defaults=True):
        self.path = path or CHANNELS_PATH
        self.defaults = defaults
        self.channels = []      # [{name, key, hash, kind, local}]
        self.error = ""
        self._mtime = None
        self.reload(force=True)

    def _add(self, name, key, kind, local):
        name = str(name).strip()
        if not name or len(key) != 16:
            return
        for c in self.channels:
            if c["name"].lower() == name.lower():
                c.update(key=key, hash=channel_hash(key),
                         kind=kind, local=local)
                return
        self.channels.append({"name": name, "key": key,
                              "hash": channel_hash(key),
                              "kind": kind, "local": local})

    def reload(self, force=False):
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            mtime = None
        if not force and mtime == self._mtime:
            return False
        self._mtime = mtime
        self.channels = []
        self.error = ""
        if self.defaults:
            self._add("Public", PUBLIC_KEY, "public", False)
            for name in DEFAULT_CHANNELS:
                self._add(name, hashtag_key(name), "hashtag",
                          False)
        if mtime is not None:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                entries = data.get("channels") or [] \
                    if isinstance(data, dict) else data
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    name = str(e.get("name") or "").strip()
                    raw = str(e.get("key") or "").strip()
                    if raw:
                        try:
                            key = bytes.fromhex(raw)
                        except ValueError:
                            try:
                                key = base64.b64decode(raw)
                            except Exception:
                                continue
                        kind = e.get("kind") or "private"
                    elif name.startswith("#"):
                        key = hashtag_key(name)
                        kind = "hashtag"
                    else:
                        continue
                    self._add(name, key, kind, True)
            except (OSError, ValueError) as e:
                self.error = str(e)
        self.channels.sort(key=lambda c: (not c["local"],
                                          c["name"].lower()))
        return True

    def __len__(self):
        return len(self.channels)

    def names(self):
        return [c["name"] for c in self.channels]

    def try_decrypt(self, payload):
        """GRP_TXT/GRP_DATA payload -> {channel, sender, text,
        timestamp, flags} or None.  Only channels whose hash
        byte matches are tried; the MAC decides."""
        if not payload:
            return None
        for c in self.channels:
            if c["hash"] != payload[0]:
                continue
            plain = decrypt_channel_payload(c["key"], payload)
            if plain is None:
                continue
            parsed = parse_group_text(plain)
            if parsed is None:
                continue
            parsed["channel"] = c["name"]
            parsed["channel_kind"] = c["kind"]
            return parsed
        return None
