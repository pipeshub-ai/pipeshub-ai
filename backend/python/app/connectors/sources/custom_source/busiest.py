"""The ten sources with the most writes, refusals and backlog, from the service's log lines (``watch.py``).

    python -m app.connectors.sources.custom_source.busiest < connectors.log
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

_LINE = re.compile(r"custom_source\.(?P<kind>write|backlog) source=(?P<source>[A-Za-z0-9_-]+)(?P<fields>(?: [a-z_]+=[^\s\"]+)+)")


def busiest(lines: Iterable[str], top: int = 10) -> dict[str, list[tuple[str, int]]]:
    """``writes``: entries pushed; ``refusals``: entries refused; ``backlog``: items not indexed, as last reported."""
    writes: Counter[str] = Counter()
    refusals: Counter[str] = Counter()
    backlog: dict[str, int] = {}
    for line in lines:
        match = _LINE.search(line)
        if match is None:
            continue
        fields = dict(part.split("=", 1) for part in match["fields"].split())
        if match["kind"] == "write":
            writes[match["source"]] += int(fields.get("items", 0))
            refusals[match["source"]] += int(fields.get("refused", 0))
        else:
            backlog[match["source"]] = int(fields.get("not_indexed", 0))
    return {
        name: [(source, n) for source, n in counted.most_common(top) if n]
        for name, counted in (("writes", writes), ("refusals", refusals), ("backlog", Counter(backlog)))
    }


def main() -> None:
    for name, rows in busiest(sys.stdin).items():
        sys.stdout.write(f"{name}\n" + "".join(f"  {source}  {n}\n" for source, n in rows))


if __name__ == "__main__":
    main()
