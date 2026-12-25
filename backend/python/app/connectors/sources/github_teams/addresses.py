"""The address scheme of GitHub issues and pull requests.

Host-bound: ``/{owner}/{repo}/issues/{n}`` is a GitHub address only on a GitHub host;
another site's ``/a/b/issues/1`` is not.
"""

from __future__ import annotations

import re

from app.config.constants.arangodb import Connectors
from app.connectors.core.interfaces.connector.addresses import (
    AddressParts,
    AddressScheme,
    LinkTarget,
    dedup,
)
from app.models.entities import RecordType

# ``/{owner}/{repo}/pull/{n}`` or ``/issues/{n}``, then any tab or anchor.
_GITHUB_PATH = re.compile(r"^/([^/]+)/([^/]+)/(pull|issues)/(\d+)(?:/.*)?$")
_GITHUB_KIND = re.compile(r"/(?:pull|issues)/(?=\d+$)")
# The tabs of a pull request page. A pasted link often opens one of them.
_GITHUB_PR_TABS = ("files", "commits", "checks", "changes")

GITHUB_CONNECTOR_TYPES = (Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value)


def _is_github_host(host: str) -> bool:
    # github.com, or a GitHub Enterprise server named for it (github.corp.example).
    return host == "github.com" or host.endswith(".github.com") or "github" in host.split(".")


class GitHubScheme(AddressScheme):
    family = "github"
    host_bound = True
    samples = (
        "https://github.com/acme/api/pull/3081",
        "https://github.com/acme/api/issues/3081",
        "https://github.corp.example/acme/api/pull/7/files",
    )

    def owns_host(self, host: str) -> bool:
        return _is_github_host(host)

    def parse(self, parts: AddressParts) -> LinkTarget | None:
        github = _GITHUB_PATH.match(parts.path)
        if not github:
            return None
        owner, repo, kind, number = github.groups()
        base = f"{parts.origin}/{owner}/{repo}"
        pull, issue = f"{base}/pull/{number}", f"{base}/issues/{number}"
        # GitHub serves a pull request at either address; the record keeps the one
        # GitHub gave it.
        if kind == "pull":
            return LinkTarget(pull, dedup([pull, issue]), RecordType.PULL_REQUEST)
        return LinkTarget(issue, dedup([issue, pull]), RecordType.TICKET)

    def identity(self, target: LinkTarget) -> str:
        # GitHub serves an issue or pull request at either path, so the kind is not part of what names it.
        return _GITHUB_KIND.sub("/#", target.url, count=1)

    def linking_forms(self, target: LinkTarget) -> tuple[str, ...]:
        if target.record_type is not RecordType.PULL_REQUEST:
            return ()
        return tuple(f"{target.url}/{tab}" for tab in _GITHUB_PR_TABS)
