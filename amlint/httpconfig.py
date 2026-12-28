"""Requests to Prometheus and Alertmanager, and the login they get: headers and TLS settings.

The login comes from `--header`, and from the file of `--http-config`. That is the HTTP client
config `promtool` and `amtool` read with `--http.config.file`, and it is read the same way: every
value is text as it is written, paths are relative to the file, and a key amlint doesn't support
is an error, as leaving it out could send a request that the file didn't mean.

No error message here has a value in it, since that may be a secret.
"""

import http.client
import json
import os
import re
import ssl
import urllib.error
import urllib.request
from base64 import b64encode
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import yaml

_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_NOT_ALLOWED = re.compile(r"[^\t\x20-\x7e\x80-\xff]")
_BOOLEANS = {"true": True, "false": False}
_LOGINS = ("basic_auth", "authorization", "bearer_token", "bearer_token_file")
_KEYS = {
    "": (*_LOGINS, "http_headers", "tls_config", "follow_redirects", "enable_http2",
         "proxy_from_environment"),
    "basic_auth": ("username", "username_file", "password", "password_file"),
    "authorization": ("type", "credentials", "credentials_file"),
    "tls_config": ("ca", "ca_file", "cert_file", "key_file", "insecure_skip_verify"),
}
_HEADER_KEYS = ("values", "secrets", "files")


class HTTPConfigError(ValueError):
    """The login can't be used."""


class RequestError(ValueError):
    """A server didn't give what was asked for. `status` is its HTTP status, if it answered with
    an error."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Login:
    """What a request gets besides its address."""
    headers: Dict[str, str] = field(default_factory=dict)  # by name, in lower case
    context: Optional[ssl.SSLContext] = None
    follow_redirects: bool = True
    proxies: bool = True  # those of the environment, such as HTTPS_PROXY
    hint: str = "see --header and --http-config"  # what to do when it lacks something

    def open(self, url: str, timeout: float):
        """The response of a GET request, as urllib.request.urlopen() returns it."""
        handlers: List[urllib.request.BaseHandler] = [_Redirects(self, url)]
        if self.context:
            handlers.append(urllib.request.HTTPSHandler(context=self.context))
        if not self.proxies:
            handlers.append(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, headers={
            "Accept": "application/json", "User-Agent": "amlint"})
        self.sign(request)
        return urllib.request.build_opener(*handlers).open(request, timeout=timeout)

    def sign(self, request: urllib.request.Request) -> None:
        for name, value in self.headers.items():
            request.add_unredirected_header(name, value)


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows redirects, but gives the login only to the server it is meant for."""

    def __init__(self, login: Login, url: str) -> None:
        self._login = login
        self._url = url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self._login.follow_redirects:
            return None
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None and same_server(self._url, newurl):
            self._login.sign(request)
        return request


def same_server(url: str, other: str) -> bool:
    """Whether `other` is on the host of `url`, and no less encrypted."""
    a, b = urlsplit(url), urlsplit(other)
    return a.hostname == b.hostname and (a.scheme != "https" or b.scheme == "https")


def server_address(url: str, service: str, example: str) -> str:
    """The address of a server, which may have a path, without a slash at the end. RequestError
    if it isn't one, or has a password in it."""
    article = "an" if service[0] in "AEIOU" else "a"
    if "@" in url.split("//", 1)[-1].split("/", 1)[0]:  # don't print this one
        raise RequestError(f"the {service} address has a user name or password in it. Put them "
                           f"into a file for --http-config instead")
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError when it isn't a number
        valid = parts.scheme in ("http", "https") and parts.hostname \
            and not parts.query and not parts.fragment
    except ValueError:
        valid = False
    if not valid:
        raise RequestError(f"{url!r} is not {article} {service} address, such as {example}")
    return url.rstrip("/")


def get_json(login: Login, url: str, base: str, service: str, timeout: float, slow: str = ""):
    """The JSON at `url`, an address of the `service` at `base`. `slow` is what to do when it
    takes too long. RequestError if there is none."""
    try:
        with login.open(url, timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as e:
        with e:
            detail = _error_of(e)
        if e.code in (401, 403):
            detail += (". It refused the login or the tenant" if login.headers else
                       f". It needs a login or a tenant: {login.hint}")
        raise RequestError(f"{base} answered HTTP {e.code} {e.reason}{detail}", e.code) from None
    except (OSError, http.client.HTTPException) as e:  # URLError is an OSError
        reason = getattr(e, "reason", None) or e
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise RequestError(f"can't reach {service} at {base}: its certificate isn't "
                               f"trusted: {reason.verify_message}. If a private CA signed it, "
                               f"give that as ca_file with --http-config") from None
        reason = getattr(reason, "strerror", None) or reason
        if "timed out" in str(reason):
            reason = f"it took too long to answer{slow}"
        raise RequestError(f"can't reach {service} at {base}: "
                           f"{str(reason) or type(e).__name__}") from None
    try:
        return json.loads(body)
    except ValueError:
        raise RequestError(f"{base} didn't answer with JSON. Is this the address of "
                           f"{service} itself, and not of a login page or another "
                           f"service?") from None


def _error_of(response) -> str:
    """The reason in a Prometheus error answer: {"status": "error", "error": "..."}."""
    try:
        doc = json.loads(response.read())
        return f": {doc['error']}" if doc["error"] else ""
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
        return ""


def parse_header(text: str) -> Tuple[str, str]:
    """The name and value of a header given as "Name: value"."""
    name, _, value = text.partition(":")
    name = name.strip()
    if ":" not in text or not _NAME.fullmatch(name):
        raise HTTPConfigError("expected a header such as 'X-Scope-OrgID: team-a'")
    return name, _value(name, value)


def _value(name: str, value: str) -> str:
    value = value.strip()
    if not value or name.lower() == "authorization" and value.lower() in ("basic", "bearer"):
        raise HTTPConfigError(f"the {name} header has no value. Is the variable it comes from "
                              f"set?")
    if _NOT_ALLOWED.search(value):
        raise HTTPConfigError(f"the {name} header has a character that isn't allowed in one")
    return value


# ── The file ─────────────────────────────────────────────────────────

def load(path: str) -> Login:
    """The login in an HTTP client config file."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = yaml.load(f, Loader=yaml.BaseLoader)  # every scalar stays text
    except OSError as e:
        raise HTTPConfigError(e.strerror or type(e).__name__) from None
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        mark = getattr(e, "problem_mark", None)
        raise HTTPConfigError("not valid YAML" + (
            f", at line {mark.line + 1}" if mark else "")) from None
    return _File(os.path.dirname(path)).login(doc or {})


class _File:
    def __init__(self, directory: str) -> None:
        self._directory = directory

    def login(self, doc) -> Login:
        self._mapping(doc, "", _KEYS[""])
        login = Login(self._headers(doc))
        given = [key for key in _LOGINS if key in doc]
        if len(given) > 1:
            raise HTTPConfigError(f"it has more than one of {', '.join(given)}")
        authorization = self._authorization(doc)
        if authorization is not None:
            login.headers["authorization"] = _value("Authorization", authorization)
        if "tls_config" in doc:
            login.context = self._tls(self._mapping(
                doc["tls_config"], "tls_config", _KEYS["tls_config"]))
        login.follow_redirects = self._boolean(doc, "", "follow_redirects", True)
        login.proxies = self._boolean(doc, "", "proxy_from_environment", True)
        return login

    def _authorization(self, doc: dict) -> Optional[str]:
        if "basic_auth" in doc:
            auth = self._mapping(doc["basic_auth"], "basic_auth", _KEYS["basic_auth"])
            user, password = (self._secret(auth, "basic_auth", key) or ""
                              for key in ("username", "password"))
            return "Basic " + b64encode(f"{user}:{password}".encode()).decode()
        if "authorization" in doc:
            auth = self._mapping(doc["authorization"], "authorization",
                                 _KEYS["authorization"])
            kind = self._text(auth, "authorization", "type") or "Bearer"
            if kind.lower() == "basic":
                raise HTTPConfigError("authorization can't have the type Basic: use basic_auth "
                                      "for a password")
            credentials = self._secret(auth, "authorization", "credentials")
            if credentials is None:
                raise HTTPConfigError("authorization has no credentials")
            return f"{kind} {credentials}"
        token = self._secret(doc, "", "bearer_token")
        return None if token is None else f"Bearer {token}"

    def _headers(self, doc: dict) -> Dict[str, str]:
        out = {}
        headers = self._mapping(doc.get("http_headers") or {}, "http_headers", None)
        for name, entry in headers.items():
            if not isinstance(name, str) or not _NAME.fullmatch(name):
                raise HTTPConfigError(f"{name!r} is not the name of a header")
            if name.lower() == "authorization":
                raise HTTPConfigError("http_headers can't have Authorization: use authorization "
                                      "or basic_auth")
            where, values = f"http_headers.{name}", []
            self._mapping(entry, where, _HEADER_KEYS)
            for key in _HEADER_KEYS:
                items = entry.get(key) or []
                if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                    raise HTTPConfigError(f"{where}.{key} must be a list of texts")
                values += [self._read(i) for i in items] if key == "files" else items
            out[name.lower()] = ", ".join(_value(name, v) for v in values) or _value(name, "")
        return out

    def _tls(self, tls: dict) -> ssl.SSLContext:
        ca = self._text(tls, "tls_config", "ca")
        ca_file, cert, key = (self._path(tls, k) for k in ("ca_file", "cert_file", "key_file"))
        if bool(cert) != bool(key):
            raise HTTPConfigError("tls_config needs both cert_file and key_file, or neither")
        try:
            context = ssl.create_default_context(cafile=ca_file, cadata=ca or None)
        except (OSError, ValueError) as e:  # ssl.SSLError is an OSError
            raise HTTPConfigError(f"{tls.get('ca_file') or 'tls_config.ca'}: "
                                  f"{getattr(e, 'strerror', None) or e}") from None
        if cert:
            try:
                context.load_cert_chain(cert, key, password="")  # or it asks for one
            except (OSError, ValueError) as e:
                raise HTTPConfigError(f"{tls['cert_file']}, {tls['key_file']}: "
                                      f"{getattr(e, 'strerror', None) or e}") from None
        if self._boolean(tls, "tls_config", "insecure_skip_verify", False):
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    # Values, by the section they are in and its name

    @staticmethod
    def _mapping(value, where: str, keys: Optional[Tuple[str, ...]]) -> dict:
        """`value`, if it is a mapping of nothing but `keys`; None allows any."""
        if not isinstance(value, dict):
            raise HTTPConfigError(f"{where or 'it'} must be a mapping")
        for key in value:
            if keys is not None and key not in keys:
                raise HTTPConfigError(f"amlint doesn't support {_name(where, key)}. It reads "
                                      f"{', '.join(keys)}")
        return value

    @staticmethod
    def _text(section: dict, where: str, key: str) -> Optional[str]:
        value = section.get(key)
        if value is not None and not isinstance(value, str):
            raise HTTPConfigError(f"{_name(where, key)} must be a text")
        return value

    def _boolean(self, section: dict, where: str, key: str, default: bool) -> bool:
        value = self._text(section, where, key)
        if value is None:
            return default
        if value.lower() not in _BOOLEANS:
            raise HTTPConfigError(f"{_name(where, key)} must be true or false")
        return _BOOLEANS[value.lower()]

    def _secret(self, section: dict, where: str, key: str) -> Optional[str]:
        """The value of `key`, or of the file that `key`_file names."""
        value = self._text(section, where, key)
        file = self._text(section, where, key + "_file")
        if value is not None and file is not None:
            raise HTTPConfigError(f"it has both {_name(where, key)} and "
                                  f"{_name(where, key)}_file")
        return value if file is None else self._read(file)

    def _path(self, tls: dict, key: str) -> Optional[str]:
        value = self._text(tls, "tls_config", key)
        return os.path.join(self._directory, value) if value else None

    def _read(self, name: str) -> str:
        try:
            with open(os.path.join(self._directory, name), encoding="utf-8") as f:
                return f.read().strip()
        except OSError as e:
            raise HTTPConfigError(f"{name}: {e.strerror or type(e).__name__}") from None
        except UnicodeDecodeError:
            raise HTTPConfigError(f"{name}: not a text file") from None


def _name(where: str, key) -> str:
    return f"{where}.{key}" if where else str(key)
