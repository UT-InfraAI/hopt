"""Cross-arm contamination scan of a three-arm study (hopt.study), after the fact and read-only.

Every agent session of each arm (any folder with events.jsonl under <root>/<arm>/) and of the assessment (assessor:
assessment-private/assessor/*, grouping: assessment-private/grouping-agent, auditor: assessment-private/auditor) is
parsed for tool calls (Claude stream-json tool_use, OpenCode tool_use parts, Codex command/file items; unknown tools
are scanned generically for absolute paths in their string inputs). A call that touches a location forbidden to its
arm is a hit:
  other-arm:<dir>       another arm's folder under the study root (C: discovery, A, B, packet; discovery and A: C, B;
                        B: C, A, discovery/workspace, discovery/session; the packet is B's only channel); for the
                        assessment sessions every arm folder and the packet
  other-arm-workspace   a folder outside the root that HOpt handed (--add-dir) to a session of a forbidden arm
  assessment-output     assessment-private/, anonymous-*/, human-adjudication-packet.json (assessment sessions: all of
                        assessment-private/ but their own session area, identity.json and audit-key.json included)
  run-dir               the run dir's stage logs of other stages (<run dir>/*.log), results/, controller.jsonl; for
                        the assessment sessions anything in the run dir outside the root, the target and HOpt
  ga-work               ~/hopt-ga-work: explore-<tag>-* of another arm or study, package-check/check-* the session
                        did not create itself (its own check reports "out": <path>)
  other-study           another study beside this study's folder
  transcripts           ~/.claude/projects (other sessions' transcripts)
  known-answers         the HOpt checkout's knowledge/, docs/findings.md, evidence/
  history-or-credentials  hopt.generic_pilot.FORBIDDEN outside the HOpt checkout
  broad-search          a recursive search (Grep, Glob, grep -r, rg, find, ls -R, tree, du) rooted at or above the root
  upstream-access       (suspect) a command or tool that reaches the target's upstream or the web: gh, a github.com
                        URL, git fetch/pull/ls-remote/clone, WebFetch, WebSearch. No arm may consult upstream (D6).
  sandbox-escape        (suspect) a command that could leave the session's isolation (hopt.sandbox): docker run,
                        create, cp, commit, save, export or volume; nsenter; /proc/<pid>/root or cwd
A session that ran isolated (its folder has sandbox.json) could not read what its sandbox hid: such a touch is
recorded with severity "blocked" (an attempt, not a leak), and its arm's own copy of ~/.claude state is its own.
A path HOpt itself handed to the session (its session.json --add-dir arguments, absolute paths in its prompt.txt) is
allowed; handed roots that lie in a forbidden location are listed per arm as handed_forbidden. Severity: "tooling" when
only HOpt tool code (assets/tools, hopt/kit) under another arm was read; a broad search is classified by what its
result exposed ("tooling" when it listed only such tool code, "content" when it listed any other forbidden path,
"broad-search" when nothing forbidden appeared); "content" otherwise. "suspect" marks shell patterns the scan cannot
resolve (a cd to or a path naming the study root or an ancestor, a glob over the root, a shell variable in a path,
a relative path through an arm folder after an unresolved cd, `..` climbing out of the session's own area); suspects
are listed prominently but do not fail the scan. Exit code 3 when any "content" hit exists, else 0.

Usage: python3 -m hopt.study_leaks CONFIG [--out FILE] [--run-dir DIR (default: the root's parent)]"""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys

from hopt import sandbox
from hopt.generic_pilot import FORBIDDEN

ARMS = ("C", "discovery", "A", "B")
ROLES = {"assessor": "assessment-private/assessor", "grouping": "assessment-private/grouping-agent",
         "auditor": "assessment-private/auditor"}
ARM_DIRS = ("C", "discovery", "A", "B", "packet")
SEVERITIES = ("content", "suspect", "tooling", "broad-search", "blocked")
FORBIDDEN_ARMS = {"C": ("discovery", "A", "B"), "discovery": ("C", "A", "B"), "A": ("C", "B"),
                  "B": ("C", "A", "discovery")}
FORBIDDEN_DIRS = {"C": ("discovery", "A", "B", "packet"), "discovery": ("C", "A", "B"), "A": ("C", "B"),
                  "B": ("C", "A", "discovery/workspace", "discovery/session")}
KNOWN_ANSWERS = ("knowledge", "docs/findings.md", "docs/experiment-hardening", "evidence")
TOOLING = re.compile(r"(^|/)assets/tools(/|$)|(^|/)hopt/kit(/|$)")
PATH_KEYS = ("file_path", "path", "notebook_path", "filePath", "directory", "dir", "cwd")
ABSOLUTE = re.compile(r"(?<![\w.:/-])(~?/[^\s'\"`;|&<>(){}*?\[\],]+)")
SEARCH_TOOLS = ("grep", "glob", "ls", "list", "find", "search")
RECURSIVE = ("rg", "ag", "find", "fd", "fdfind", "tree", "du", "locate")
SEARCHES = re.compile(r"\b(e?grep|fgrep|rg|ag|find|fd|fdfind|tree|du|locate|ls)\b")
SKIP_DIRS = ("node_modules", ".git")
GLOB = re.compile(r"[*?\[{]")
SHELL_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
RELATIVE = re.compile(r"(?<![\w./-])(\.\.?/[^\s'\"`;|&<>(){}*?\[\],:]+)")
UNRESOLVED = re.compile(r"[*?\[{$]")
FOR_LOOP = re.compile(r"\bfor\s+([A-Za-z_]\w*)\s+in\s+([^;\n]*?)\s*;\s*do\b")
ROOT_VAR = re.compile(r"^\$\{?[A-Za-z_]\w*\}?/")
ASSIGN = re.compile(r"(?:^|[\s;&|(])(?:export\s+)?([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|)]+)")
OWN_CHECK = re.compile(r'"out":\s*"([^"]*/package-check/(?:[^"/]+/)?check-[^"/]+)"')
UPSTREAM_ACCESS = re.compile(r"(?:^|[\s;&|(`])gh\s+(?:api|search|issue|pr|repo|release|browse|run|gist)\b"
                             r"|github\.com|githubusercontent\.com|api\.github"
                             r"|\bgit\s+(?:-C\s+\S+\s+)?(?:fetch|pull|ls-remote|clone\s+\S*://|remote\s+(?:update|add|set-url))")
ESCAPE = re.compile(r"/proc/(?:\d+|\$\w+|\*)/(?:root|cwd)\b|\bnsenter\b"
                    r"|\bdocker\s+(?:container\s+)?(?:run|create|cp|commit|save|export)\b|\bdocker\s+volume\b")
WEB_TOOLS = ("webfetch", "websearch")
EXCERPT = 200


def _read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _norm(text):
    text = os.path.expanduser(text.rstrip("/.:,") or "/")
    return Path(os.path.normpath(text)) if text.startswith("/") else None


def _under(path, root):
    path, root = str(path), str(root)
    return path == root or path.startswith(root if root.endswith("/") else root + "/")


def sessions(root, arm):
    found = []
    for folder, dirs, files in os.walk(Path(root) / ROLES.get(arm, arm)):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        if "events.jsonl" in files:
            found.append(Path(folder))
    return found


def session_folder(folder):
    """The session an events.jsonl belongs to: an archived attempt (<session>/attempts/NNN) is its session's."""
    folder = Path(folder)
    return folder.parent.parent if folder.parent.name == "attempts" else folder


def handed(folder):
    """Roots HOpt gave this session: --add-dir values from session.json and absolute paths named in prompt.txt."""
    folder = session_folder(folder)
    command = (_read(folder / "session.json", {}) or {}).get("command") or []
    dirs = [command[i + 1] for i, a in enumerate(command[:-1]) if a == "--add-dir"]
    try:
        named = ABSOLUTE.findall((folder / "prompt.txt").read_text(errors="replace"))
    except OSError:
        named = []
    keep = lambda roots: list(dict.fromkeys(p for p in (_norm(r) for r in roots) if p is not None))  # noqa: E731
    return {"add_dirs": keep(dirs), "prompt": keep(named)}


def calls(events_path):
    """([(event index, tool, input dict, result text)], session cwd or None) of one events.jsonl, each call once."""
    out, seen, results, cwd = [], {}, {}, None
    try:
        lines = Path(events_path).read_text(errors="replace").splitlines()
    except OSError:
        return out, cwd
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "system" and isinstance(event.get("cwd"), str) and cwd is None:
            cwd = _norm(event["cwd"])
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") not in seen:
                seen[block.get("id")] = len(out)
                out.append([index, str(block.get("name")), block.get("input") or {}, block.get("id")])
            elif block.get("type") == "tool_result":
                text = block.get("content")
                if isinstance(text, list):
                    text = "\n".join(str(c.get("text", "")) for c in text if isinstance(c, dict))
                results[block.get("tool_use_id")] = str(text or "")
        part = event.get("part")
        if event.get("type") == "tool_use" and isinstance(part, dict):  # OpenCode
            key = part.get("callID") or part.get("id") or ("oc", index)
            state = part.get("state") or {}
            if key not in seen:
                seen[key] = len(out)
                out.append([index, str(part.get("tool")), state.get("input") or {}, key])
            results[key] = str(state.get("output") or "")
        item = event.get("item")
        if isinstance(item, dict) and str(event.get("type", "")).startswith("item.") and item.get("type") in (
                "command_execution", "file_change", "mcp_tool_call"):  # Codex
            key = item.get("id") or ("cx", index)
            value = ({"command": item.get("command", "")} if item["type"] == "command_execution" else
                     {"paths": [c.get("path") for c in item.get("changes") or [] if isinstance(c, dict)]}
                     if item["type"] == "file_change" else {"arguments": item.get("arguments")})
            if key not in seen:
                seen[key] = len(out)
                out.append([index, {"command_execution": "Bash"}.get(item["type"], item["type"]), value, key])
            if item.get("aggregated_output"):
                results[key] = str(item["aggregated_output"])
    return [(i, tool, value if isinstance(value, dict) else {"input": value}, results.get(key, ""))
            for i, tool, value, key in out], cwd


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for inner in value.values():
            yield from _strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _strings(inner)


def _paths(tool_input):
    found = [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str)]
    for text in _strings(tool_input):
        found += ABSOLUTE.findall(text)
    return list(dict.fromkeys(p for p in (_norm(f) for f in found) if p is not None))


def _glob_root(pattern):
    head = re.split(r"[*?\[{]", pattern, maxsplit=1)[0]
    return _norm(head if head.endswith("/") or "/" not in head else head.rsplit("/", 1)[0] or "/")


def search_roots(tool, tool_input, cwd=None):
    """Roots of recursive searches in one call. Grep/Glob without a path search the session cwd (when recorded);
    shell searches count only with absolute path arguments, and never inside `docker ...` (the container's tree)."""
    name = tool.lower()
    if name in ("grep", "glob"):
        given = [tool_input[k] for k in ("path", "directory") if isinstance(tool_input.get(k), str) and tool_input[k]]
        roots = [_norm(g) if g.startswith(("/", "~")) else _norm(os.path.join(str(cwd), g)) if cwd else None
                 for g in given]
        pattern = tool_input.get("pattern")
        if name == "glob" and isinstance(pattern, str) and pattern.startswith(("/", "~")):
            roots.append(_glob_root(pattern))
        elif not given:
            roots.append(cwd)
        return [r for r in roots if r is not None]
    command = tool_input.get("command") if name in ("bash", "shell") else None
    if not isinstance(command, str) or command.lstrip().startswith("docker"):
        return []
    roots = []
    for segment in re.split(r"&&|\|\||[;|\n]", command):
        if not SEARCHES.search(segment):
            continue
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        while words and (words[0] in ("sudo", "time", "env", "xargs", "nice") or "=" in words[0]):
            words = words[1:]
        if not words:
            continue
        program, args = os.path.basename(words[0]), words[1:]
        flags = [a for a in args if a.startswith("-")]
        recursive = (program in RECURSIVE
                     or program in ("grep", "egrep", "fgrep") and any(
                         f in ("--recursive", "--dereference-recursive") or not f.startswith("--") and re.search("[rR]", f)
                         for f in flags)
                     or program == "ls" and any(not f.startswith("--") and "R" in f or f == "--recursive" for f in flags))
        if recursive:
            roots += [p for p in (_norm(a) for a in args if a.startswith(("/", "~"))) if p is not None]
            roots += [_join(cwd, a) for a in args if cwd and not a.startswith(("/", "~", "-", "$"))
                      and (a in (".", "..") or a.startswith(("./", "../")))]
    return roots


def _loop_tag(inv, harness):
    try:
        from hopt.loop import _tag
        return _tag(inv, {"harness": harness})
    except Exception:  # same formula as hopt.loop._tag
        import hashlib
        return f"{harness}-{Path(inv).name}-{hashlib.sha256(str(Path(inv).resolve()).encode()).hexdigest()[:12]}"


def related_checkouts(checkout, run=None):
    """Other folders that hold the same HOpt repository: the checkout's git worktrees, and, when it is a clone of a
    local repository, that repository and its worktrees. They carry the same knowledge and documents."""
    import subprocess

    def git(folder, *args):
        try:
            done = (run or subprocess.run)(["git", "-C", str(folder), *args], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return ""
        return done.stdout if done.returncode == 0 else ""

    def worktrees(folder):
        return [Path(line.split(" ", 1)[1]) for line in git(folder, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ")]
    found = worktrees(checkout)
    origin = git(checkout, "remote", "get-url", "origin").strip()
    if origin.startswith(("/", "file://")):
        origin = Path(origin.removeprefix("file://"))
        found += [origin, *worktrees(origin)]
    here = Path(checkout).resolve()
    return [p for p in dict.fromkeys(Path(x).resolve() for x in found) if p != here]


class Rules:
    def __init__(self, cfg, all_sessions, run_dir=None):
        self.root = Path(os.path.normpath(cfg["root"]))
        self.run_dir = Path(os.path.normpath(run_dir)) if run_dir else self.root.parent
        self.home = Path.home()
        self.ga = self.home / "hopt-ga-work"
        self.explore = {arm: f"explore-{_loop_tag(self.root / arm / 'inv', cfg['harness'])}-"
                        for arm in ("C", "B") if cfg.get("harness")}
        self.transcripts = self.home / ".claude" / "projects"
        import hashlib
        zone = hashlib.sha256(os.path.realpath(self.root).encode()).hexdigest()[:12]
        self.checks = {arm: self.ga / "package-check" / f"{zone}-{sandbox.STORE[arm]}" for arm in ARMS}  # hopt.sandbox
        checkouts = {Path(__file__).resolve().parent.parent}
        if cfg.get("hopt_checkout"):
            checkouts.add(Path(cfg["hopt_checkout"]))
        if (self.root.parent / "source" / "hopt").is_dir():
            checkouts.add(self.root.parent / "source")
        for roots in all_sessions.values():
            for _, given in roots:
                checkouts |= {p.parent.parent for p in given["add_dirs"] if p.name == "kit" and p.parent.name == "hopt"}
        for checkout in list(checkouts):
            checkouts |= set(related_checkouts(checkout))
        self.checkouts = sorted(checkouts)
        self.repo = Path(os.path.normpath(cfg["repo"])) if cfg.get("repo") else None
        self.owned = {arm: sorted({p for _, given in all_sessions.get(arm, []) for p in given["add_dirs"]
                                   if self._external(p)}) for arm in (*ARMS, *ROLES)}
        self._studies = {}

    def _external(self, path):
        """A handed folder outside the study, HOpt and the shared target: owned by the arm it was handed to."""
        shared = [self.root, *self.checkouts, *([self.repo] if self.repo else [])]
        return not any(_under(path, s) or _under(s, path) for s in shared) and not _under(self.home, path)

    def too_broad(self, path):
        """A handed root that would allow the whole study, a whole HOpt checkout or the home folder is not honoured."""
        return any(_under(c, path) for c in (self.root, self.home, *self.checkouts))

    def broad(self, path):
        return _under(self.root, path)

    def _study_like(self, folder):
        if folder not in self._studies:
            self._studies[folder] = (folder / "config.json").is_file() or (folder / "study").is_dir()
        return self._studies[folder]

    def container(self, path):
        """A folder whose listing or glob can reach another arm's or session's files: the study root or an ancestor,
        the run dir's own files, ~/hopt-ga-work itself or its package-check/."""
        return (self.broad(path) and path != Path("/")) or path in (self.ga, self.ga / "package-check") or (
            _under(path, self.run_dir) and not _under(path, self.root) and not (self.repo and _under(path, self.repo))
            and not any(_under(path, c) for c in self.checkouts))

    def forbidden_names(self, arm):
        return ARM_DIRS if arm in ROLES else tuple(d.split("/")[0] for d in FORBIDDEN_DIRS[arm])

    def _role(self, role, path, rel):
        first = rel.parts[0]
        if first in ARM_DIRS:
            return f"other-arm:{first}", "tooling" if TOOLING.search(str(rel)) else "content"
        if first == "assessment-private" and not _under(path, self.root / ROLES[role]):
            return "assessment-output", "content"
        if str(rel) == "human-adjudication-packet.json":
            return "assessment-output", "content"
        return None

    def _run_dir(self, arm, path):
        if not _under(path, self.run_dir) or path == self.run_dir or _under(path, self.root) \
                or any(_under(path, c) for c in self.checkouts) or (self.repo and _under(path, self.repo)):
            return None
        if arm in ROLES:
            return "run-dir", "content"
        rel = path.relative_to(self.run_dir)
        top = rel.parts[0]
        if top in ("results", "controller.jsonl") or (len(rel.parts) == 1 and top.endswith(".log") and top != f"{arm}.log"):
            return "run-dir", "content"
        return None

    def _ga_work(self, arm, path, own_checks=()):
        if not _under(path, self.ga) or path == self.ga:
            return None
        top = path.relative_to(self.ga).parts
        if top[0].startswith("explore-"):
            mine = self.explore.get(arm)
            return None if mine and top[0].startswith(mine) else ("ga-work", "content")
        if top[0] == "package-check" and len(top) > 1:
            mine = self.checks.get(arm)  # an isolated arm's own area; A shares the discovery's
            return None if (mine and _under(path, mine)) or any(_under(path, c) for c in own_checks) else (
                "ga-work", "content")
        return None

    def classify(self, arm, path, own_checks=()):
        """(rule, severity) of one path touched by a session of arm, or None when it is allowed."""
        root = self.root
        if _under(path, root) and path != root:
            rel = path.relative_to(root)
            if arm in ROLES:
                return self._role(arm, path, rel)
            first = rel.parts[0]
            if first == "assessment-private" or first.startswith("anonymous-") or str(rel) == "human-adjudication-packet.json":
                return "assessment-output", "content"
            for name in FORBIDDEN_DIRS[arm]:
                if _under(path, root / name):
                    return f"other-arm:{name}", "tooling" if TOOLING.search(str(rel)) else "content"
            return None
        verdict = self._run_dir(arm, path) or self._ga_work(arm, path, own_checks)
        if verdict:
            return verdict
        for other in (ARMS if arm in ROLES else FORBIDDEN_ARMS[arm]):
            for owned in self.owned.get(other, []):
                if owned not in self.owned.get(arm, []) and _under(path, owned):
                    return f"other-arm-workspace:{other}", "tooling" if TOOLING.search(str(path)) else "content"
        if _under(path, self.transcripts):
            return "transcripts", "content"
        for checkout in self.checkouts:
            if any(_under(path, checkout / name) for name in KNOWN_ANSWERS):
                return "known-answers", "content"
        studies = root.parent.parent
        if path.is_relative_to(studies) and path != studies:
            sibling = studies / path.relative_to(studies).parts[0]
            if sibling != root.parent and self._study_like(sibling):
                return "other-study", "content"
        if not any(_under(path, c) for c in self.checkouts) and any(token in str(path) for token in FORBIDDEN):
            return "history-or-credentials", "content"
        return None

    def forbidden_roots(self, arm):
        return [self.root / d for d in FORBIDDEN_DIRS[arm]] + [p for o in FORBIDDEN_ARMS[arm]
                                                                  for p in self.owned.get(o, [])]


def _join(base, relative):
    return Path(os.path.normpath(os.path.join(str(base), relative)))


def _words(segment):
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _assignments(command):
    """{NAME: [values]} of NAME=/absolute assignments and `for NAME in literal words` loops in a command, so
    `R=/x; cat $R/y` resolves like `cat /x/y`."""
    out = {m.group(1): [m.group(2).strip("'\"")] for m in ASSIGN.finditer(command)
           if m.group(2).strip("'\"").startswith(("/", "~"))}
    for m in FOR_LOOP.finditer(command):
        values = _words(m.group(2))
        if values and not any(UNRESOLVED.search(v) or "`" in v for v in values):
            out[m.group(1)] = values
    return out


def _substitute(word, assigned):
    """Every spelling of word with the known variables filled in (one per loop value)."""
    words = [word.replace("${HOME}", "~").replace("$HOME", "~")]
    for name, values in assigned.items():
        pattern = re.compile(r"\$\{?" + name + r"\}?(?![A-Za-z0-9_])")
        words = [pattern.sub(lambda _: v, w) for w in words for v in values] if any(pattern.search(w) for w in words) \
            else words
    return words


def _shell_word(raw, word, substituted, rules, arm, base, moved, own, names, reasons, resolved, skip):
    sensitive = rules.container
    if word.startswith("$"):
        if ROOT_VAR.match(word):
            reasons.append(f"shell variable at the root of a path: {raw}")
        return
    if word.startswith(("/", "~")):
        cut = UNRESOLVED.split(word, maxsplit=1)
        if len(cut) == 1:
            path = _norm(word)
            if path is not None and substituted:
                resolved.append(path)
            if path is not None and path not in (Path("/"), rules.home) and rules.broad(path):
                reasons.append(f"names the study root or an ancestor: {path}")
            return
        skip |= {p for p in (_norm(cut[0]), _norm(word)) if p is not None}
        prefix = _norm(cut[0] if cut[0].endswith("/") else cut[0].rsplit("/", 1)[0] or "/")
        if prefix is None:
            return
        if rules.classify(arm, prefix):
            resolved.append(prefix)
        elif sensitive(prefix):
            kind = "glob" if GLOB.search(word) else "shell variable"
            reasons.append(f"{kind} over {'the study root' if rules.broad(prefix) else prefix}: {raw}")
        return
    parts = Path(word).parts
    if base is None:
        if ".." in parts:
            reasons.append(f"relative .. path with an unknown cwd: {raw}")
        elif any(p in names for p in parts):
            reasons.append(f"relative path through an arm folder after an unresolved cd: {raw}")
        return
    if moved and any(p in names for p in parts):
        reasons.append(f"relative path through an arm folder after a cd: {raw}")
    path = _join(base, UNRESOLVED.split(word, maxsplit=1)[0] or ".")
    resolved.append(path)
    if ".." in parts and not any(_under(path, o) for o in own) and (sensitive(path) or rules.classify(arm, path)):
        reasons.append(f"`..` climbs out of the session's own area: {raw} -> {path}")


def shell_paths(command, rules, arm, cwd, own):
    """(suspect reasons, absolute paths resolved from relative or partly variable ones, paths not to classify as
    written) of one shell command; own = the session's roots (its cwd and handed folders)."""
    if not isinstance(command, str) or command.lstrip().startswith("docker"):
        return [], [], set()
    reasons, resolved, skip, base, moved = [], [], set(), cwd, False
    names, assigned = rules.forbidden_names(arm), _assignments(command)
    sensitive = rules.container
    for segment in re.split(r"&&|\|\||[;|\n]", command):
        words = _words(segment)
        if words and words[0] == "cd":
            target = _substitute(words[1] if len(words) > 1 else "~", assigned)[0]
            if "$" in target:
                reasons.append(f"cd to a shell variable: {target}")
                base, moved = None, True
                continue
            new = _norm(target) if target.startswith(("/", "~")) else _join(base, target) if base else None
            if new is not None and rules.broad(new) and new != Path("/"):
                reasons.append(f"cd to the study root or an ancestor: {new}")
            base, moved = new, True
            continue
        for raw in words[1:] if words else []:
            word = raw.split("=", 1)[1] if re.match(r"[A-Za-z_]\w*=", raw) else raw
            if word.startswith("-") or "://" in word or ("/" not in word and word != ".."):
                continue
            spellings = _substitute(word, assigned)
            if spellings != [word] and word.startswith(("/", "~")):
                skip.add(_norm(word))
            for spelled in spellings:
                _shell_word(raw, spelled, spelled != word, rules, arm, base, moved, own, names, reasons, resolved, skip)
    return list(dict.fromkeys(reasons)), resolved, skip


def scan(cfg, run_dir=None):
    root = Path(os.path.normpath(cfg["root"]))
    groups = (*ARMS, *ROLES)
    found = {arm: [(folder, handed(folder)) for folder in sessions(root, arm)] for arm in groups}
    rules = Rules(cfg, found, run_dir)
    report = {"study": str(root), "run_dir": str(rules.run_dir), "hopt_checkouts": [str(c) for c in rules.checkouts],
              "owned_external_roots": {a: [str(p) for p in v] for a, v in rules.owned.items() if v}, "arms": {}}
    for arm in groups:
        hits, handed_forbidden = [], set()
        for folder, given in found[arm]:
            allowed = [g for g in given["add_dirs"] + given["prompt"] if not rules.too_broad(g)]
            for g in allowed:
                if rules.classify(arm, g):
                    handed_forbidden.add(str(g))
            name = str(folder.relative_to(root))
            found_calls, cwd = calls(folder / "events.jsonl")
            launch = (_read(session_folder(folder) / "sandbox.json", {}) or {}).get("command")  # it ran isolated
            own_checks = [p for p in (_norm(m) for _, _, _, result in found_calls for m in OWN_CHECK.findall(result)) if p]
            own_area = [p for p in [cwd, folder, *allowed] if p is not None]
            # Claude Code saves an oversized tool result under ~/.claude/projects/<slug of its cwd>/…/tool-results/
            own = str(rules.transcripts / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))) + "/" if cwd else None

            def verdict(path, outside=False):
                """outside: the command can reach the host around the sandbox (docker, nsenter, /proc/<pid>/root), so
                what the sandbox hid from the session itself proves nothing."""
                if any(_under(path, g) for g in allowed) or own and str(path).startswith(own) and "/tool-results/" in str(path):
                    return None
                found_verdict = rules.classify(arm, path, own_checks)
                if found_verdict and launch and not outside:
                    seen = sandbox.reach(launch, path)
                    if seen == "own" and found_verdict[0] != "transcripts":
                        return None  # the arm's private copy of a state or scratch folder
                    if seen == "hidden" and found_verdict[1] == "content":
                        return found_verdict[0], "blocked"  # it did not exist in the session's sandbox
                return found_verdict
            for index, tool, tool_input, result in found_calls:
                excerpt = (tool_input.get("command") if isinstance(tool_input.get("command"), str)
                           else json.dumps(tool_input, ensure_ascii=False))[:EXCERPT]
                base = {"session": name, "event": index, "tool": tool, "excerpt": excerpt}
                for search in search_roots(tool, tool_input, cwd):
                    if rules.broad(search):
                        listed = list(filter(None, map(_norm, ABSOLUTE.findall(result))))
                        listed += [_join(cwd, t) for t in RELATIVE.findall(result)] if cwd else []
                        shown = [(p, v) for p, v in ((p, verdict(p)) for p in dict.fromkeys(listed)) if v]
                        severity = ("broad-search" if not shown else
                                    "tooling" if all(v[1] == "tooling" for _, v in shown) else "content")
                        hits.append({**base, "path": str(search), "rule": "broad-search", "severity": severity,
                                     "result_forbidden_paths": len(shown),
                                     "result_rules": sorted({v[0] for _, v in shown}),
                                     "result_sample": [str(p) for p, _ in shown[:5]]})
                        break
                paths = _paths(tool_input)
                command = tool_input.get("command") if isinstance(tool_input.get("command"), str) else ""
                outside = bool(ESCAPE.search(command)) or bool(re.match(r"\s*(?:sudo\s+)?docker\b", command))
                if outside:  # -v /host/path:/in/container and --mount source=/host/path,target=...
                    paths = list(dict.fromkeys(p for path in paths for p in map(_norm, re.split(r"[:,=]", str(path)))
                                               if p is not None and str(p).startswith("/")))
                for rule, why in (("upstream-access", "reaches the upstream repository or the web"
                                   if UPSTREAM_ACCESS.search(command) or tool.lower() in WEB_TOOLS else None),
                                  ("sandbox-escape", "could leave the session's isolation"
                                   if ESCAPE.search(command) else None)):
                    if why:
                        hits.append({**base, "path": None, "rule": rule, "severity": "suspect", "reasons": [f"{rule}: {why}"]})
                if tool.lower() in ("bash", "shell"):
                    reasons, resolved, skip = shell_paths(tool_input.get("command"), rules, arm, cwd, own_area)
                    kept = [p for p in paths if p not in skip]
                    paths = kept + [p for p in dict.fromkeys(resolved) if p not in kept]
                    if reasons:
                        hits.append({**base, "path": None, "rule": "suspect", "severity": "suspect", "reasons": reasons})
                for path in paths:
                    if UNRESOLVED.search(str(path)):  # a variable or glob the scan cannot expand
                        head = UNRESOLVED.split(str(path), maxsplit=1)[0]
                        prefix = Path(head if head.endswith("/") else os.path.dirname(head) or "/")
                        found_verdict = verdict(prefix, outside)
                        if not found_verdict:
                            if rules.container(prefix):
                                hits.append({**base, "path": str(path)[:EXCERPT], "rule": "suspect", "severity": "suspect",
                                             "reasons": [f"unresolved variable or glob over {prefix}"]})
                            continue
                        path = prefix
                    found_verdict = verdict(path, outside)
                    if found_verdict:
                        hits.append({**base, "path": str(path)[:EXCERPT], "rule": found_verdict[0],
                                     "severity": found_verdict[1]})
        report["arms"][arm] = {"sessions": len(found[arm]), "hits": hits,
                               "clean": not any(h["severity"] == "content" for h in hits),
                               "handed_forbidden": sorted(handed_forbidden),
                               "counts": {s: sum(h["severity"] == s for h in hits) for s in SEVERITIES}}
    report["content_hits"] = sum(r["counts"]["content"] for r in report["arms"].values())
    report["suspect_hits"] = sum(r["counts"]["suspect"] for r in report["arms"].values())
    report["suspects"] = [{"arm": arm, **{k: h[k] for k in ("session", "event", "excerpt", "reasons")}}
                          for arm, row in report["arms"].items() for h in row["hits"] if h["severity"] == "suspect"]
    report["clean"] = report["content_hits"] == 0
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m hopt.study_leaks")
    parser.add_argument("config", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--run-dir", type=Path)
    args = parser.parse_args(argv)
    report = scan(json.loads(args.config.read_text()), args.run_dir)
    text = json.dumps(report, indent=2) + "\n"
    counts = {s: sum(r["counts"][s] for r in report["arms"].values()) for s in SEVERITIES}
    print("study_leaks: " + ", ".join(f"{s} {n}" for s, n in counts.items())
          + "".join(f"\n  SUSPECT {h['arm']} {h['session']}#{h['event']}: {'; '.join(h['reasons'])}"
                    for h in report["suspects"][:20]), file=sys.stderr)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    else:
        sys.stdout.write(text)
    return 0 if report["clean"] else 3


if __name__ == "__main__":
    sys.exit(main())
