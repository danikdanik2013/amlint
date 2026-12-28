"""The config a running Alertmanager has loaded, from its API (GET /api/v2/status).

That isn't the text of its file. Alertmanager writes out what it has in memory: with every default
filled in, without comments, with <secret> for each secret and with absolute paths of the template
files. Its web UI shows the same text on the Status page.
"""

from typing import Dict, List
from urllib.parse import urlsplit

from .httpconfig import Login, RequestError, get_json, server_address
from .linter import _matcher_nodes, _walk_routes

API = "/api/v2/status"
TIMEOUT = 30  # seconds


def fetch(url: str, login: Login) -> str:
    """The config of the Alertmanager at `url`, which can also be a page of its web UI.
    RequestError if it can't be read."""
    address = server_address(url.partition("#")[0], "Alertmanager", "http://alertmanager:9093")
    if address.endswith(API):
        address = address[:-len(API)]
    try:
        doc = get_json(login, address + API, address, "Alertmanager", TIMEOUT)
    except RequestError as e:
        if e.status != 404:
            raise
        hint = "Check the path in the address" if urlsplit(address).path else \
            f"If Alertmanager is below a path there, add it, as in {address}/alertmanager"
        raise RequestError(f"{address} has no Alertmanager API (HTTP 404). {hint}") from None
    config = doc.get("config") if isinstance(doc, dict) else None
    text = config.get("original") if isinstance(config, dict) else None
    if not isinstance(text, str):
        raise RequestError(f"{address} didn't answer like Alertmanager's API")
    return text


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
