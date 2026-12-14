"""Compatibility entry point for hopt.research.shakedown."""

import sys

from hopt.research import shakedown

if __name__ == "__main__":
    raise SystemExit(shakedown.main())

# Imports through either path must share one module and its runtime state.
sys.modules[__name__] = shakedown
