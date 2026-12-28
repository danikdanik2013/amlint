"""Reports for CI servers: GitLab Code Quality for `check`, JUnit for `test`.

Both are written the way GitLab's own parsers read them, which its docs leave partly open:
lib/gitlab/ci/parsers/codequality/code_climate.rb and lib/gitlab/ci/parsers/test/junit.rb.
"""

import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Iterable, List, NamedTuple, Optional, Tuple

from .linter import ERROR, INFO, WARN, Finding

_GITLAB_SEVERITY = {ERROR: "critical", WARN: "major", INFO: "info"}


def repo_path(path: str, root: Optional[str]) -> str:
    """The path relative to the root of the repository, or as it is when it isn't in there."""
    if root:
        try:
            rel = os.path.relpath(os.path.abspath(path), root)
        except ValueError:  # another drive on Windows
            return path
        if rel != ".." and not rel.startswith(".." + os.sep):
            return rel.replace(os.sep, "/")
    return path


def gitlab(findings: Iterable[Tuple[str, Finding]]) -> str:
    """A GitLab Code Quality report of (path, finding) pairs."""
    seen: Counter = Counter()
    report = []
    for path, f in findings:
        # GitLab compares the fingerprints of two branches to tell new findings from old ones, so a
        # route added above must not change them: they leave out lines and list indexes. It drops
        # all but one finding with the same fingerprint, so equal ones are counted.
        same = (path, f.code, *(re.sub(r"(?<=\[)\d+(?=\])|(?<=\bline )\d+", "", text)
                                for text in (f.where, f.msg)))
        seen[same] += 1
        fingerprint = hashlib.sha256(json.dumps([*same, seen[same]]).encode()).hexdigest()
        where = f" ({f.where})" if f.where else ""
        report.append({
            # merge requests show the engine and the description, but not the name of the check
            "description": f"{f.code}: {f.msg}{where}",
            "check_name": f.code,
            "engine_name": "amlint",
            "fingerprint": fingerprint,
            "severity": _GITLAB_SEVERITY[f.level],
            "location": {"path": path, "lines": {"begin": f.line or 1}},
        })
    return json.dumps(report, indent=2)


class Case(NamedTuple):
    """One test case of a JUnit report."""
    name: str
    file: str
    line: Optional[int] = None
    outcome: str = ""  # "failure", "error", or "" when it passed
    message: str = ""  # one line on what went wrong
    text: str = ""     # the details


def junit(classname: str, cases: List[Case]) -> str:
    """A JUnit XML report with one <testsuite> per file."""
    root = ET.Element("testsuites", name="amlint")
    for file in dict.fromkeys(c.file for c in cases):
        part = [c for c in cases if c.file == file]
        suite = _element(root, "testsuite", name=file)
        names, used = {c.name for c in part}, set()
        for c in part:
            name, n = c.name, 1
            while name in used or n > 1 and name in names:  # GitLab shows only one test of a name
                n += 1
                name = f"{c.name} ({n})"
            used.add(name)
            case = _element(suite, "testcase", classname=classname, name=name, file=file,
                            line=c.line)
            if c.outcome:
                # GitLab shows only the text, Jenkins and others the message too
                _element(case, c.outcome, c.text or c.message, message=c.message)
            elif c.text:
                _element(case, "system-out", c.text)
        _counts(suite, part)
    _counts(root, cases)
    ET.indent(root)
    # ASCII with character references, so that the encoding of the terminal or shell can't break it
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, "us-ascii").decode()


def _counts(element, cases: List[Case]) -> None:
    outcomes = Counter(c.outcome for c in cases)
    element.set("tests", str(len(cases)))
    element.set("failures", str(outcomes["failure"]))
    element.set("errors", str(outcomes["error"]))


def _element(parent, tag: str, text: Optional[str] = None, **attributes):
    element = ET.SubElement(parent, tag, {k: _xml(str(v)) for k, v in attributes.items()
                                          if v is not None})
    element.text = None if text is None else _xml(text)
    return element


def _xml(text: str) -> str:
    """Without the characters that XML can't have, even escaped."""
    return re.sub("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "\ufffd", text)
