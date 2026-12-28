"""The Alertmanager a config is for: its version, and how it reads matchers.

Since 0.27 Alertmanager has two matcher parsers, and --enable-feature=classic-mode or
utf8-strict-mode makes it use only one of them (matcher/compat). A command sets the target once,
from its options, the project config or the running Alertmanager it asks, and the checks and the
simulation read it where Alertmanager's versions differ.
"""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple, Optional, Tuple

from .config import ConfigError

Version = Tuple[int, int]
OLDEST, LATEST = (0, 24), (0, 35)  # the ones amlint knows
MODES = ("fallback", "classic", "utf8-strict")


class Target(NamedTuple):
    version: Version = LATEST
    mode: str = "fallback"
    asked: bool = False  # for this version, so a running Alertmanager's doesn't replace it

    @property
    def matchers(self) -> str:
        """The mode it reads matchers in: before 0.27 it has only the classic parser."""
        return self.mode if self.version >= (0, 27) else "classic"

    def lacks(self, since: Optional[int]) -> bool:
        """Whether it is older than Alertmanager 0.<since>."""
        return since is not None and self.version < (0, since)


_current: ContextVar[Target] = ContextVar("target", default=Target())
current = _current.get
use = _current.set


@contextmanager
def scope():
    """Whatever sets the target inside, it is the same again after."""
    before = current()
    try:
        yield
    finally:
        use(before)


def name(version: Version) -> str:
    return ".".join(map(str, version))


def came_with(since: int) -> str:
    """Why the target doesn't have something, for messages."""
    return f"came with Alertmanager 0.{since}, and this config is for {name(current().version)}"


def parse_version(value) -> Version:
    """The minor version in 0.32, v0.32.2 or 0.33.0-rc.0. ValueError if there is none, or one
    from before amlint's time."""
    text = str(value).strip()
    hit = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.\d+)?(?:[-+].*)?", text)
    if not hit:
        raise ValueError(f"'{text}' is not an Alertmanager version such as 0.32 or 0.34.1")
    version = int(hit[1]), int(hit[2])
    if version < OLDEST:
        yaml = (f". YAML reads {text}0 as {text}, so put the version in quotes"
                if isinstance(value, float) and version[1] < 10 else "")
        raise ValueError(f"{text} is older than {name(OLDEST)}, the oldest one amlint knows{yaml}")
    return version


def use_running(version) -> None:
    """Aim at a running Alertmanager's version, unless another one was asked for."""
    try:
        if not current().asked:
            use(current()._replace(version=parse_version(version)))
    except ValueError:
        pass  # a build without a version


def of_project(proj: dict, version: Optional[Version] = None, mode: Optional[str] = None) -> Target:
    """The target in the project config, where the options `version` and `mode` go first.
    ConfigError if it makes no sense."""
    if version is None and proj.get("alertmanager_version") is not None:
        try:
            version = parse_version(proj["alertmanager_version"])
        except ValueError as e:
            raise ConfigError(f"alertmanager_version: {e}") from None
    if mode is None:
        mode = proj.get("matcher_mode") or "fallback"
        if mode not in MODES:
            raise ConfigError(f"matcher_mode is '{mode}'. It must be {', '.join(MODES[:-1])} or "
                              f"{MODES[-1]}")
    if mode == "utf8-strict" and version is not None and version < (0, 27):
        raise ConfigError(f"matcher_mode utf8-strict came with Alertmanager 0.27, and "
                          f"alertmanager_version is {name(version)}")
    return Target(version or LATEST, mode, version is not None)
