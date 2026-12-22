# -*- coding: utf-8 -*-
"""BrickSDR — last-settings memory (state.json).

Frequency, mode, bandwidth, gain, step digit, squelch, zoom,
waterfall floor and waterfall speed are saved on change
(throttled) and on exit, and restored at
startup instead of the factory preset. A missing or broken
file simply means defaults. Pure JSON logic, no pygame.
"""
import json
import os


def load_state(path):
    """Saved settings dict, or {} when there is nothing usable."""
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, data):
    """Atomic write (tmp + replace) so a power cut mid-save
    cannot leave a half-written state.json behind."""
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False
