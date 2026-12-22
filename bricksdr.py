#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BrickSDR — cienki launcher. Cała aplikacja jest w pakiecie bricksdr/
(config, presets, sdr, demod, decoder433, ui, app, selftest)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bricksdr.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
