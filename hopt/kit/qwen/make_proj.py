"""Write the deterministic project the scenarios read (file1-10.txt, big1-5.txt, calc.py) into the given folder."""
import random
import sys
from pathlib import Path

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
random.seed(7)
words = "cache prefix token request history session model thinking budget window fork compaction summary".split()
for i in range(1, 11):
    lines = [f"file{i} line {j}: " + " ".join(random.choice(words) for _ in range(12)) for j in range(1, 61)]
    (out / f"file{i}.txt").write_text("\n".join(lines) + "\n")
for i in range(1, 6):
    lines = [f"big{i} line {j}: " + " ".join(random.choice(words) for _ in range(14)) for j in range(1, 181)]
    (out / f"big{i}.txt").write_text("\n".join(lines) + "\n")
(out / "calc.py").write_text("def add(a, b):\n    return a + b\n")
