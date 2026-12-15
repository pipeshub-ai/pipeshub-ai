"""Every place this repository runs Next.js turns its usage reporting off.

`next build` and `next dev` send anonymous usage data to Vercel unless NEXT_TELEMETRY_DISABLED=1 is set. The images
build the frontend, and the hot-reload container runs the dev server, so each of those must set it.

Run: python3 -m unittest discover -s scripts -p 'test_next_telemetry.py'
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLAG = re.compile(r"\bNEXT_TELEMETRY_DISABLED=[\"']?1\b")
NEXT_RUN = re.compile(r"\b(npm run (build|dev)|next (build|dev|start))\b")


def _flag_before_run(line: str) -> bool:
    """The line sets the flag before it runs Next.js: a flag after the command, or in a trailing comment, does not reach it."""
    flag, run = FLAG.search(line), NEXT_RUN.search(line)
    return bool(flag and run and flag.start() < run.start())
FRONTEND = re.compile(
    r"(^|\s)(COPY|ADD)\s+(--\S+\s+)*frontend/|^WORKDIR\s+\S*frontend\b", re.MULTILINE
)
# A script reaches the frontend tree by cd-ing into it or by copying it elsewhere first (the native bundle builds a copy).
FRONTEND_REF = re.compile(r"(^|[\s\"'/}])frontend(/|\b)")
EXPORT = re.compile(r"\s*export\s+NEXT_TELEMETRY_DISABLED=[\"']?1\b")


def _tracked(pattern: str) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "--", pattern],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [ROOT / line for line in out.stdout.splitlines() if line]


def _stages(text: str) -> list[tuple[int, str]]:
    """(first line number, text) of each FROM stage, continuation lines joined."""
    joined: list[tuple[int, str]] = []
    buf, start = "", 0
    for number, line in enumerate(text.splitlines(), 1):
        if not buf:
            start = number
        buf += line.rstrip("\\") + " " if line.rstrip().endswith("\\") else line
        if not line.rstrip().endswith("\\"):
            joined.append((start, buf))
            buf = ""
    stages: list[tuple[int, list[tuple[int, str]]]] = []
    for number, line in joined:
        if re.match(r"\s*FROM\s", line, re.IGNORECASE):
            stages.append((number, []))
        if stages:
            stages[-1][1].append((number, line))
    return [
        (first, "\n".join(f"{n}\t{line}" for n, line in lines))
        for first, lines in stages
    ]


def dockerfile_findings(name: str, text: str) -> list[str]:
    """Each RUN of a frontend stage that runs Next.js before NEXT_TELEMETRY_DISABLED=1 is set in that stage."""
    findings = []
    for _, stage in _stages(text):
        body = "\n".join(line.split("\t", 1)[1] for line in stage.splitlines())
        if not FRONTEND.search(body):
            continue
        flag_set = False
        for numbered in stage.splitlines():
            number, line = numbered.split("\t", 1)
            if re.match(r"\s*ENV\s", line) and FLAG.search(line):
                flag_set = True
            if (
                re.match(r"\s*RUN\s", line)
                and NEXT_RUN.search(line)
                and not (flag_set or _flag_before_run(line))
            ):
                findings.append(f"{name}:{number}")
    return findings


def script_findings(name: str, text: str) -> list[str]:
    """Each line of a script that runs Next.js on the frontend tree before the script exports the flag, unless the line sets it."""
    lines = [
        (number, line)
        for number, line in enumerate(text.splitlines(), 1)
        if not line.lstrip().startswith("#")
    ]
    if not FRONTEND_REF.search("\n".join(line for _, line in lines)):
        return []
    findings = []
    exported = False
    for number, line in lines:
        if EXPORT.match(line):
            exported = True
        elif NEXT_RUN.search(line) and not (exported or _flag_before_run(line)):
            findings.append(f"{name}:{number}")
    return findings


class FindingsTest(unittest.TestCase):
    def test_a_frontend_build_without_the_flag_is_found(self) -> None:
        text = "FROM node AS frontend-build\nWORKDIR /app/frontend\nCOPY frontend/ ./\nRUN npm run build\n"
        self.assertEqual(dockerfile_findings("Dockerfile", text), ["Dockerfile:4"])

    def test_the_flag_set_earlier_in_the_stage_or_on_the_run_line_passes(self) -> None:
        env = "FROM node AS f\nWORKDIR /app/frontend\nENV NEXT_TELEMETRY_DISABLED=1\nRUN npm run build\n"
        inline = "FROM node AS f\nCOPY frontend/ ./\nRUN NEXT_TELEMETRY_DISABLED=1 \\\n    npm run build\n"
        self.assertEqual(dockerfile_findings("a", env), [])
        self.assertEqual(dockerfile_findings("b", inline), [])

    def test_the_flag_in_another_stage_does_not_count(self) -> None:
        text = "FROM node AS a\nENV NEXT_TELEMETRY_DISABLED=1\nFROM node AS b\nCOPY frontend/ ./\nRUN npm run build\n"
        self.assertEqual(dockerfile_findings("Dockerfile", text), ["Dockerfile:5"])

    def test_a_backend_build_stage_is_not_a_frontend_stage(self) -> None:
        self.assertEqual(
            dockerfile_findings(
                "D", "FROM node\nWORKDIR /app/backend\nRUN npm run build\n"
            ),
            [],
        )

    def test_a_dev_script_must_export_the_flag(self) -> None:
        script = "#!/bin/bash\ncd /app/frontend\nnpm run dev &\n"
        self.assertEqual(script_findings("run.sh", script), ["run.sh:3"])
        self.assertEqual(
            script_findings(
                "run.sh",
                "#!/bin/bash\nexport NEXT_TELEMETRY_DISABLED=1\n" + script[12:],
            ),
            [],
        )
        inline = "#!/bin/bash\n(cd frontend && NEXT_TELEMETRY_DISABLED=1 npm run build)\n# `next build` writes out/\n"
        self.assertEqual(script_findings("e2e.sh", inline), [])

    def test_an_export_after_the_next_run_does_not_cover_it(self) -> None:
        script = "#!/bin/bash\ncd frontend\nnpm run build\nexport NEXT_TELEMETRY_DISABLED=1\nnpm run dev\n"
        self.assertEqual(script_findings("late.sh", script), ["late.sh:3"])
        for line in (
            "cd frontend && npm run build; export NEXT_TELEMETRY_DISABLED=1",
            "cd frontend && npm run build # NEXT_TELEMETRY_DISABLED=1",
        ):
            with self.subTest(line=line):
                self.assertEqual(script_findings("late.sh", f"#!/bin/bash\n{line}\n"), ["late.sh:2"])
        dockerfile = "FROM node AS frontend-build\nWORKDIR /app/frontend\nRUN npm run build && export NEXT_TELEMETRY_DISABLED=1\n"
        self.assertEqual(dockerfile_findings("Dockerfile", dockerfile), ["Dockerfile:3"])

    def test_a_script_that_builds_a_copy_of_the_frontend_must_set_the_flag(
        self,
    ) -> None:
        script = '#!/bin/bash\ncp -R "$repo/frontend" "$work/ui"\n(cd "$work/ui" && npm ci && npm run build)\n'
        self.assertEqual(script_findings("build-node.sh", script), ["build-node.sh:3"])
        exported = script.replace("\ncp", "\nexport NEXT_TELEMETRY_DISABLED=1\ncp", 1)
        self.assertEqual(script_findings("build-node.sh", exported), [])

    def test_a_frontend_named_only_in_a_comment_does_not_make_a_next_script(
        self,
    ) -> None:
        script = "#!/bin/bash\n# unlike frontend/\ncd api && npm run build\n"
        self.assertEqual(script_findings("api.sh", script), [])


class RepositoryTest(unittest.TestCase):
    def test_every_dockerfile_frontend_stage_sets_the_flag_before_running_next(
        self,
    ) -> None:
        files = _tracked("*Dockerfile*")
        self.assertTrue(files, "no Dockerfile found")
        findings = [
            f
            for path in files
            for f in dockerfile_findings(str(path.relative_to(ROOT)), path.read_text())
        ]
        self.assertEqual(findings, [])

    def test_every_script_that_starts_next_exports_the_flag(self) -> None:
        findings = [
            f
            for pattern in ("deployment/**/*.sh", "scripts/**/*.sh")
            for path in _tracked(pattern)
            for f in script_findings(str(path.relative_to(ROOT)), path.read_text())
        ]
        self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
