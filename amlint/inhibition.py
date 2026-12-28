"""
What a new config inhibits that the old one didn't, and the other way round, for `amlint diff`.

The rules are compared by what they do, not by their text. A rule of one config is reported
unless the rules of the other provably inhibit everything it does (see implication.py), so a new
order, another spelling, or one rule for two values in place of two rules isn't a change. Only
"provably" counts: a rule that does the same in a way amlint can't prove is reported.
"""

import itertools
import re
from dataclasses import dataclass
from math import prod
from typing import List, Optional, Sequence, Tuple

from .implication import contradict, implies
from .linter import Matcher, _dict_items, _matchers, _scalar
from .routing import Router, receivers_of

_MAX_PARTS = 64  # a rule with more combinations of values is compared as a whole
# prod|staging, also as ^(prod|staging)$: Alertmanager anchors every regex anyway
_ALTERNATIVES = re.compile(r"\^?(?:\((?:\?:)?([\w :/@|-]+)\)|([\w :/@|-]+))\$?")


@dataclass
class _Rule:
    path: str
    source: List[Matcher]
    target: List[Matcher]
    equal: List[str]


@dataclass
class InhibitionChange:
    """A rule that inhibits alerts the other config doesn't, or not in as many cases."""
    more: bool  # a rule of the new config; if not, one of the old config
    rule: str  # inhibit_rules[i], in that config
    source: List[str]
    target: List[str]
    equal: List[str]
    receivers: List[str]  # who gets the alerts it inhibits, in the new config
    line: int = 0
    col: int = 0


def diff_inhibition(old: dict, new: dict, router: Router) -> List[InhibitionChange]:
    """The rules that make the two configs inhibit different alerts, those of `new` first.
    `router` is the one of the new config."""
    before, after = _rules(old), _rules(new)
    return [
        InhibitionChange(more, rule.path, _texts(rule.source), _texts(rule.target), rule.equal,
                         receivers_of(router, rule.target))
        for more, rules, others in ((True, after, before), (False, before, after))
        for rule in rules if not _covered(rule, others)
    ]


def _rules(cfg: dict) -> List[_Rule]:
    out = []
    for i, rule in _dict_items(cfg.get("inhibit_rules")):
        equal = rule.get("equal")
        out.append(_Rule(
            f"inhibit_rules[{i}]", _matchers(rule, "source_"), _matchers(rule, "target_"),
            list(dict.fromkeys(map(_scalar, equal))) if isinstance(equal, list) else []))
    return out


def _texts(matchers: List[Matcher]) -> List[str]:
    return [label if op == "?" else f'{label}{op}"{value}"' for label, op, value in matchers]


def _covered(rule: _Rule, others: Sequence[_Rule]) -> bool:
    """Whether `others` inhibit every alert that `rule` does, if it does any."""
    return all(any(_part_covered(source, target, rule, by) for by in others)
               for source, target in _parts(rule) if not _does_nothing(source, target, rule))


def _does_nothing(source: List[Matcher], target: List[Matcher], rule: _Rule) -> bool:
    """Whether `rule` can't inhibit anything with a source and a target that match these: there
    are none, or they all match both sides of the rule, and such alerts are exempt."""
    return (contradict(source) or contradict(target)
            or implies(source, rule.target) and implies(target, rule.source))


def _part_covered(source: List[Matcher], target: List[Matcher], rule: _Rule, by: _Rule) -> bool:
    """Whether `by` inhibits what `rule` does with a source and a target that match these."""
    if not (implies(source, by.source) and implies(target, by.target)):
        return False
    for name in by.equal:
        value = _pinned(source, name)
        if name not in rule.equal and (value is None or value != _pinned(target, name)):
            return False
    # Alerts that match both sides don't inhibit each other. `by` must not exempt two alerts for
    # that reason unless `rule` does.
    return (contradict(target + by.source) or contradict(source + by.target)
            or implies(target + by.source, rule.source)
            and implies(source + by.target, rule.target))


def _pinned(matchers: List[Matcher], name: str) -> Optional[str]:
    """The one value the matchers allow for a label, if there is an = matcher for it."""
    return next((value for label, op, value in matchers if label == name and op == "="), None)


def _parts(rule: _Rule) -> List[Tuple[List[Matcher], List[Matcher]]]:
    """The rule as (source, target) pairs that together match what it does, with a pair for each
    value of a regex such as prod|staging. What one side says about an `equal` label goes for
    the other side too."""
    # each matcher as the ones to put in its place
    options = [[(label, "=", v) for v in (_values(value) if op == "=~" else [])]
               or [(label, op, value)] for label, op, value in rule.source + rule.target]
    if prod(map(len, options)) > _MAX_PARTS:
        options = [[m] for m in rule.source + rule.target]
    n = len(rule.source)
    parts = []
    for matchers in itertools.product(*options):
        source, target = list(matchers[:n]), list(matchers[n:])
        parts.append((source + [m for m in target if m[0] in rule.equal],
                      target + [m for m in source if m[0] in rule.equal]))
    return parts


def _values(regex: str) -> List[str]:
    m = _ALTERNATIVES.fullmatch(regex)
    return (m[1] or m[2]).split("|") if m else []
