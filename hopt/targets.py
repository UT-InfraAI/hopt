"""Resolve a GitHub repository root or a benchmark name to one immutable checkout."""

import json
from pathlib import Path
import re
from urllib.parse import quote

SLUG = re.compile(r"[\w][\w.-]*/[\w][\w.-]*", re.ASCII)
GITHUB = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/", re.IGNORECASE)


def parse_repo(target):
    target = target.strip()
    slug = GITHUB.sub("", target).removesuffix("/").removesuffix(".git")
    if SLUG.fullmatch(slug):
        return slug
    if GITHUB.match(target) and slug.count("/") > 1:
        raise ValueError("Use the repository root URL. To inspect a branch or PR, pass --commit with its full SHA.")
    raise ValueError(f"Not a GitHub repository: {target!r} (use owner/repo or a github.com URL)")


def commit_sha(value):
    if not re.fullmatch(r"[0-9a-fA-F]{40}", value):
        raise ValueError("--commit requires a full 40-character commit SHA")
    return value.lower()


def resolve(target, gh, harness_file=None, commit=None):
    """Only a benchmark name (owner__repo) selects a research pin. URLs always identify a live project."""
    if commit is not None:
        commit = commit_sha(commit)
    if "/" not in target and harness_file and Path(harness_file).exists():
        for entry in json.loads(Path(harness_file).read_text()):
            if entry["name"] == target:
                return {**entry, "commit": commit or entry["commit"]}
    repo = parse_repo(target)
    meta = json.loads(gh(["api", f"repos/{repo}"]))
    full = meta["full_name"]
    sha = commit or json.loads(gh(["api", f"repos/{full}/commits/{quote(meta['default_branch'], safe='')}"]))["sha"]
    return {"name": full.replace("/", "__").lower(), "title": meta.get("description") or full, "tier": "adhoc",
            "url": f"https://github.com/{full}.git", "repo": full, "commit": sha,
            "language": meta.get("language"), "stars": meta.get("stargazers_count"),
            "forks": meta.get("forks_count")}
