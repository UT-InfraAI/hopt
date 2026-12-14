"""Free triage: upstream issue/PR hits and tests that pin the cited code, per candidate."""

import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote

from hopt.knowledge import is_test_path

STOP = set("the a an of on in to is and or for with by at as from into every each its it this that be are "
           "not no so then than when while after before only all any per same new old".split())
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
HITS_PER_QUERY = 5
TITLE_PAIRS = 4
COMMON_FILES = 15
SEARCH_PAUSE = 2.1  # GitHub search allows 30 requests per minute
_sleep = time.sleep


def final_candidates(out, mode="single"):
    """Deep candidates plus the source-mode candidates the deep stage did not trace."""
    out = Path(out)
    source = json.loads((out / mode / "candidates.json").read_text())
    deep_file = out / f"{mode}+deep" / "candidates.json"
    deep = json.loads(deep_file.read_text()) if deep_file.exists() else []
    traced = {i for c in deep for i in c.get("deep_of", [])}
    return [c for c in [*deep, *source] if c["id"] not in traced and c["rung"] == 0]


def symbols(finding, limit=3):
    """Code identifiers from the cited quotes, most specific first."""
    seen = []
    for evidence in finding["evidence"]:
        for name in IDENT.findall(evidence["quote"]):
            specific = "_" in name.strip("_") or re.search(r"[a-z][A-Z]", name)
            if specific and len(name) >= 6 and name not in seen:
                seen.append(name)
    return sorted(seen, key=len, reverse=True)[:limit]


def queries(finding, names=None):
    """Rare cited symbols, then adjacent title word pairs (longer queries rarely match anything)."""
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_/-]+", finding["title"]) if w.lower() not in STOP]
    pairs = [f"{a} {b}" for a, b in zip(words, words[1:])][:TITLE_PAIRS]
    return [*(symbols(finding) if names is None else names), *pairs]


def rare_symbols(repo, finding):
    """Cited symbols that appear in few files; common ones (tool_result, sessionID) only add noise."""
    return [name for name in symbols(finding) if len(_files_with(repo, name)) <= COMMON_FILES]


def _files_with(repo, name):
    return subprocess.run(["git", "grep", "-l", "-w", "-F", name], cwd=repo,
                          capture_output=True, text=True).stdout.split()


def upstream_hits(repo_slug, finding, gh, names=None, evaluation=None):
    """evaluation: {"before": date, "hide_numbers": [...]} limits hits to what existed before the fix."""
    before = f" created:<{evaluation['before']}" if evaluation else ""
    hide = set((evaluation or {}).get("hide_numbers", []))
    hits = {}
    for query in queries(finding, names):
        _sleep(SEARCH_PAUSE)
        try:
            raw = gh(["search", "issues", query + before, "--repo", repo_slug, "--include-prs", "--limit",
                      str(HITS_PER_QUERY), "--json", "number,title,state,url,isPullRequest"])
        except subprocess.CalledProcessError:
            continue
        for item in json.loads(raw or "[]"):
            if item["number"] in hide:
                continue
            hits.setdefault(item["number"], {**item, "queries": []})["queries"].append(query)
    return sorted(hits.values(), key=lambda h: -len(h["queries"]))


THREADS = 6  # top hits whose text the verifier reads; a title alone hid #10330 (goose) from it
REFS_PER_THREAD = 2  # issues a thread points to: goose's accepted trade-off sat in #13022, linked from #13378
BODY_CHARS = 2000
NOTE_CHARS = 500
NOTES = 6
REF = re.compile(r"(?<![\w/&])#(\d+)\b")


CACHE_WORDS = re.compile(r"cach|prefix|invalidat", re.I)
CACHE_LINES = 3
LINE_CHARS = 300


def excerpt(text, limit):
    """The opening of a long text plus its lines about caching, which often come late: goose's accepted
    trade-off was the 1,198th character of a 1,308-character design comment."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    later = [line.strip()[:LINE_CHARS] for line in re.split(r"(?<=[.!?])\s+|\n+", text[limit:])
             if CACHE_WORDS.search(line)][:CACHE_LINES]
    return "\n".join([head + " ...", *(f"... {line}" for line in later)])


def _api(gh, path):
    return json.loads(gh(["api", path]) or "null")


def _notes(gh, repo_slug, number, is_pr, before):
    """Human comments and PR review bodies, oldest first, only those written before the cutoff."""
    raw = _api(gh, f"repos/{repo_slug}/issues/{number}/comments?per_page=100") or []
    if is_pr:
        raw += [{**r, "created_at": r.get("submitted_at") or ""}
                for r in _api(gh, f"repos/{repo_slug}/pulls/{number}/reviews?per_page=100") or []]
    notes = [{"author": n["user"]["login"], "date": n["created_at"][:10], "text": excerpt(n["body"], NOTE_CHARS)}
             for n in raw if (n.get("body") or "").strip() and not n["user"]["login"].endswith("[bot]")
             and n["user"].get("type") != "Bot" and (not before or n["created_at"][:10] < before)]
    notes.sort(key=lambda n: n["date"])
    half = NOTES // 2
    return notes if len(notes) <= NOTES else [*notes[:half], *notes[-half:]]


def thread(repo_slug, number, gh, evaluation=None):
    """An issue or PR as the verifier reads it, or None when it is hidden or postdates the evaluated fix."""
    before = (evaluation or {}).get("before")
    if number in set((evaluation or {}).get("hide_numbers", [])):
        return None
    try:
        issue = _api(gh, f"repos/{repo_slug}/issues/{number}")
        if not issue or (before and issue["created_at"][:10] >= before):
            return None
        is_pr = "pull_request" in issue
        body = issue.get("body") or ""
        merged = bool((issue.get("pull_request") or {}).get("merged_at"))
        return {"number": number, "title": issue["title"], "kind": "PR" if is_pr else "issue",
                "state": "merged" if merged else issue["state"], "author": issue["user"]["login"],
                "date": issue["created_at"][:10], "body": excerpt(body, BODY_CHARS),
                "notes": _notes(gh, repo_slug, number, is_pr, before),
                "refs": [int(n) for n in dict.fromkeys(REF.findall(body)) if int(n) != number]}
    except (subprocess.CalledProcessError, KeyError, TypeError):
        return None


CHANGE_FILES = 3  # cited non-test files whose recent history is read
CHANGES_PER_FILE = 3
CHANGE_PRS = 4  # goose: the PR that added enable_tools (#13378) ranked 11th in search but last touched the code
CACHE_QUERIES = ("prompt cache", "prompt caching", "cache prefix", "cache invalidation")
CACHE_HITS = 10
CACHE_THREADS = 3  # deepagents: #5319 described the same proposal in words no cited symbol or title pair matched
GENERIC = set("cache caches cached caching prompt prompts prefix request requests message messages token tokens "
              "every turns breaks whole would could should".split())
_cache_hits = {}


def _head(repo):
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def change_prs(repo, repo_slug, finding, gh, pinned=None):
    """Merged PRs behind the latest commits to the cited files, up to the pinned commit."""
    pinned = pinned if pinned is not None else _head(repo)
    at = f"&sha={pinned}" if pinned else ""
    paths = list(dict.fromkeys(e["path"] for e in finding["evidence"] if not is_test_path(e["path"])))
    numbers = []
    for path in paths[:CHANGE_FILES]:
        try:
            commits = _api(gh, f"repos/{repo_slug}/commits?path={quote(path)}&per_page={CHANGES_PER_FILE}{at}") or []
            for commit in commits:
                numbers += [pr["number"] for pr in _api(gh, f"repos/{repo_slug}/commits/{commit['sha']}/pulls") or []
                            if pr.get("merged_at")]
        except (subprocess.CalledProcessError, KeyError, TypeError):
            continue
    return list(dict.fromkeys(numbers))[:CHANGE_PRS]


def _stems(text):
    return {w.lower()[:6] for w in re.findall(r"[A-Za-z]{5,}", text) if w.lower() not in STOP | GENERIC}


def cache_reports(repo_slug, finding, gh, evaluation=None):
    """Cache issues and PRs worded in their own terms whose titles share a component word with the candidate."""
    key = (repo_slug, json.dumps(evaluation, sort_keys=True))
    if key not in _cache_hits:
        before = f" created:<{evaluation['before']}" if evaluation else ""
        found = {}
        for query in CACHE_QUERIES:
            _sleep(SEARCH_PAUSE)
            try:
                raw = gh(["search", "issues", query + before, "--repo", repo_slug, "--include-prs", "--limit",
                          str(CACHE_HITS), "--json", "number,title,state,url,isPullRequest"])
            except subprocess.CalledProcessError:
                continue
            for item in json.loads(raw or "[]"):
                found.setdefault(item["number"], item)
        _cache_hits[key] = list(found.values())
    hide = set((evaluation or {}).get("hide_numbers", []))
    words = _stems(finding["title"])
    return [h["number"] for h in _cache_hits[key]
            if h["number"] not in hide and words & _stems(h["title"])][:CACHE_THREADS]


def threads(repo_slug, hits, gh, evaluation=None, changed=(), reports=()):
    """Text of the PRs that last changed the cited code, the top hits, cache reports about the same component,
    and the issues their bodies reference (one hop)."""
    read = {}
    picks = [*((n, "changed the cited code") for n in changed), *((h["number"], "search hit") for h in hits[:THREADS]),
             *((n, "cache report on the same component") for n in reports)]
    for number, why in picks:
        if number not in read and (t := thread(repo_slug, number, gh, evaluation)):
            read[number] = {**t, "why": why}
    for t in list(read.values()):
        for number in [n for n in t["refs"] if n not in read][:REFS_PER_THREAD]:
            if (ref := thread(repo_slug, number, gh, evaluation)):
                read[number] = {**ref, "why": "referenced", "referenced_by": t["number"]}
    return list(read.values())


def pinning_tests(repo, names):
    """Test files that mention a rare cited symbol: a test may encode the behaviour as intended."""
    found = {}
    for name in names:
        for path in filter(is_test_path, _files_with(repo, name)):
            found.setdefault(path, []).append(name)
    return [{"path": p, "symbols": s} for p, s in sorted(found.items())]


def triage(out, repo, repo_slug, gh, mode="single", evaluation=None):
    out = Path(out)
    rows = []
    for c in final_candidates(out, mode):
        names = rare_symbols(repo, c["finding"])
        hits = upstream_hits(repo_slug, c["finding"], gh, names, evaluation) if repo_slug else []
        read = (threads(repo_slug, hits, gh, evaluation, change_prs(repo, repo_slug, c["finding"], gh),
                        cache_reports(repo_slug, c["finding"], gh, evaluation)) if repo_slug else [])
        rows.append({"candidate": c["id"], "symbols": names, "upstream_hits": hits, "threads": read,
                     "pinning_tests": pinning_tests(repo, names)})
    (out / "triage.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
    return rows
