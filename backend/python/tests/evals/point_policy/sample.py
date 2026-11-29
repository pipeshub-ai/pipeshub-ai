"""Records the eval indexes: real ones from a directory of exported JSON, or a small synthetic set.

A file holds one record. Either the stored-record document BlobStorage keeps (``record_{vrid}.json``, with
``block_containers`` and ``virtual_record_id``), as ``export_sample.py`` writes it, or a bare
``BlocksContainer`` (``{"blocks": [...], "block_groups": [...]}``), named ``<virtual record id>.json``.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockType,
    DataFormat,
    GroupType,
)

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True)
class SampleRecord:
    virtual_record_id: str
    blocks: BlocksContainer


def load_record(path: Path) -> SampleRecord:
    raw = json.loads(path.read_text(encoding="utf-8"))
    containers = raw.get("block_containers") if isinstance(raw, dict) and "block_containers" in raw else raw
    vrid = (raw.get("virtual_record_id") or raw.get("virtualRecordId") or path.stem) if isinstance(raw, dict) else path.stem
    return SampleRecord(str(vrid), BlocksContainer.model_validate(containers or {}))


def load_records(directory: Path, max_records: int, seed: int) -> tuple[list[SampleRecord], list[str]]:
    """At most ``max_records`` records from ``directory`` (a seeded sample when there are more), and the files
    that could not be read."""
    files = sorted(directory.glob("*.json"))
    if len(files) > max_records:
        files = sorted(random.Random(seed).sample(files, max_records))
    records, unreadable = [], []
    for path in files:
        try:
            records.append(load_record(path))
        except (OSError, ValueError) as e:
            unreadable.append(f"{path.name}: {type(e).__name__}")
    return records, unreadable


_TOPICS = [
    ("invoice", "billing", "payment terms", "late fee"), ("onboarding", "laptop", "badge", "orientation"),
    ("incident", "outage", "postmortem", "pager"), ("travel", "per diem", "receipt", "airfare"),
    ("security", "password", "phishing", "token"), ("hiring", "interview", "offer", "referral"),
    ("release", "changelog", "rollback", "canary"), ("vendor", "contract", "renewal", "procurement"),
]
_NAMES = ["Avery", "Blake", "Casey", "Devon", "Emery", "Finley", "Harper", "Jordan", "Kendall", "Logan", "Morgan",
          "Parker", "Quinn", "Reese", "Rowan", "Sawyer", "Skyler", "Taylor"]
_CITIES = ["Lisbon", "Osaka", "Denver", "Nairobi", "Oslo", "Lima", "Hanoi", "Perth", "Quito", "Riga", "Turin"]


def _sentence(rng: random.Random, topic: tuple[str, ...], i: int) -> str:
    a, b, c, d = topic
    who, city = rng.choice(_NAMES), rng.choice(_CITIES)
    n = rng.randint(2, 990)
    forms = [
        f"The {a} team in {city} reviewed {n} {b} requests submitted by {who} during week {i}.",
        f"{who} confirmed that the {c} policy now applies to every {a} filed after day {n}.",
        f"A {d} of {n} dollars is added when the {b} form from {city} arrives late.",
        f"Before the {c} review, {who} asked the {city} office to archive {n} old {a} records.",
        f"The {d} rule was changed after {who} reported {n} duplicate {b} entries in {city}.",
    ]
    return rng.choice(forms)


def synthetic_records(count: int, seed: int) -> list[SampleRecord]:
    """``count`` records with short and long text blocks and one key-value table each, for the smoke run."""
    rng = random.Random(seed)
    records = []
    for r in range(count):
        topic = _TOPICS[r % len(_TOPICS)]
        blocks: list[Block] = []
        for b in range(4):
            # Two blocks over EMBED_SENTENCE_MIN_WORDS (100) words, so policy A writes sentence points for them.
            sentences = [_sentence(rng, topic, b * 10 + s) for s in range(9 if b % 2 == 0 else 3)]
            blocks.append(Block(id=f"r{r}-t{b}", index=len(blocks), type=BlockType.TEXT, format=DataFormat.TXT,
                                data=" ".join(sentences)))
        first_row = len(blocks)
        for row in range(12):
            cells = {"Name": f"{rng.choice(_NAMES)} {r}-{row}", "City": rng.choice(_CITIES),
                     "Code": f"{topic[0][:3].upper()}-{r:03d}-{row:02d}", "Amount": str(rng.randint(100, 9999))}
            text = ", ".join(f"{k}: {v}" for k, v in cells.items())
            blocks.append(Block(id=f"r{r}-row{row}", index=len(blocks), type=BlockType.TABLE_ROW,
                                format=DataFormat.JSON, parent_index=0,
                                data={"row_natural_language_text": text, "row_number": row + 1}))
        group = BlockGroup(id=f"r{r}-table", index=0, type=GroupType.TABLE,
                           data={"table_summary": f"Ledger of {topic[0]} entries by name, city, code and amount."},
                           children=BlockGroupChildren.from_indices(block_indices=list(range(first_row, len(blocks)))))
        records.append(SampleRecord(f"synthetic-{r:04d}", BlocksContainer(blocks=blocks, block_groups=[group])))
    return records
