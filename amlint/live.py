"""What a running Alertmanager says in its API: the config it has loaded (GET /api/v2/status), and
the alerts that fire.

The config isn't the text of its file. Alertmanager writes out what it has in memory: with every
default filled in, without comments, with <secret> for each secret and with absolute paths of the
template files. Its web UI shows the same text on the Status page.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, NamedTuple, Optional
from urllib.parse import urlsplit

from .httpconfig import Login, RequestError, get_json, server_address
from .linter import _matcher_nodes, _walk_routes

API = "/api/v2/status"
TIMEOUT = 30  # seconds


@dataclass(frozen=True)
class Silence:
    id: str
    created_by: str = ""
    comment: str = ""
    ends_at: Optional[datetime] = None


class Running(NamedTuple):
    config: str
    version: str  # "" if it doesn't say


@dataclass
class Alert:
    """A firing alert, and what Alertmanager says keeps it from every receiver."""
    labels: Dict[str, str]
    starts_at: datetime
    silenced_by: List[Silence]
    inhibited_by: List[Dict[str, str]]  # labels of firing alerts, {} for one that just ended


def fetch(url: str, login: Login) -> Running:
    """The config and version of the Alertmanager at `url`, which can also be a page of its web
    UI. RequestError if they can't be read."""
    address, doc = _get(url, API, login)
    config = doc.get("config") if isinstance(doc, dict) else None
    text = config.get("original") if isinstance(config, dict) else None
    if not isinstance(text, str):
        raise _unexpected(address)
    build = doc.get("versionInfo")
    return Running(text, str(build.get("version") or "") if isinstance(build, dict) else "")


def alerts(url: str, login: Login) -> List[Alert]:
    """The alerts that fire at the Alertmanager at `url`. RequestError if they can't be read."""
    address, found = _get(url, "/api/v2/alerts", login)
    try:
        silences = {}
        if any(a["status"]["silencedBy"] for a in found):
            silences = {s["id"]: Silence(s["id"], s["createdBy"], s["comment"], _time(s["endsAt"]))
                        for s in _get(url, "/api/v2/silences", login)[1]}
        labels = {a["fingerprint"]: a["labels"] for a in found}
        # a silence or an alert that isn't there any more has just ended
        return [Alert(a["labels"], _time(a["startsAt"]),
                      [silences.get(i, Silence(i)) for i in a["status"]["silencedBy"] or ()],
                      [labels.get(i, {}) for i in a["status"]["inhibitedBy"] or ()])
                for a in found]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise _unexpected(address) from None


def _time(text: str) -> datetime:
    """A time as Go writes it, to the second."""
    return datetime.fromisoformat(re.sub(r"\.\d+", "", text).replace("Z", "+00:00"))


def _unexpected(address: str) -> RequestError:
    return RequestError(f"{address} didn't answer like Alertmanager's API")


def _get(url: str, path: str, login: Login):
    """The address of the Alertmanager at `url`, and the JSON at `path` of its API."""
    address = server_address(url.partition("#")[0], "Alertmanager", "http://alertmanager:9093")
    if address.endswith(API):
        address = address[:-len(API)]
    try:
        return address, get_json(login, address + path, address, "Alertmanager", TIMEOUT)
    except RequestError as e:
        if e.status != 404:
            raise
        hint = "Check the path in the address" if urlsplit(address).path else \
            f"If Alertmanager is below a path there, add it, as in {address}/alertmanager"
        raise RequestError(f"{address} has no Alertmanager API (HTTP 404). {hint}") from None


def restore_empty_regexes(cfg: dict) -> None:
    """Alertmanager writes an empty regex as null, which it would refuse to load."""
    for node, _, prefix in _matcher_nodes(cfg):
        regexes = node.get(prefix + "match_re")
        for label, value in regexes.items() if isinstance(regexes, dict) else ():
            if value is None:
                regexes[label] = ""


def forget_group_by_resets(cfg: dict) -> List[str]:
    """Take every `group_by: []` out of a config that a running one is compared with. Alertmanager
    leaves them out of what it returns, although a route without one groups like its parent.
    Returns the paths of the routes where that makes a difference."""
    changed = []
    group_by: Dict[str, list] = {}  # path of a route -> what it now groups by
    route = cfg.get("route")
    for node, path in _walk_routes(route) if isinstance(route, dict) else ():
        inherited = group_by.get(path.rpartition(".")[0], [])
        own = node.get("group_by")
        if own == []:
            del node["group_by"]
            if inherited:
                changed.append(path)
        group_by[path] = own if isinstance(own, list) and own else inherited
    return changed
