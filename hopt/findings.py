"""Finding schema, citation repair and checks, and rung-0 candidate records."""

import copy
import json
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "findings.schema.json"


def load_schema():
    return json.loads(SCHEMA_PATH.read_text())


def reanchor_citations(value, source):
    """Correct only line ranges whose unchanged quote uniquely identifies source text."""
    result, adjustments = copy.deepcopy(value), []
    source = Path(source).resolve()

    def visit(item, pointer):
        if isinstance(item, dict):
            if {'path', 'start_line', 'end_line', 'quote'} <= item.keys():
                reanchor(item, pointer)
            for key, child in item.items():
                token = str(key).replace('~', '~0').replace('/', '~1')
                visit(child, pointer + '/' + token)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, pointer + '/' + str(index))

    def reanchor(citation, pointer):
        name, quote = citation['path'], citation['quote']
        start, end = citation['start_line'], citation['end_line']
        if (not isinstance(name, str) or not isinstance(quote, str) or
                type(start) is not int or type(end) is not int or not quote.strip() or
                '\\' in name or '\x00' in name):
            return
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            return
        try:
            path = (source / relative).resolve()
            if not path.is_relative_to(source):
                return
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeError, ValueError, RuntimeError):
            return
        lines, quote = text.splitlines(), quote.strip()
        if 1 <= start <= end <= len(lines) and end - start < 30 and quote in '\n'.join(lines[start - 1:end]):
            return
        offset = text.find(quote)
        if offset < 0 or text.find(quote, offset + 1) >= 0:
            return
        first = text.count('\n', 0, offset) + 1
        last = text.count('\n', 0, offset + len(quote) - 1) + 1
        if last - first >= 30 or quote not in '\n'.join(lines[first - 1:last]):
            return
        citation.update(start_line=first, end_line=last)
        adjustments.append({'pointer': pointer, 'path': name, 'old_lines': [start, end],
                            'new_lines': [first, last], 'reason': 'verbatim_unique'})

    visit(result, '')
    return result, adjustments


def citation_problem(finding, repo, rule_ids):
    """First reason this finding fails rung 0, or None."""
    if not set(finding["rule_ids"]) <= rule_ids:
        return f"Unknown rule IDs: {sorted(set(finding['rule_ids']) - rule_ids)}"
    if not finding["rule_ids"] and finding["basis"] != "new":
        return "Unmapped findings must declare a new hypothesis"
    if not finding["evidence"]:
        return "Missing evidence"
    for evidence in finding["evidence"]:
        relative = Path(evidence["path"])
        try:
            path = (repo / relative).resolve()
        except (ValueError, OSError, RuntimeError) as error:
            return f"Invalid evidence path: {evidence['path']!r} ({error.__class__.__name__})"
        if relative.is_absolute() or not path.is_relative_to(repo):
            return f"Evidence escapes repository: {relative}"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as error:
            return f"Unreadable evidence file: {relative} ({error.__class__.__name__})"
        start, end = evidence["start_line"], evidence["end_line"]
        if not 1 <= start <= end <= len(lines) or end - start >= 30:
            return f"Invalid evidence lines: {relative}:{start}-{end}"
        quote = evidence["quote"].strip()
        if not quote or quote not in "\n".join(lines[start - 1:end]):
            return f"Quote does not match source: {relative}:{start}-{end}"
    return None


def to_candidates(result, repo, rule_ids, harness, mode, session, start=1):
    repo = Path(repo).resolve()
    fixed, adjustments = reanchor_citations(result, repo)
    candidates = []
    for index, finding in enumerate(fixed["findings"]):
        prefix = f"/findings/{index}/"
        problem = citation_problem(finding, repo, rule_ids)
        candidates.append({
            "id": f"{harness}:{mode}:{start + index}", "harness": harness, "mode": mode,
            "finding": finding, "rung": None if problem else 0, "rung_reason": problem,
            "citation_adjustments": [a for a in adjustments if a["pointer"].startswith(prefix)],
            "sessions": [session], "debate": None, "group": None})
    return candidates
