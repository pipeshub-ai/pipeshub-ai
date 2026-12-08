"""Vector points as the indexer builds them, for tests that size a flush or a buffer.

The metadata comes from the indexer's own document builders (``_process_text_blocks``, ``_build_code_documents``,
``code_residue_documents``), the payload from production ``vector_point_payload`` under a bound membership context, the
stamps from the point-precision constants: a field the indexer adds is in these points too.
"""

from __future__ import annotations

import itertools
import uuid
from typing import TYPE_CHECKING, Any

import numpy as np

from app.services.vector_db.models import SparseVector, VectorPoint

if TYPE_CHECKING:
    import random
    from collections.abc import Iterator

TEXTS = {
    "ascii": "Quarterly maintenance of pump P-204 found bearing wear above the 0.15 mm limit; see work order 77213. ",
    "accented": "Résumé détaillé: l'équipe a livré la mise à jour à Zürich où le coût s'élève à 12 €. ",
    "cjk": "设备检修记录显示轴承磨损超过限值，需要在下一次停机时更换并重新校准。",
    "emoji": "status \U0001f6a8\U0001f527 ok \U0001f44d\U0001f3fd done \U0001f600 ",
    "ctrl": "col1\tcol2\r\n\"quoted\" \\\\server\\share \x01\x02\x1f\x7f </script> ",
    "cyr": "Отчёт о техническом обслуживании насоса за третий квартал года. ",
    "u2028": "a b c d e​f ",
}
MEMBERSHIPS = ("none", "small", "scope", "large")


def uid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def oid(rng: random.Random) -> str:
    return f"{rng.getrandbits(96):024x}"


def make_text(rng: random.Random, kind: str, nchars: int) -> str:
    if kind == "mixed":
        parts: list[str] = []
        while sum(map(len, parts)) < nchars:
            parts.append(TEXTS[rng.choice(list(TEXTS))])
        return "".join(parts)[:nchars]
    unit = TEXTS[kind]
    return (unit * (nchars // len(unit) + 1))[:nchars]


def sparse_vector(rng: random.Random, nnz: int) -> SparseVector | None:
    if nnz == 0:
        return None
    return SparseVector(indices=sorted(rng.sample(range(1, 2**31 - 1), nnz)), values=[rng.uniform(0.2, 4.0) for _ in range(nnz)])


def dense_row(rng: random.Random, dims: int) -> np.ndarray:
    v = np.random.default_rng(rng.getrandbits(64)).standard_normal(dims)  # numpy: a Python draw per element took most of a 3072-d build
    return (v / np.linalg.norm(v)).astype(np.float32)


def _documents(rng: random.Random, vrid: str, org: str, text: str, shape: str) -> list[Any]:
    """The documents the indexer's builders make for one block of ``text`` (a code block for the code shape)."""
    from app.models.blocks import Block, BlockType, DataFormat
    from app.modules.transformers import vectorstore as vs

    block = Block(id=uid(rng), index=rng.randint(0, 5000), type=BlockType.TEXT, format=DataFormat.TXT, data=text)
    docs = vs._process_text_blocks([block], vrid, org)
    if shape == "block":  # the unit of a whole block: the builder's metadata around the full text
        return [type(d)(page_content=text, metadata={**d.metadata, "isBlock": True}) for d in docs[:1]]
    return docs


def _membership(rng: random.Random, membership: str) -> tuple[list[str], list[str], list[str], Any]:
    """One record's membership, bound once for all of its points: the id strings are shared, as in the indexer."""
    from app.services.permissions.scope_fields import ScopeFields

    n_conn, n_group, n_root, n_path, n_acl = {
        "none": (0, 0, 0, None, None),
        "small": (rng.randint(1, 2), rng.randint(1, 6), rng.randint(1, 3), None, None),
        "scope": (2, 4, 2, rng.randint(1, 8), rng.randint(1, 30)),
        "large": (3, 200, 40, 12, 300),
        "huge": (5, 3000, 400, 20, 5000),
    }[membership]
    scope = None
    if n_path is not None:
        base = ScopeFields.stale()
        stamps = list(type(base.stamp))
        scope = type(base)(**{**base.__dict__, "stamp": rng.choice(stamps), "path_ids": tuple(uid(rng) for _ in range(n_path)),
                              "acl_scope": tuple(uid(rng) for _ in range(n_acl)), "version": rng.randint(1, 9),
                              "generation": rng.choice([-1, 0, rng.randint(1, 2**31 - 1)])})
    return [oid(rng) for _ in range(n_conn)], [uid(rng) for _ in range(n_group)], [uid(rng) for _ in range(n_root)], scope


def _payload(rng: random.Random, metadata: dict[str, Any], text: str, ctx: tuple[list[str], list[str], list[str], Any]) -> dict[str, Any]:
    from app.modules.indexing.embed_resume import POINT_KEY, POINT_PRECISION, POINT_REV
    from app.services.vector_db import membership as mb
    from app.services.vector_db.collection_epoch import POINT_EPOCH

    stamped = {**metadata, POINT_KEY: f"{rng.getrandbits(64):016x}", POINT_REV: f"{rng.getrandbits(48):012x}"}  # the attempt's stamp
    if rng.random() < 0.5:  # the precision stamp the writer adds to every point of a batch
        stamped[POINT_PRECISION] = "fp32"
        stamped[POINT_EPOCH] = f"{rng.getrandbits(40)}"
    tok = mb.set_membership_context(*ctx)
    try:
        return mb.vector_point_payload(stamped, text)
    finally:
        mb.reset_membership_context(tok)


def make_points(
    rng: random.Random, n: int, dims: int, *, shape: str = "sentence", text_kind: str = "ascii", membership: str = "small",
    org: str | None = None, nnz: int | None = None, many_keys: int = 0,
) -> list[VectorPoint]:
    """``n`` points of one record. ``shape``: ``sentence`` (about 300 characters of text, 30 non-zeros), ``block`` (about 3,000,
    120-220 non-zeros) or ``empty`` (no text, no sparse vector). ``many_keys`` adds that many short metadata keys."""
    org = org or oid(rng)
    vrid = uid(rng)
    ctx = _membership(rng, membership)
    chars, default_nnz = {"sentence": (300, 30), "block": (3000, None), "empty": (0, 0)}[shape]
    points: list[VectorPoint] = []
    while len(points) < n:
        text = make_text(rng, text_kind, chars) if chars else ""
        if shape == "empty":
            metadata = {"virtualRecordId": vrid, "blockId": uid(rng), "orgId": org, "isBlock": False, "isBlockGroup": False}
            docs: list[tuple[dict[str, Any], str]] = [(metadata, "")]
        else:
            docs = [(d.metadata, d.page_content) for d in _documents(rng, vrid, org, text, shape)]
        for base, page in docs:
            metadata = base
            if many_keys:
                metadata = {**base, **{f"k{i}": "v" for i in range(many_keys)}}
            count = nnz if nnz is not None else (default_nnz if default_nnz is not None else rng.randint(120, 220))
            points.append(
                VectorPoint(
                    id=uid(rng), dense_vector=dense_row(rng, dims), sparse_vector=sparse_vector(rng, count),
                    payload=_payload(rng, metadata, page, ctx),
                )
            )
    return points[:n]


def respread(rng: random.Random, points: list[VectorPoint], n: int, dims: int) -> list[VectorPoint]:
    """``n`` points cycling through the payloads and sparse vectors of ``points``, each with an id and a ``dims`` dense row of its
    own: a wider batch, or another dimension, without running the document builders again. The payloads are shared, so a test
    that measures memory builds its points with ``make_points``."""
    return [
        VectorPoint(id=uid(rng), dense_vector=dense_row(rng, dims), sparse_vector=p.sparse_vector, payload=p.payload)
        for p in itertools.islice(itertools.cycle(points), n)
    ]


def guard_metadata_types(points: list[VectorPoint]) -> Iterator[str]:
    """What a point's payload may hold for the gRPC payload factor to bound it: metadata values are ``str``, ``bool``, ``int`` or
    ``list[str]`` (at most 16 numeric scalars a point), and the five membership arrays are lists of ``str``. Yields each breach."""
    from app.modules.transformers.vector_budget import ID_ARRAY_KEYS

    for p in points:
        metadata = p.payload.get("metadata", {})
        numeric = 0
        for key, value in metadata.items():
            if isinstance(value, bool) or isinstance(value, str):
                continue
            if isinstance(value, int):
                numeric += 1
            elif isinstance(value, list) and all(isinstance(x, str) for x in value):
                continue
            else:
                yield f"metadata[{key!r}] is {type(value).__name__}"
        if numeric > 16:
            yield f"{numeric} numeric scalars in metadata"
        for key in ID_ARRAY_KEYS:
            value = p.payload.get(key)
            if value is not None and not (type(value) is list and all(isinstance(x, str) for x in value)):
                yield f"{key} is not a list of str"


# --- adversarial shapes: each takes the points of one record and changes them in place --------------------------------


def numeric_metadata(rng: random.Random, points: list[VectorPoint], n: int = 16) -> list[VectorPoint]:
    """``n`` numeric scalars in each point's metadata (0, small, negative and 2**62 values)."""
    for p in points:
        for i in range(n):
            p.payload["metadata"][f"n{i}"] = rng.choice([0, 1, -1, 7, 2**62])
    return points


def add_keys(points: list[VectorPoint], n: int) -> list[VectorPoint]:
    for p in points:
        p.payload["metadata"].update({f"k{i}": "v" for i in range(n)})
    return points


def wide_sparse(rng: random.Random, points: list[VectorPoint], low: int) -> list[VectorPoint]:
    """Sparse indices drawn from ``low`` upwards: near 2**32 every index needs 10 digits and 5 varint bytes."""
    for p in points:
        if p.sparse_vector is not None:
            k = len(p.sparse_vector.indices)
            p.sparse_vector = SparseVector(indices=sorted(rng.sample(range(low, low + 10 * k + 10), k)), values=[rng.uniform(0.2, 4.0) for _ in range(k)])
    return points


def with_membership(rng: random.Random, points: list[VectorPoint], total: int) -> list[VectorPoint]:
    """Replace the five membership arrays with ``total`` ids (the strings shared, a list per point, as the builder does)."""
    from app.modules.transformers.vector_budget import ID_ARRAY_KEYS

    share = [total // 5] * 5
    share[0] += total - sum(share)
    ids = {k: [uid(rng) for _ in range(n)] for k, n in zip(ID_ARRAY_KEYS, share, strict=True)}
    for p in points:
        for k in ID_ARRAY_KEYS:
            p.payload[k] = list(ids[k])
    return points
