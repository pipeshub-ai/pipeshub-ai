"""Unit tests for app.modules.parsers.yaml.structural_yaml_parser."""

import re
import time
import tracemalloc

import pytest

from app.models.blocks import BlockType, DataFormat, GroupSubType, GroupType
from app.modules.parsers.yaml.structural_yaml_parser import (
    MAX_BLOCK_LINES,
    MAX_NAMED_SCOPES,
    MAX_PATH_SEGMENT_CHARS,
    MAX_PATH_SEGMENTS,
    MAX_SCOPE_LABEL_CHARS,
    StructuralYAMLParser,
)
from app.modules.parsers.yaml.template_dialect import DIALECTS, TemplateDialect

TAG = re.compile(r"\{\{.*?\}\}", re.S)

HELM_DEPLOYMENT = """\
{{- /* Validate required secrets before deployment */ -}}
{{- include "app.validateRequiredSecrets" . }}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ include "app.fullname" . }}
  labels:
    {{- include "app.labels" . | nindent 4 }}
spec:
  {{- if not .Values.autoscaling.enabled }}
  replicas: {{ .Values.replicaCount }}
  {{- end }}
  template:
    spec:
      {{- if .Values.affinity }}
      affinity:
        {{- toYaml .Values.affinity | nindent 8 }}
      {{- else }}
      affinity:
        podAntiAffinity:
          topologyKey: kubernetes.io/hostname
      {{- end }}
      containers:
        - name: {{ .Chart.Name }}
          env:
            {{- if .Values.redis.external.enabled }}
            - name: REDIS_HOST
              value: {{ .Values.redis.external.host | quote }}
            {{- else }}
            - name: REDIS_HOST
              value: "{{ .Release.Name }}-redis-master"
            {{- end }}
          volumeMounts:
            - name: data
              mountPath: /data
"""


@pytest.fixture
def parser():
    return StructuralYAMLParser()


def _blocks_of(container, group_index):
    return [b for b in container.blocks if b.parent_index == group_index]


def _joined(container):
    return "\n".join(b.data for b in container.blocks)


class TestHelmTemplate:

    def test_every_tag_survives_verbatim(self, parser):
        result = parser.parse_text(HELM_DEPLOYMENT, "deployment.yaml", TemplateDialect.GO)
        joined = _joined(result.container)
        for tag in TAG.findall(HELM_DEPLOYMENT):
            assert tag in joined
        # Every source line is present exactly once across blocks (header
        # comments aside), i.e. nothing is dropped or duplicated.
        body = "\n".join(
            line for line in joined.split("\n") if not line.startswith("# ")
        )
        assert body == HELM_DEPLOYMENT.rstrip("\n")

    def test_root_group_and_formats(self, parser):
        result = parser.parse_text(HELM_DEPLOYMENT, "deployment.yaml", TemplateDialect.GO)
        root = result.container.block_groups[0]
        assert root.sub_type == GroupSubType.RECORD
        assert root.name == "deployment.yaml"
        assert root.format == DataFormat.YAML
        assert "go-templated" in root.data["summary"]
        assert result.document_count == 1
        assert all(b.type == BlockType.TEXT and b.format == DataFormat.YAML for b in result.container.blocks)

    def test_small_file_is_one_block_with_line_number(self, parser):
        result = parser.parse_text(HELM_DEPLOYMENT, "deployment.yaml", TemplateDialect.GO)
        assert len(result.container.blocks) == 1
        block = result.container.blocks[0]
        assert block.citation_metadata.line_number == 3  # first content line
        # A top-level block names no section: never the record name, which a copy with the same bytes would share.
        assert block.citation_metadata.section_title is None

    def test_large_file_splits_by_structure_and_keeps_scope_context(self, parser):
        # Pad env so the container item exceeds MAX_BLOCK_LINES and gets split.
        padding = "".join(
            f"            - name: VAR_{i}\n              value: \"{i}\"\n" for i in range(MAX_BLOCK_LINES)
        )
        text = HELM_DEPLOYMENT.replace("          volumeMounts:", padding + "          volumeMounts:")
        result = parser.parse_text(text, "deployment.yaml", TemplateDialect.GO)
        container = result.container

        names = [g.name for g in container.block_groups]
        assert "spec" in names
        assert "spec.template.spec.containers[0]" in names
        assert "spec.template.spec.containers[0].env" in names

        env_group = next(g for g in container.block_groups if g.name == "spec.template.spec.containers[0].env")
        env_blocks = _blocks_of(container, env_group.index)
        assert len(env_blocks) >= 2
        assert all(b.data.startswith("# spec.template.spec.containers[0].env") for b in env_blocks)
        assert all(b.data.count("\n") + 1 <= MAX_BLOCK_LINES + 1 for b in env_blocks)

        # The if/else/end around REDIS_HOST is short, so it stays in one block
        # with both branches and their conditions.
        redis = next(b for b in env_blocks if "REDIS_HOST" in b.data)
        assert "{{- if .Values.redis.external.enabled }}" in redis.data
        assert "{{- else }}" in redis.data
        assert redis.data.count("REDIS_HOST") == 2

    def test_block_inside_open_scope_is_labelled(self, parser):
        body = "".join(f"  key_{i}: {i}\n" for i in range(MAX_BLOCK_LINES))
        text = (
            "{{- if .Values.enabled }}\n"
            "spec:\n" + body +
            "{{- else }}\n"
            "spec:\n" + body +
            "{{- end }}\n"
        )
        result = parser.parse_text(text, "big.yaml", TemplateDialect.GO)
        heads = [b.data.split("\n")[0] for b in result.container.blocks]
        assert any("scope: if .Values.enabled" in h for h in heads)
        assert any("scope: else (after: if .Values.enabled)" in h for h in heads)

    def test_multi_document_groups_named_by_kind_and_name(self, parser):
        text = (
            "{{- if .Values.kafka.enabled }}\n"
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: {{ include \"app.fullname\" . }}-kafka\n"
            "---\n"
            "apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: {{ include \"app.fullname\" . }}-kafka\n"
            "{{- end }}\n"
        )
        result = parser.parse_text(text, "kafka.yaml", TemplateDialect.GO)
        assert result.document_count == 2
        groups = result.container.block_groups
        assert groups[1].name == 'Service {{ include "app.fullname" . }}-kafka'
        assert groups[2].name == 'StatefulSet {{ include "app.fullname" . }}-kafka'
        assert groups[1].type == GroupType.KEY_VALUE_AREA
        # The scope opened before the first document still labels the second.
        second = _blocks_of(result.container, groups[2].index)[0]
        assert "scope: if .Values.kafka.enabled" in second.data.split("\n")[0]

    def test_helpers_tpl_defines_chunk_per_definition(self, parser):
        text = (
            '{{/*\nExpand the name.\n*/}}\n'
            '{{- define "app.name" -}}\n'
            '{{- default .Chart.Name .Values.nameOverride | trunc 63 }}\n'
            '{{- end }}\n\n'
            '{{- define "app.labels" -}}\n'
            'helm.sh/chart: {{ include "app.chart" . }}\n'
            '{{- end }}\n'
        )
        result = parser.parse_text(text, "_helpers.tpl", TemplateDialect.GO)
        joined = _joined(result.container)
        assert 'define "app.name"' in joined
        assert 'define "app.labels"' in joined
        assert "helm.sh/chart" in joined


class TestScopeContextIsBounded:

    def test_scopes_past_the_limit_are_not_named_but_still_pair_up(self, parser) -> None:
        depth = MAX_NAMED_SCOPES + 5
        text = "\n".join(
            [f"{{{{ if .v{i} }}}}" for i in range(depth)]
            + ["{{ else }}", "inner: 1"]
            + ["{{ end }}"] * 5
            + ["{{ else }}", "outer: 1"]
            + ["{{ end }}"] * MAX_NAMED_SCOPES
            + ["after: 1"]
        )
        lines = parser._analyze(text, DIALECTS[TemplateDialect.GO])
        by_path = {line.path: line for line in lines if line.kind == "content"}

        names = [f"if .v{i}" for i in range(MAX_NAMED_SCOPES)]
        assert [label for label, _ in by_path["inner"].scopes] == names
        assert [label for label, _ in by_path["outer"].scopes] == [*names[:-1], f"else (after: {names[-1]})"]
        assert by_path["after"].scopes == ()

        closers = [i for i, line in enumerate(lines) if line.control and line.control.role == "close"]
        assert [lines[i].match for i in range(depth)] == closers[::-1]

    def test_lines_share_their_scopes_when_none_is_closed(self, parser) -> None:
        lines = parser._analyze("{{ if .a }}\nk: v\n" * 1_000, DIALECTS[TemplateDialect.GO])
        assert max(len(line.scopes) for line in lines) == MAX_NAMED_SCOPES
        assert len({id(line.scopes) for line in lines}) == MAX_NAMED_SCOPES + 1

    @pytest.mark.parametrize("branch", ["else", "else if " + "b" * 300], ids=["else", "else-if"])
    def test_a_branch_label_is_no_longer_than_the_limit(self, parser, branch: str) -> None:
        text = f"{{{{ if {'a' * 300} }}}}\nx: 1\n{{{{ {branch} }}}}\ny: 1\n{{{{ end }}}}\n"
        lines = parser._analyze(text, DIALECTS[TemplateDialect.GO])
        (label, _), = next(line for line in lines if line.path == "y").scopes
        assert label.startswith(branch[:20]) and len(label) == MAX_SCOPE_LABEL_CHARS

    def test_a_long_condition_is_shortened_in_the_header_only(self, parser) -> None:
        condition = "if " + "a" * (2 * MAX_SCOPE_LABEL_CHARS)
        body = "".join(f"key_{i}: {i}\n" for i in range(MAX_BLOCK_LINES))
        result = parser.parse_text(f"{{{{ {condition} }}}}\n{body}", "long.yaml", TemplateDialect.GO)
        blocks = [b.data for b in result.container.blocks]
        assert f"{{{{ {condition} }}}}" in blocks[0]
        assert blocks[1].split("\n")[0] == f"# scope: {condition[:MAX_SCOPE_LABEL_CHARS - 3]}..."

    def test_open_scopes_are_not_copied_into_every_document(self, parser) -> None:
        opener = "{{ if " + "a" * MAX_SCOPE_LABEL_CHARS + " }}\n"
        text = opener * MAX_NAMED_SCOPES + "\n---\n".join(["a"] * 5_000)
        blocks = [b.data for b in parser.parse_text(text, "open.yaml", TemplateDialect.GO).container.blocks]
        assert len(blocks) == 5_000
        assert sum(map(len, blocks)) < 3 * len(text)
        # The scopes are named while the allowance lasts; after that a block is its source alone.
        assert blocks[1].startswith("# scope: if aaa")
        assert blocks[-1] == "a"

    def test_a_small_file_names_its_scope_in_every_document(self, parser) -> None:
        text = "{{ if .Values.enabled }}\n" + "\n---\n".join(["a: 1"] * 100) + "\n{{ end }}\n"
        blocks = [b.data for b in parser.parse_text(text, "small.yaml", TemplateDialect.GO).container.blocks]
        assert len(blocks) == 100
        assert all(b.startswith("# scope: if .Values.enabled\n") for b in blocks[1:])


class TestPathIsBounded:

    def test_lines_are_given_the_path_of_their_key_or_item(self, parser) -> None:
        text = "a:\n  b:\n  - c: 1\n    d: 2\n\n  - e\n  f: 3\n- - g\n  - h: 4\n---\ni: 5"
        paths = [line.path for line in parser._analyze(text, None)]
        assert paths == [
            "a", "a.b", "a.b[0]", "a.b[0].d", "a.b[0].d", "a.b[1]", "a.f", "a[0][0]", "a[0][1]", "", "i",
        ]

    def test_keys_past_the_limit_take_the_path_of_the_last_named_one(self, parser) -> None:
        depth = MAX_PATH_SEGMENTS + 5
        text = "\n".join([" " * i + f"k{i}:" for i in range(depth)] + ["", " after: 1"])
        lines = parser._analyze(text, None)
        deepest = ".".join(f"k{i}" for i in range(MAX_PATH_SEGMENTS))
        assert [line.path for line in lines[MAX_PATH_SEGMENTS - 1:]] == [deepest] * 7 + ["k0.after"]

    def test_a_long_key_is_shortened_in_the_path_only(self, parser) -> None:
        key = "k" * (2 * MAX_PATH_SEGMENT_CHARS)
        body = "".join(f"    key_{i}: {i}\n" for i in range(MAX_BLOCK_LINES))
        container = parser.parse_text(f"top:\n  {key}:\n{body}", "long.yaml", None).container
        path = f"top.{key[:MAX_PATH_SEGMENT_CHARS - 3]}..."
        assert container.block_groups[-1].name == path
        assert container.blocks[-1].data.split("\n")[0] == f"# {path}"
        assert f"  {key}:" in _joined(container).split("\n")

    @pytest.mark.parametrize(
        "text",
        [
            "a:\n  " + "k" * 20_000 + ":\n" + "\n" * 10_000,
            "a:\n  " + "k" * 20_000 + ":\n" + "    x: 1\n" * 5_000,
            "- " * 2_000 + "x\n" + "\n" * 10_000,
            "".join(" " * n + "k" * 200 + ":\n" for n in range(32)) + (" " * 32 + "x: 1\n") * 10_000,
        ],
        ids=["blank-lines-under-a-long-key", "keys-under-a-long-key", "list-markers", "keys-under-many-keys"],
    )
    def test_lines_share_a_long_path(self, parser, text: str) -> None:
        tracemalloc.start()
        try:
            parser.parse_text(text, "paths.yaml", None)
            assert tracemalloc.get_traced_memory()[1] < 32 * 1024 * 1024
        finally:
            tracemalloc.stop()


class TestTagsThatSpanLines:

    def test_unclosed_opener_does_not_rescan_the_joined_lines(self, parser) -> None:
        spec, body = DIALECTS[TemplateDialect.GO], "a: 1\n" * 40_000

        def cost(text: str) -> float:
            start = time.thread_time()
            units = parser._split_units(text, spec)
            spent = time.thread_time() - start
            assert "\n".join(unit for _, unit in units) == text
            return spent

        control = min(cost(body) for _ in range(3))
        # A pass over all the joined lines for every new one would take hundreds of times as long.
        assert min(cost("{{\n" + body) for _ in range(3)) < 20 * control

    @pytest.mark.parametrize(("dialect", "text", "expected"), [
        (
            TemplateDialect.GO,
            "a: }}\n{{ b\n}}\nc: 1",
            [(1, "a: }}"), (2, "{{ b\n}}"), (4, "c: 1")],
        ),
        (
            TemplateDialect.JINJA,
            "{#\n{{ a\n#}\n}}\nb: 1",
            [(1, "{#\n{{ a\n#}\n}}"), (5, "b: 1")],
        ),
        (TemplateDialect.GO, "a: 1\n{{ b\n\nc: 1\n", [(1, "a: 1"), (2, "{{ b\n\nc: 1\n")]),
        (None, "{{ a\nb: 1", [(1, "{{ a"), (2, "b: 1")]),
    ], ids=["stray-closer-before", "every-pair-must-close", "never-closed", "no-dialect"])
    def test_lines_are_joined_until_every_tag_is_closed(self, parser, dialect, text, expected) -> None:
        spec = DIALECTS[dialect] if dialect else None
        assert parser._split_units(text, spec) == expected


class TestOtherDialectsAndPlainFallback:

    def test_jinja_scopes(self, parser):
        text = "{% if enabled %}\nname: {{ app }}\n{% else %}\nname: none\n{% endif %}\n"
        result = parser.parse_text(text, "play.yml", TemplateDialect.JINJA)
        assert "{% else %}" in _joined(result.container)

    def test_plain_broken_yaml_is_still_chunked(self, parser):
        text = "a:\n\tb: 1\nfiles: *.js\ndesc: Note: see docs\n"
        result = parser.parse_text(text, "broken.yaml", None)
        container = result.container
        assert "chunked by structure" in container.block_groups[0].data["summary"]
        assert _joined(container) == text.rstrip("\n")

    def test_block_scalar_body_is_not_parsed_for_structure(self, parser):
        text = "script: |\n  {{ not_a_tag }}\n  - not: a-key\nnext: 1\n"
        result = parser.parse_text(text, "ci.yaml", TemplateDialect.GO)
        assert len(result.container.blocks) == 1
        assert result.container.blocks[0].data == text.rstrip("\n")
