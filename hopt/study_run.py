"""Compatibility entry point for hopt.research.study_run."""

import sys

from hopt.research import study_run

if __name__ == "__main__":
    raise SystemExit(study_run.main())

# Imports through either path must share one module and its runtime state.
sys.modules[__name__] = study_run
