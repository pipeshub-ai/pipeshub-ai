"""Gate on Trivy's config scan of the rendered Helm chart: a HIGH or CRITICAL misconfiguration fails unless the
reviewed exception file lists it with a justification.

    python3 -I scripts/security/chart_config_gate.py split RENDERED.yaml DIR
        Writes each manifest of a `helm template` render to DIR/<Kind>_<name>.yaml, so Trivy names the resource a
        finding is in (one multi-document file would name only the file).
    python3 -I scripts/security/chart_config_gate.py check TRIVY.json [--exceptions FILE]
        Reads `trivy config --format json` of that DIR. Exit 1 on a HIGH/CRITICAL finding no exception covers, on an
        exception that no longer matches a finding (so the list stays the reviewed backlog), or on a malformed line.

Exception lines: ``<check ID> <Kind>/<name>[/<container>] <justification>``. Blank lines and ``#`` comments are
ignored. The container part is there so a new container added to an accepted pod is not covered by the old entry.
scripts/security/chart_scan.py renders every profile and runs both steps; each profile has its own exception file,
scripts/security/chart-exceptions/<profile>.txt.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

GATED = frozenset({"HIGH", "CRITICAL"})
_CONTAINER = re.compile(r"\bContainer '([^']+)'")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(frozen=True)
class Finding:
    check: str
    resource: str
    severity: str
    message: str

    @property
    def key(self) -> tuple[str, str]:
        return self.check, self.resource


def resource_file(kind: str, name: str) -> str:
    return f"{_UNSAFE.sub('-', kind)}_{_UNSAFE.sub('-', name)}.yaml"


def split(rendered: Path, out: Path) -> int:
    import yaml  # PyYAML from the tools lock; only this step needs it.

    out.mkdir(parents=True, exist_ok=True)
    written = 0
    for doc in yaml.safe_load_all(rendered.read_text(encoding="utf-8")):
        if not isinstance(doc, dict) or "kind" not in doc:
            continue
        target = out / resource_file(str(doc["kind"]), str(doc.get("metadata", {}).get("name", "unnamed")))
        if target.exists():
            raise SystemExit(f"two manifests render to {target.name}")
        target.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        written += 1
    return written


def findings(report: dict) -> list[Finding]:
    out = []
    for result in report.get("Results") or []:
        resource = Path(result.get("Target", "")).name.removesuffix(".yaml").replace("_", "/", 1)
        for m in result.get("Misconfigurations") or []:
            if m.get("Status") != "FAIL" or m.get("Severity") not in GATED:
                continue
            container = _CONTAINER.search(m.get("Message", ""))
            where = f"{resource}/{container.group(1)}" if container else resource
            out.append(Finding(m["ID"], where, m["Severity"], m.get("Message", "")))
    return out


def parse_exceptions(lines: Iterable[str]) -> tuple[dict[tuple[str, str], str], list[str]]:
    accepted: dict[tuple[str, str], str] = {}
    errors = []
    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            errors.append(f"line {n}: want '<check ID> <Kind>/<name>[/<container>] <justification>': {line}")
            continue
        check, resource, why = parts
        if "/" not in resource:
            errors.append(f"line {n}: resource {resource} is not <Kind>/<name>[/<container>]")
            continue
        if (check, resource) in accepted:
            errors.append(f"line {n}: {check} {resource} is listed twice")
            continue
        accepted[(check, resource)] = why
    return accepted, errors


def check(report: dict, exception_lines: Iterable[str]) -> list[str]:
    accepted, problems = parse_exceptions(exception_lines)
    found = findings(report)
    seen = {f.key for f in found}
    for f in found:
        if f.key not in accepted:
            problems.append(f"{f.severity} {f.check} {f.resource}: {f.message}")
    for key in accepted:
        if key not in seen:
            problems.append(f"stale exception {key[0]} {key[1]}: no such finding any more; remove the line")
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("split")
    s.add_argument("rendered", type=Path)
    s.add_argument("out", type=Path)
    c = sub.add_parser("check")
    c.add_argument("report", type=Path)
    c.add_argument("--exceptions", type=Path, required=True)
    args = p.parse_args(argv)

    if args.cmd == "split":
        print(f"chart-config: {split(args.rendered, args.out)} manifests in {args.out}")
        return 0
    report = json.loads(args.report.read_text(encoding="utf-8"))
    problems = check(report, args.exceptions.read_text(encoding="utf-8").splitlines())
    total = len(findings(report))
    if problems:
        print(f"chart-config: {len(problems)} problem(s) ({total} HIGH/CRITICAL finding(s) in the render)", file=sys.stderr)
        for line in problems:
            print(f"  {line}", file=sys.stderr)
        print(f"Fix the chart, or list an accepted finding with its justification in {args.exceptions.name}.",
              file=sys.stderr)
        return 1
    print(f"chart-config: {total} HIGH/CRITICAL finding(s), each a reviewed exception")
    return 0


if __name__ == "__main__":
    sys.exit(main())
