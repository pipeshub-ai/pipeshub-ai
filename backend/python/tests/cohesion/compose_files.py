"""The shipped Compose files as data, for the cohesion cases that read them without Docker."""

from __future__ import annotations

import copy
import re
from functools import cache
from typing import TYPE_CHECKING, Any

import yaml

from tests.cohesion.support import REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

COMPOSE_DIR = REPO_ROOT / "deployment" / "docker-compose"
BASE = COMPOSE_DIR / "docker-compose.yml"


class ComposeLoader(yaml.SafeLoader):
    """Compose's merge tags: ``!reset`` removes the key, ``!override`` replaces it with the value given."""


def _override(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> Any:  # noqa: ANN401 - parsed YAML
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_object(node)


ComposeLoader.add_multi_constructor("!reset", lambda *_: None)  # pyright: ignore[reportUnknownLambdaType]
ComposeLoader.add_multi_constructor("!override", _override)


def render_defaults(value: str) -> str:
    """What ``${NAME:-d}`` / ``${NAME-d}`` render to with nothing set, innermost first so a default may itself hold
    one (``${PIPESHUB_APP_PINNED:-${PIPESHUB_IMAGE:-repo}:${IMAGE_TAG:-latest}}``)."""
    while True:
        rendered = re.sub(r"\$\{[A-Z0-9_]+:?-([^${}]*)\}", r"\1", value)
        if rendered == value:
            return rendered
        value = rendered


@cache
def _parse(text: str) -> dict[str, Any]:
    return yaml.load(text, Loader=ComposeLoader) or {}


def load_compose(path: Path) -> dict[str, Any]:
    # Parsed once per content: effective_service reloads a file (and the base) for every service it resolves, and
    # the pure-Python parse of every manifest per service ran a cohesion case past the 30s test timeout on CI.
    return copy.deepcopy(_parse(path.read_text(encoding="utf-8")))


def compose_services(path: Path) -> dict[str, dict[str, Any]]:
    return {name: service or {} for name, service in (load_compose(path).get("services") or {}).items()}


def is_fragment(service: dict[str, Any]) -> bool:
    """A service that only runs merged over one of the same name: an overlay file's entry."""
    return not any(key in service for key in ("image", "build", "extends"))


# What a service sets when it only swaps the image or the build of the base file's service (the e2e smoke's local
# image). A file whose every service is like that is merged over the base file, though its entries name an image or a
# build and so are not fragments; one complete service among them makes the file a standalone stack.
_IMAGE_SWAP_KEYS = {"image", "pull_policy", "build", "platform"}


def _swaps_image_only(service: dict[str, Any]) -> bool:
    build = service.get("build")
    # `build: ./dir` is a context alone, and a build that names its own context, Dockerfile, target or any other
    # setting is a different image: only a build that changes nothing but its arguments swaps the base file's image.
    if isinstance(build, str) or (isinstance(build, dict) and not build.keys() <= {"args"}):
        return False
    return set(service) <= _IMAGE_SWAP_KEYS


def _is_overlay_file(services: dict[str, dict[str, Any]]) -> bool:
    return any(is_fragment(s) for s in services.values()) or (bool(services) and all(_swaps_image_only(s) for s in services.values()))


def effective_service(path: Path, name: str) -> dict[str, Any]:
    """The service as Compose runs it: over what it ``extends`` and, in an overlay file, over the base file's.

    A key the overlay resets is ``None`` here, as absent as Compose makes it.
    """
    services = compose_services(path)
    service = {key: value for key, value in services[name].items() if key != "extends"}
    extended = services[name].get("extends")
    if isinstance(extended, dict):
        parent = (path.parent / extended["file"]).resolve() if "file" in extended else path
        return {**effective_service(parent, extended["service"]), **service}
    if path != BASE and _is_overlay_file(services):
        under = next((file for file in (BASE, _changed_overlay(path)) if file and name in compose_services(file)), None)
        if under:
            return {**effective_service(under, name), **service}
    return service


def _changed_overlay(path: Path) -> Path | None:
    """``docker-compose.<a>.<b>.yml`` is ``<a>``'s change to what ``docker-compose.<b>.yml`` adds: that file, if any."""
    parts = path.name.split(".")
    changed = path.with_name(f"docker-compose.{parts[-2]}.yml")
    return changed if len(parts) == 4 and changed.is_file() else None
