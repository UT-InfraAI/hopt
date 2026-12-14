import os
import tempfile

# Loops started by the tests register in a throwaway folder, not the runs dashboard's real registry.
os.environ.setdefault("HOPT_LOOPS_REGISTRY", tempfile.mkdtemp(prefix="hopt-test-loops-"))
