# -*- coding: utf-8 -*-
"""BrickSDR — safe child processes (rtl_*).

Every process starts in its own session/process group, and kill_tree()
always ends the whole group: SIGTERM -> a moment -> SIGKILL -> wait()
(reap, no zombies and no orphaned rtl_* holding the dongle).
TailReader collects the last stderr lines so an error (e.g. busy
dongle: "usb_claim_interface error -6") is visible in the UI instead of
a blank screen.
"""
import collections
import os
import signal
import subprocess
import threading


def spawn(cmd, **kwargs):
    """Popen in its own process group (killpg covers children)."""
    kwargs["start_new_session"] = True
    kwargs.setdefault("bufsize", 0)     # raw fd, no Python buffer
    return subprocess.Popen(cmd, **kwargs)


def kill_tree(proc, term_timeout=0.6):
    """Reliably kill a process and its group; always reap the status (wait)."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=term_timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass
        else:
            proc.wait(timeout=1)        # reap zombie
    except Exception:
        pass
    for stream in (getattr(proc, "stdout", None),
                   getattr(proc, "stderr", None),
                   getattr(proc, "stdin", None)):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


class TailReader:
    """Thread collecting the last lines of a stream (stderr) into a deque."""

    def __init__(self, stream, maxlen=12):
        self.lines = collections.deque(maxlen=maxlen)
        self.thread = None
        if stream is not None:
            self.thread = threading.Thread(target=self._run, args=(stream,),
                                           daemon=True)
            self.thread.start()

    def _run(self, stream):
        try:
            for raw in stream:
                line = raw.decode("utf-8", "replace").strip() \
                    if isinstance(raw, bytes) else str(raw).strip()
                if line:
                    self.lines.append(line)
        except Exception:
            pass

    def tail(self, n=3):
        return list(self.lines)[-n:]

    def text(self, n=3):
        # prefer lines that look like an error, skip the normal startup log
        keys = ("error", "fail", "claim", "no device", "not found",
                "busy", "denied")
        hits = [ln for ln in self.lines
                if any(k in ln.lower() for k in keys)]
        return " | ".join((hits or self.tail(n))[-n:])
