"""One read-only verifier session per triaged candidate; rejects carry their reason."""

import json
from pathlib import Path

from hopt import events
from hopt.detect import guarded_ask
from hopt.prompts import VERIFY_SCHEMA, verify_prompt
from hopt.triage import final_candidates

TIMEOUT = 1200


def unconfirmed_premises(result, repo):
    """Premises whose quote is not in the cited file, or request claims not traced into the request."""
    flagged = []
    for premise in result.get("premises", []):
        citation = premise.get("citation") or {}
        path, quote = Path(repo) / citation.get("path", ""), (citation.get("quote") or "").strip()
        found = bool(quote) and path.is_file() and quote in path.read_text(errors="replace")
        untraced = premise.get("about_request") and premise.get("reaches_request") != "yes"
        if not found or untraced:
            flagged.append({"claim": premise.get("claim"), "quote_found": found,
                            "reaches_request": premise.get("reaches_request")})
    return flagged


def goes_to_repro(row):
    """Kept candidates, and rejects whose reasoning rests on a premise nobody confirmed."""
    return row.get("verdict") == "keep" or bool(row.get("unconfirmed_premises"))


def verify(out, repo, binaries=None, mode="single", model=None):
    out = Path(out)
    rows = {r["candidate"]: r for r in json.loads((out / "triage.json").read_text())}
    results = []
    todo = [c for c in final_candidates(out, mode) if c["id"] in rows]
    for index, candidate in enumerate(final_candidates(out, mode), 1):
        if candidate["id"] not in rows:
            continue
        events.emit("progress", stage="verify", done=len(results), total=len(todo), item=candidate["finding"]["title"])
        result = guarded_ask("claude", verify_prompt(candidate, rows[candidate["id"]], repo), VERIFY_SCHEMA,
                             out / "verify" / f"candidate-{index}", repo, TIMEOUT, binaries, model=model)
        results.append({"candidate": candidate["id"], **result,
                        "unconfirmed_premises": unconfirmed_premises(result, repo)})
    (out / "verify.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    return results
