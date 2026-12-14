"""Compatibility entry point for hopt.research.recall."""

import sys

from hopt.research import recall

if __name__ == "__main__":
    raise SystemExit(recall.main())

# Imports through either path must share one module and its runtime state.
sys.modules[__name__] = recall
