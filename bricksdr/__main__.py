# -*- coding: utf-8 -*-
"""BrickSDR — punkt wejścia pakietu: python3 -m bricksdr"""
import sys

from .app import BrickSDR
from .config import SELFTEST


def main():
    app = BrickSDR()
    if SELFTEST:
        from .selftest import run_selftest
        return run_selftest(app)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
