"""Compatibility entry point for hopt.research.preflight."""

import sys

from hopt.research import preflight

if __name__ == "__main__":
    raise SystemExit(preflight.main())

# Imports through either path must share one module and its runtime state.
sys.modules[__name__] = preflight
