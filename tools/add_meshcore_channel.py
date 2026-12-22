#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Manage the local MeshCore channel database for BrickSDR.

Channels live in meshcore-channels.json next to the app
(gitignored — your own channels and private keys never ship in
the repo).  Hashtag channels derive their key from the name
(SHA256("#name")[:16]), so adding one is just naming it:

  tools/add_meshcore_channel.py '#gorzow'
  tools/add_meshcore_channel.py '#test' '#wroclaw'
  tools/add_meshcore_channel.py --list
  tools/add_meshcore_channel.py --remove '#test'
  tools/add_meshcore_channel.py --name private --key <32 hex|base64>

Default database in the app already covers the Public channel
and ~180 known public hashtag channels (topics + Polish
cities); this file adds yours on top.
"""
import argparse
import base64
import hashlib
import json
import os
import sys

DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "meshcore-channels.json")


def channel_hash(name, key_hex=""):
    if key_hex:
        key = bytes.fromhex(key_hex)
    else:
        key = hashlib.sha256(name.strip().lower()
                             .encode()).digest()[:16]
    return hashlib.sha256(key).hexdigest()[:2]


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("channels") or []
    except (OSError, ValueError):
        return []


def save(path, channels):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"channels": channels}, f, ensure_ascii=False,
                  indent=1)
        f.write("\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("names", nargs="*",
                    help="hashtag channel names, e.g. '#gorzow'")
    ap.add_argument("-f", "--file", default=DEFAULT_PATH,
                    help="channel database (default: %(default)s)")
    ap.add_argument("--name", help="private channel name (with --key)")
    ap.add_argument("--key", help="private channel key, 32 hex "
                                  "chars or base64 (16 bytes)")
    ap.add_argument("--list", action="store_true",
                    help="list local channels")
    ap.add_argument("--remove", metavar="NAME",
                    help="remove a channel by name")
    args = ap.parse_args()

    channels = load(args.file)
    if args.list:
        for c in channels:
            print("%s  hash %s  %s" % (
                c.get("name"), channel_hash(c.get("name", ""),
                                            c.get("key", "")),
                c.get("kind", "hashtag")))
        print("%d local channels in %s" % (len(channels),
                                           args.file))
        return 0
    if args.remove:
        before = len(channels)
        channels = [c for c in channels
                    if c.get("name", "").lower()
                    != args.remove.lower()]
        save(args.file, channels)
        print("removed %d, %d left" % (before - len(channels),
                                       len(channels)))
        return 0
    added = []
    for name in args.names:
        name = name.strip().lower()
        if not name.startswith("#"):
            name = "#" + name
        if any(c.get("name", "").lower() == name
               for c in channels):
            print("%s already present" % name)
            continue
        channels.append({"name": name, "kind": "hashtag"})
        added.append(name)
    if args.name and args.key:
        raw = args.key.strip()
        try:
            key = bytes.fromhex(raw)
        except ValueError:
            key = base64.b64decode(raw)
        if len(key) != 16:
            print("key must be 16 bytes", file=sys.stderr)
            return 1
        channels = [c for c in channels
                    if c.get("name", "").lower()
                    != args.name.lower()]
        channels.append({"name": args.name, "kind": "private",
                         "key": key.hex()})
        added.append(args.name)
    if not added:
        ap.print_help()
        return 1
    save(args.file, channels)
    for name in added:
        entry = next(c for c in channels if c["name"] == name)
        print("added %s (hash %s)" % (
            name, channel_hash(name, entry.get("key", ""))))
    print("%d local channels in %s" % (len(channels), args.file))
    return 0


if __name__ == "__main__":
    sys.exit(main())
