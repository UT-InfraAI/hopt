"""Compatibility entry point for hopt.research.pilot."""

import sys

from hopt.research import pilot

if __name__ == "__main__":
    raise SystemExit(pilot.main())

# Imports through either path must share one module and its runtime state.
sys.modules[__name__] = pilot
