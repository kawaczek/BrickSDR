# -*- coding: utf-8 -*-
"""BrickSDR — MeshCore frame log: every decoded frame appended
to logs/meshcore-YYYY-MM-DD.jsonl in the app folder.

One JSON object per frame (time, type, route, hops, path hashes
and names, sender/destination candidates, length, SNR, level,
CFO, CRC, packet/payload hex, advert position).  The file is
opened append-only, flushed and fsynced per frame, and rotated
by day, so exiting with SELECT+START — or a flat battery —
loses nothing already decoded.  Logs are the operator's own
network data: logs/ is gitignored, never in the public repo.
The route view reads advert positions back from these files as
a position trail (route.py).
"""
import json
import os
import threading
from datetime import datetime

from .route import LOG_DIR


def _candidate(contact):
    return {"name": contact["name"], "type": contact["type"],
            "key": contact["key"], "lat": contact["lat"],
            "lon": contact["lon"]}


def _endpoint(contacts, prefix, label, types=None):
    out = {"hash": prefix or "", "label": label or "",
           "candidates": []}
    if prefix and contacts is not None and len(contacts):
        out["candidates"] = [_candidate(c) for c in
                             contacts.candidates(prefix,
                                                 types=types)]
    return out


def frame_record(frame, contacts=None, when=None):
    """Decoder frame dict -> JSON-serializable log record."""
    when = when or datetime.now()
    advert = frame.get("advert") or None
    raw = frame.get("hex") or ""
    payload_hex = raw[frame.get("payload_offset", 0) * 2:]
    sender = _endpoint(contacts,
                       frame.get("sender_key") or
                       frame.get("src_hash") or "",
                       frame.get("sender_label") or "")
    if frame.get("sender_key"):
        sender["key"] = frame["sender_key"]
    dest = _endpoint(contacts, frame.get("dest_hash") or "",
                     frame.get("dest_label") or "")
    path = frame.get("path") or []
    return {
        "ts": when.isoformat(timespec="seconds"),
        "epoch": round(when.timestamp(), 3),
        "type": frame.get("type", "?"),
        "route": frame.get("route", "?"),
        "version": frame.get("version", 0),
        "header": frame.get("header", 0),
        "transport": (list(frame["transport"])
                      if frame.get("transport") else None),
        "hops": frame.get("hops", 0),
        "hash_size": frame.get("hash_size", 1),
        "path": path,
        "path_labels": frame.get("path_labels") or list(path),
        "path_candidates": [
            [_candidate(c) for c in
             contacts.candidates(h, types=(2, 3))]
            if contacts is not None and len(contacts) else []
            for h in path],
        "sender": sender,
        "dest": dest,
        "channel_hash": frame.get("channel_hash") or "",
        "channel_name": frame.get("channel_name") or "",
        "channel_sender": frame.get("channel_sender") or "",
        "channel_text": frame.get("channel_text") or "",
        "channel_ts": frame.get("channel_ts"),
        "len": frame.get("len", len(raw) // 2),
        "payload_len": frame.get("payload_len", 0),
        "airtime_ms": round(frame.get("airtime_ms") or 0, 1),
        "snr_db": frame.get("snr_db"),
        "level_dbfs": frame.get("level_dbfs"),
        "cfo_hz": frame.get("cfo_hz"),
        "crc_ok": bool(frame.get("crc_ok")),
        "advert": advert,
        "hex": raw,
        "payload_hex": payload_hex,
    }


class FrameLogger:
    """Append-only daily JSONL log; never raises into the
    decoder thread — errors land in .error for the UI."""

    def __init__(self, log_dir=None):
        self.dir = log_dir or LOG_DIR
        self.path = ""
        self.count = 0          # frames in today's file
        self.session = 0        # frames logged this session
        self.error = ""
        self._fh = None
        self._day = ""
        self._lock = threading.Lock()

    def _open(self, day):
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir,
                                 "meshcore-%s.jsonl" % day)
        self.count = 0
        if os.path.isfile(self.path):
            with open(self.path, encoding="utf-8",
                      errors="replace") as f:
                self.count = sum(1 for ln in f if ln.strip())
        self._fh = open(self.path, "a", encoding="utf-8")
        self._day = day

    def start(self):
        with self._lock:
            try:
                if self._fh is None:
                    self._open(datetime.now().strftime("%Y-%m-%d"))
                self.error = ""
            except OSError as e:
                self.error = str(e)
                self._fh = None
            return self._fh is not None

    def log(self, frame, contacts=None):
        """Append one frame; flush + fsync before returning."""
        with self._lock:
            try:
                day = datetime.now().strftime("%Y-%m-%d")
                if self._fh is None or day != self._day:
                    self._close_locked()
                    self._open(day)
                rec = frame_record(frame, contacts)
                self._fh.write(json.dumps(rec, ensure_ascii=False)
                               + "\n")
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self.count += 1
                self.session += 1
                self.error = ""
                return True
            except (OSError, ValueError) as e:
                self.error = str(e)
                return False

    def _close_locked(self):
        if self._fh is not None:
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def close(self):
        with self._lock:
            self._close_locked()

    def status(self):
        """Short UI status: 'LOG 12 frames today' / error."""
        if self.error:
            return "LOG error: %s" % self.error
        if self.path:
            return "LOG %s · %d frames" % (
                os.path.basename(self.path), self.count)
        return "LOG off"


def recent_log_lines(log_dir=None, limit=40):
    """Last frames from the newest log file, as display lines
    for the menu log viewer (newest last)."""
    log_dir = log_dir or LOG_DIR
    try:
        files = sorted(f for f in os.listdir(log_dir)
                       if f.startswith("meshcore-")
                       and f.endswith(".jsonl"))
    except OSError:
        files = []
    if not files:
        return ["No MeshCore frame logs yet.",
                "",
                "Open the MeshCore decoder — every decoded frame",
                "is appended to logs/meshcore-YYYY-MM-DD.jsonl."]
    path = os.path.join(log_dir, files[-1])
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            raw = [ln for ln in f if ln.strip()]
    except OSError as e:
        return ["Cannot read %s: %s" % (path, e)]
    lines = ["%s — %d frames, last %d:" % (files[-1], len(raw),
                                           min(limit, len(raw))),
             ""]
    for ln in raw[-limit:]:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        sender = rec.get("channel_sender") or \
            (rec.get("sender") or {}).get("label") or ""
        dest = (rec.get("dest") or {}).get("label") or ""
        who = "%s -> %s" % (sender, dest) if sender and dest \
            else sender or dest
        path_labels = rec.get("path_labels") or []
        via = " via " + " > ".join(path_labels) if path_labels \
            else ""
        snr = (" SNR %.1f" % rec["snr_db"]
               if rec.get("snr_db") is not None else "")
        chan = rec.get("channel_name") or ""
        text = rec.get("channel_text") or ""
        lines.append("%s %s %s %dhop %dB%s%s%s%s" % (
            (rec.get("ts") or "")[11:19], rec.get("type", "?"),
            rec.get("route", "?"), rec.get("hops", 0),
            rec.get("len", 0), snr,
            (" " + chan) if chan else "",
            (" " + who + ": " + text) if text else
            ((" " + who) if who else ""), via))
    return lines
