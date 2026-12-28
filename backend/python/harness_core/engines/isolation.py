"""Coding engines' sandbox floor (``policy/release.json`` ``engineIsolation``).

The release floor is gVisor: on a production install whose Docker daemon has no ``runsc``, an engine run is refused
with ``gvisor_unavailable`` and an admin's sentence naming the install guide, never run on plain runc. A dev or test
install may lower the floor with the one documented override (``devOverride.env`` set to ``true``, off by default);
the deployment reads it (``harness_engines.release``), never a layer below. PipesHub's own ``run_code`` sandboxes
are not engine runs and keep their own floor.

The floor is a release, not only a runtime kind (``engineIsolation.gvisor``): a ``runsc`` below ``minRelease``, inside
a ``knownBad`` range (a published escape), or of a release nobody recorded is not gVisor for engines
(``engine_modes``). Docker does not report a runtime's version, so the installer records it and the broker reports it
in its health (``GVISOR_RELEASE``). Unknown is not none (ADR-CAP-01): a release that cannot be read is refused, never
assumed current.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final, Literal

from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
from harness_core.engines.types import isolation_rank
from harness_core.sandbox.errors import IsolationUnavailable
from harness_core.sandbox.types import RuntimeMode

if TYPE_CHECKING:
    from collections.abc import Iterable

_ISOLATION = RELEASE_DEFAULTS.engine_isolation
_GVISOR = _ISOLATION.gvisor
OVERRIDE_ENV: Final = _ISOLATION.dev_override.env
INSTALL_GUIDE: Final = _ISOLATION.install_guide
RELEASE_FLOOR: Final = RuntimeMode(RELEASE_DEFAULTS.engine_profile.isolation_min)
OVERRIDE_FLOOR: Final = RuntimeMode(_ISOLATION.dev_override.isolation_min)
GVISOR_UNAVAILABLE: Final = "gvisor_unavailable"
MODE_UNAVAILABLE: Final = "mode_unavailable"
GVISOR_MIN_RELEASE: Final = _GVISOR.min_release
# A literal, so the flag-matrix scan (C-16) can name the setting the broker reads; test_gv9 holds it equal to the
# policy data's ``releaseEnv``, which the installer writes.
GVISOR_RELEASE_ENV: Final = "SANDBOX_RUNSC_RELEASE"
# One sentence for no gVisor and for a gVisor below the release floor: the admin's fix is the same page.
GVISOR_REQUIRED_MESSAGE: Final = (
    f"Coding engines need the gVisor sandbox runtime, release {GVISOR_MIN_RELEASE} or later, on this server"
    f" — install guide: {INSTALL_GUIDE}"
)
WEAKER_ISOLATION_MESSAGE: Final = "Coding engines run without gVisor — weaker isolation"

type ReleaseVerdict = Literal["ok", "unknown", "known_bad", "below_minimum"]

_RELEASE = re.compile(r"^(?:release-)?([0-9]{8})(?:\.([0-9]{1,4}))?$")


def parse_gvisor_release(raw: str | None) -> tuple[int, int] | None:
    """``release-YYYYMMDD.N``, ``YYYYMMDD.N`` or ``YYYYMMDD`` (its ``.0``) as a comparable pair; ``None`` otherwise."""
    match = _RELEASE.match((raw or "").strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def normal_gvisor_release(raw: str | None) -> str | None:
    """``raw`` as ``YYYYMMDD.N``, the form the broker reports; ``None`` when it is not a release."""
    release = parse_gvisor_release(raw)
    return None if release is None else f"{release[0]:08d}.{release[1]}"


def _known(raw: str) -> tuple[int, int]:
    release = parse_gvisor_release(raw)
    assert release is not None, raw  # the schema's pattern
    return release


_MIN: Final = _known(GVISOR_MIN_RELEASE)
_KNOWN_BAD: Final = tuple((_known(r.first), _known(r.last)) for r in _GVISOR.known_bad)


def gvisor_release_verdict(raw: str | None) -> ReleaseVerdict:
    """Whether engines may run on gVisor ``raw``: a known-bad range is named before the minimum, the sharper reason."""
    release = parse_gvisor_release(raw)
    if release is None:
        return "unknown"
    if any(first <= release <= last for first, last in _KNOWN_BAD):
        return "known_bad"
    return "ok" if release >= _MIN else "below_minimum"


def engine_modes(offered: Iterable[RuntimeMode], gvisor_release: str | None) -> frozenset[RuntimeMode]:
    """The runtimes coding engines may use from ``offered``: gVisor only at a release the floor admits. ``run_code``
    sandboxes do not go through this; they keep the broker's modes."""
    modes = frozenset(offered)
    if RuntimeMode.GVISOR in modes and gvisor_release_verdict(gvisor_release) != "ok":
        return modes - {RuntimeMode.GVISOR}
    return modes


def override_on(value: str | None) -> bool:
    """Whether the override variable's value turns it on: exactly ``true`` (any case), so a typo stays production."""
    return value is not None and value.strip().lower() == "true"


def release_floor(*, override: bool) -> RuntimeMode:
    """The floor every release engine profile carries: gVisor, or the override's on a dev or test install."""
    return OVERRIDE_FLOOR if override else RELEASE_FLOOR


def isolation_refusal(floor: RuntimeMode) -> IsolationUnavailable:
    """Why no offered runtime meets ``floor``: at gVisor's rank, the admin's words with the install guide."""
    if isolation_rank(floor) == isolation_rank(RuntimeMode.GVISOR):
        return IsolationUnavailable(GVISOR_REQUIRED_MESSAGE, reason=GVISOR_UNAVAILABLE)
    return IsolationUnavailable(f"no runtime at or above {floor}", reason=MODE_UNAVAILABLE)


__all__ = [
    "GVISOR_MIN_RELEASE",
    "GVISOR_RELEASE_ENV",
    "GVISOR_REQUIRED_MESSAGE",
    "GVISOR_UNAVAILABLE",
    "INSTALL_GUIDE",
    "MODE_UNAVAILABLE",
    "OVERRIDE_ENV",
    "OVERRIDE_FLOOR",
    "RELEASE_FLOOR",
    "WEAKER_ISOLATION_MESSAGE",
    "ReleaseVerdict",
    "engine_modes",
    "gvisor_release_verdict",
    "isolation_refusal",
    "normal_gvisor_release",
    "override_on",
    "parse_gvisor_release",
    "release_floor",
]
