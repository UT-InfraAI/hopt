"""Compatibility entry point for hopt.research.study_results."""

import sys

from hopt.research import study_results

if __name__ == "__main__":
    raise SystemExit(study_results.main())

# Imports through either path must share one module and its runtime state.
sys.modules[__name__] = study_results
