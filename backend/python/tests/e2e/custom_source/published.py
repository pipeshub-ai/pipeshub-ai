"""The published description of the push API, read from the OpenAPI file: the stand-in refuses what it does not allow, and
every answer, the stand-in's and a running PipesHub's, is held against it. So client, stand-in and description cannot drift.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jsonschema.exceptions import ValidationError

SPEC = Path(__file__).parents[5] / "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml"
ROOT = "/connectors/{connectorId}/ingest"
# One entry of each batch, and the list it stands in
ENTRIES = {"/items": ("items", "IngestItem"), "/containers": ("containers", "IngestContainer"), "/groups": ("groups", "IngestGroup"),
           "/items/access": ("items", "IngestItemAccess"), "/access/changes": ("changes", "IngestAccessChange"),
           "/delete": ("deletes", "IngestDelete"), "/uploads": ("uploads", "IngestUpload")}
TRY_AGAIN = (500, 502, 504)  # no body is promised for these

Json = dict[str, Any]


class Drift(AssertionError):
    """An answer is not what the description says."""


class Published:
    def __init__(self, path: Path = SPEC) -> None:
        whole = yaml.load(path.read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        self.paths: Json = {p.removeprefix(ROOT): v for p, v in whole["paths"].items() if p == ROOT or p.startswith((ROOT + "/", ROOT + "-admin/"))}
        if not self.paths:
            raise ValueError(f"{path} does not describe the push API; name the file that does with --spec")
        self.components: Json = whole["components"]
        self.limits: dict[str, int] = whole["x-ingest-limits"]
        self.codes: Json = whole["x-ingest-codes"]
        self.file_types: list[str] = whole["x-ingest-file-types"]
        used = _reachable(self.components["schemas"], self.paths, {k: v for k, v in self.components["responses"].items() if k.startswith("Ingest")})
        self._schemas = {f"{side}:{name}": _plain(self.components["schemas"][name], side) for name in used for side in ("ask", "answer")}

    def errors(self, schema: Json, value: object, side: str) -> list[tuple[str, str, str]]:
        """Every (path, message, rule) that `value` breaks."""
        checker = Draft202012Validator({**_plain(schema, side), "$defs": self._schemas})
        return [found for error in checker.iter_errors(value) for found in _named(best_match([error]) or error)]

    # Requests

    def envelope(self, path: str, method: str = "post") -> Json:
        """The request's schema without its entries: those are checked one by one, so that one bad entry blocks no other."""
        name = self.paths[path][method]["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
        schema = self.components["schemas"][name]
        if path not in ENTRIES:
            return schema
        listed = {k: {**v, "items": {}} for k, v in schema["properties"].items()}
        return {**schema, "properties": listed}

    def entry_errors(self, path: str, entry: object) -> list[tuple[str, str, str]]:
        return self.errors({"$ref": f"#/components/schemas/{ENTRIES[path][1]}"}, entry, "ask")

    # Answers

    def check(self, method: str, path: str, status: int, answer: object) -> None:
        """`path` is what follows `/ingest`. Unknown fields and values count too: they belong in the description first."""
        if status in TRY_AGAIN:
            return
        path = path.split("?")[0]
        route = self.paths.get(path, {}).get(method.lower())
        if route is None:
            if status == 404:  # a route that is not described can only not be there
                return
            raise Drift(f"{method} {path} is not described, and answered {status}")
        response = route["responses"].get(str(status))
        if response is None:
            raise Drift(f"{method} {path} answered {status}, which is not described")
        if "$ref" in response:
            response = self.components["responses"][response["$ref"].rsplit("/", 1)[1]]
        wrong = self.errors(response["content"]["application/json"]["schema"], answer, "answer")
        wrong += [("", w, "code") for w in self._codes(status, answer)]
        if wrong:
            raise Drift(f"{method} {path} answered {status} {json.dumps(answer)[:1500]}: {wrong[:5]}")

    def _codes(self, status: int, answer: Any) -> Iterator[str]:  # noqa: ANN401
        """What the schemas leave to the text: a code's status, whether waiting helps, and when `error` is there."""
        reason = (answer.get("error") or {}).get("reasonCode")
        if reason and self.codes["request"].get(reason, {}).get("status") != status:
            yield f"{reason} with status {status}"
        results = answer.get("results") or []
        if "failed" in answer and answer["failed"] != sum("error" in r for r in results):
            yield "`failed` is not the number of results with an error"
        for result in results:
            error = result.get("error")
            if error is None:
                if {"stale", "conflict"} & {result.get(k) for k in ("content", "access", "result")}:
                    yield f"{result} was not saved as asked and has no error"
                continue
            known = self.codes["entry"].get(error["code"])
            if known is None or known["retryable"] != error["retryable"]:
                yield f"{error['code']} with retryable {error['retryable']}"
            if error["retryable"] and "retryAfterSeconds" not in error:
                yield f"{error['code']} without retryAfterSeconds"


def _reachable(schemas: Json, *start: object) -> set[str]:
    found: set[str] = set()
    waiting = [json.dumps(s) for s in start]
    while waiting:
        for name in set(re.findall(r'"#/components/schemas/([^"]+)"', waiting.pop())) - found:
            found.add(name)
            waiting.append(json.dumps(schemas[name]))
    return found


def _plain(schema: Any, side: str) -> Any:  # noqa: ANN401
    """An OpenAPI 3.0 schema as JSON Schema. In an answer the open lists of values and fields are taken as complete."""
    if isinstance(schema, list):
        return [_plain(s, side) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        return {"$ref": f"#/$defs/{side}:{schema['$ref'].rsplit('/', 1)[1]}"}
    if "discriminator" in schema and "oneOf" in schema:  # so that an error names the field and not "none of these"
        name, kinds = schema["discriminator"]["propertyName"], schema["discriminator"]["mapping"]
        return {"type": "object", "required": [name], "properties": {name: {"enum": list(kinds)}}, "allOf": [
            {"if": {"required": [name], "properties": {name: {"const": kind}}}, "then": _plain({"$ref": ref}, side)} for kind, ref in kinds.items()]}
    made: Json = {}
    for key, value in schema.items():
        if key == "properties":
            made[key] = {k: _plain(v, side) for k, v in value.items()}
        elif key in ("items", "additionalProperties", "allOf", "anyOf", "oneOf"):
            made[key] = _plain(value, side)
        elif key not in ("example", "examples", "description", "nullable", "discriminator", "x-extensible-enum", "format", "default"):
            made[key] = value
    if side == "answer":
        if "x-extensible-enum" in schema:
            made["enum"] = schema["x-extensible-enum"]
        if "properties" in schema:
            made.setdefault("additionalProperties", False)
    if schema.get("nullable"):
        return {"anyOf": [{"type": "null"}, made]}
    return made


def _named(error: ValidationError) -> Iterator[tuple[str, str, str]]:
    """Names the field itself where the rule speaks of the object around it."""
    at = [str(p) for p in error.absolute_path]
    if error.validator == "additionalProperties" and isinstance(error.validator_value, bool):
        for extra in sorted(set(error.instance) - set(error.schema.get("properties", ()))):
            yield ".".join([*at, extra]), "Unknown field", "additionalProperties"
    elif error.validator == "required":
        missing = next(m for m in error.validator_value if error.message.startswith(repr(m)))
        yield ".".join([*at, missing]), "Required", "required"
    else:
        yield ".".join(at), error.message[:300], str(error.validator)
