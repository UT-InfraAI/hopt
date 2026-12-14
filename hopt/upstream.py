"""Host-side upstream check for the loop's Selector: does an issue or pull request of the target's upstream
repository, created before the pinned commit, already cover a candidate?

The agent never queries GitHub. It only proposes keywords; this module sends each query with the date bound it
cannot change, logs every call and result under <investigation>/upstream/, and returns what the Selector may read:
number, kind, state, creation date and title of each hit, and the start of its body only when the body has not been
edited since the pinned commit (lastEditedAt). Comments, diffs and anything created after the pinned commit never
reach an agent, so every arm stays on what was public at the pinned commit (decision D6).

A check that could not run (gh missing, not authenticated, network, rate limit after retries, an unreadable answer)
is `failed`: the loop holds the candidate instead of dispatching it unchecked, and tries again in the next round. A
check that ran is saved once per candidate and never repeated, so a resumed round sees the same results."""

import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

MAX_QUERIES = 3  # per candidate
MAX_WORDS = 8  # per query: GitHub ANDs the words, so long queries find nothing
MAX_HITS = 9  # per candidate, taken in turn from its queries so that no query's best hits are crowded out
PER_QUERY = 8
BODY_CHARS = 400
INTERVAL = 2.2  # seconds between calls: GitHub allows 30 searches a minute
RETRY_WAITS = (20, 60, 180)  # after a rate limit or a transient failure
TIMEOUT = 60
QUERY = ("query($q:String!,$n:Int!){search(query:$q,type:ISSUE,first:$n){issueCount nodes{__typename "
         "... on Issue{number title url state createdAt closedAt lastEditedAt body repository{nameWithOwner}} "
         "... on PullRequest{number title url state createdAt closedAt mergedAt lastEditedAt body "
         "repository{nameWithOwner}}}}}")
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]*")
_lock, _last = threading.Lock(), [0.0]
_sleep = time.sleep


class LookupFailed(RuntimeError):
    """The query could not be answered: infrastructure, never a statement about the candidate."""


def cutoff(repo):
    """The committer date of the checkout's HEAD (the pinned commit), in UTC, as GitHub's search accepts it."""
    done = subprocess.run(["git", "-C", str(repo), "show", "-s", "--date=format-local:%Y-%m-%dT%H:%M:%SZ",
                           "--format=%cd", "HEAD"], capture_output=True, text=True, env={**os.environ, "TZ": "UTC"})
    value = done.stdout.strip()
    if done.returncode or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise LookupFailed(f"cannot read the pinned commit's date of {repo}: {done.stderr.strip() or value!r}")
    return value


def keywords(text):
    """An agent's query reduced to plain words. Qualifiers (anything with a colon, such as created: or repo:), quotes
    and operators are dropped, so a query can never widen the date bound or leave the repository."""
    words = [w for token in str(text).split() if ":" not in token for w in _WORD.findall(token)
             if w.upper() not in ("AND", "OR", "NOT")]
    return " ".join(dict.fromkeys(words[:MAX_WORDS]))


def _gh(args):
    """One gh call: (returncode, stdout, stderr). Tests replace this."""
    done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=TIMEOUT)
    return done.returncode, done.stdout, done.stderr


def _throttled(args):
    with _lock:
        wait = _last[0] + INTERVAL - time.monotonic()
        if wait > 0:
            _sleep(wait)
        try:
            return _gh(args)
        finally:
            _last[0] = time.monotonic()


def _log(folder, row):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "log.jsonl").open("a") as log:
        log.write(json.dumps({"at": time.time(), **row}, ensure_ascii=False) + "\n")


def search(slug, words, before, folder, retry=True):
    """Hits for one keyword query among the repository's issues and pull requests created before `before`. Every
    attempt is appended to folder/log.jsonl. Raises LookupFailed when no attempt was answered (retry=False: one
    attempt only, for the candidates that follow a failure in the same pass)."""
    q = f"repo:{slug} created:<{before} {words}"
    args = ["api", "graphql", "-f", f"query={QUERY}", "-F", f"q={q}", "-F", f"n={PER_QUERY}"]
    error = "not attempted"
    for attempt, wait in enumerate((0, *(RETRY_WAITS if retry else ())), 1):
        if wait:
            _sleep(wait)
        try:
            code, out, err = _throttled(args)
        except (OSError, subprocess.SubprocessError) as failure:
            code, out, err = -1, "", f"{type(failure).__name__}: {failure}"
        nodes = None
        if code == 0:
            try:
                answer = json.loads(out)
                nodes = answer["data"]["search"]["nodes"]
                if answer.get("errors") or not isinstance(nodes, list):
                    nodes, err = None, json.dumps(answer.get("errors"))[:400]
            except (ValueError, KeyError, TypeError) as failure:
                err = f"unreadable answer: {type(failure).__name__}: {failure}"
        _log(folder, {"q": q, "attempt": attempt, "returncode": code, "hits": None if nodes is None else len(nodes),
                      "error": None if nodes is not None else (err or out)[-400:]})
        if nodes is not None:
            return [_hit(n, before) for n in nodes if _admissible(n, slug, before)]
        error = (err or out or f"gh exited {code}").strip()[-300:]
    raise LookupFailed(error)


def _admissible(node, slug, before):
    """Only this repository's items created before the pinned commit, whatever the search returned."""
    return (isinstance(node, dict) and node.get("number") and (node.get("createdAt") or "9") < before
            and ((node.get("repository") or {}).get("nameWithOwner") or "").lower() == slug.lower())


def _hit(node, before):
    edited = node.get("lastEditedAt")
    body = " ".join((node.get("body") or "").split())
    # The state at the pinned commit, not today's: an item closed or merged later was open then, and arms that
    # query on different days must see the same thing.
    state = ("merged" if (node.get("mergedAt") or "9") < before else
             "closed" if (node.get("closedAt") or "9") < before else "open")
    return {"number": node["number"], "kind": "pr" if node.get("__typename") == "PullRequest" else "issue",
            "state": state, "created_at": node["createdAt"], "title": node.get("title") or "",
            "url": node.get("url") or "", "body_edited_at": edited,
            # A body edited after the pinned commit may describe what upstream did later: the title has to do.
            "body_excerpt": body[:BODY_CHARS] if not edited or edited < before else None}


def check(folder, qid, slug, before, queries, retry=True):
    """The saved upstream check of one candidate, running it first when there is none. Returns
    {"question", "slug", "cutoff", "status": "ok"|"failed", "queries": [{"q", "status", "hits"|"error"}], "hits"}.
    Only a check that ran completely is saved as <qid>.json; a failed one is saved as <qid>.failed-N.json for the
    record and run again next time."""
    folder = Path(folder)
    saved = folder / f"{qid}.json"
    if saved.exists():
        return json.loads(saved.read_text())
    asked = list(dict.fromkeys(filter(None, (keywords(q) for q in queries))))[:MAX_QUERIES]
    result = {"question": qid, "slug": slug, "cutoff": before, "status": "ok", "queries": [], "hits": [],
              "checked_at": time.time()}
    if not asked:
        result.update(status="failed", error="no usable keywords were given for this candidate")
    found = []
    for words in asked:
        try:
            hits = search(slug, words, before, folder, retry)
        except LookupFailed as failure:
            result["queries"].append({"q": words, "status": "failed", "error": str(failure)})
            result.update(status="failed", error=f"query {words!r}: {failure}", infrastructure=True)
            break  # the candidate is held whatever the other queries say: do not spend calls on a broken service
        result["queries"].append({"q": words, "status": "ok", "hits": [h["number"] for h in hits]})
        found.append(hits)
    seen = set()
    for rank in range(max(map(len, found), default=0)):  # each query's best hit, then each one's second, ...
        for hits in found:
            if rank < len(hits) and hits[rank]["number"] not in seen and len(result["hits"]) < MAX_HITS:
                seen.add(hits[rank]["number"])
                result["hits"].append(hits[rank])
    folder.mkdir(parents=True, exist_ok=True)
    if result["status"] == "ok":
        pending = saved.with_suffix(".json.tmp")
        pending.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n")
        pending.replace(saved)
    else:
        result["hits"] = []
        n = len(list(folder.glob(f"{qid}.failed-*.json"))) + 1
        (folder / f"{qid}.failed-{n}.json").write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n")
    return result


def listing(checks):
    """What the Selector reads: each upstream item once (its state is the one at the pinned commit), then per
    candidate which items its check found, or that it could not run."""
    items, lines = {}, []
    for qid, result in checks.items():
        if result["status"] != "ok":
            lines.append(f"{qid}: the check could not run ({result.get('error', 'unknown')}); held this round, set "
                         "upstream.covered to \"unchecked\".")
            continue
        for hit in result["hits"]:
            items.setdefault(hit["number"], hit)
        asked = "; ".join(q["q"] for q in result["queries"])
        found = ", ".join(f"#{hit['number']}" for hit in result["hits"]) or "nothing"
        lines.append(f"{qid}: {found} (searched: {asked})")
    legend = []
    for number, hit in sorted(items.items()):
        body = (f" — {hit['body_excerpt']}" if hit["body_excerpt"]
                else " — (body withheld: edited after the pinned commit)" if hit["body_excerpt"] is None else "")
        legend.append(f"#{number} [{hit['kind']}, {hit['state']}, created {hit['created_at'][:10]}] {hit['title']}{body}")
    return "\n".join(["Upstream items found:" if legend else "No upstream item was found.", *legend,
                      "Per candidate:", *lines])
