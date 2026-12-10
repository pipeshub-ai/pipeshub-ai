import re
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

NOT_APPLICABLE = "not applicable to this record"
# A step the org's AI mode turned off ends with this reason: ``ai_mode[<steps>]: <words>``. The bracket names the
# steps (``IndexingPolicy`` fields) so a later re-run of skipped steps can find them; the words are for people.
_AI_MODE_REASON = re.compile(r"^ai_mode\[([a-z_]+(?:,[a-z_]+)*)\]: ")
_LABELS = {
    "classify": "Classification",
    "image_description": "Image descriptions",
    "knowledge": "Model matching of taxonomy names",
    "ner": "Named-entity extraction",
    "relations": "Relation extraction",
    "table_llm": "Table summaries by the model",
}


def ai_mode_reason(steps: Iterable[str]) -> str:
    names = sorted(set(steps))
    labels = [_LABELS.get(name, name) for name in names]
    words = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    verb = "is" if len(labels) == 1 else "are"
    return f"ai_mode[{','.join(names)}]: {words} {verb} off in this workspace's AI mode."


def parse_ai_mode_reason(reason: str | None) -> tuple[str, ...] | None:
    """The steps an ``ai_mode`` reason names; None for any other reason."""
    match = _AI_MODE_REASON.match(reason or "")
    return tuple(match.group(1).split(",")) if match else None


class PipelinePolicy(BaseModel):
    """Per-organization switches for optional stages."""

    model_config = ConfigDict(frozen=True)

    classification: bool = True
    named_entities: bool = True
    # Stage name -> the AI-mode step it runs, for the stages the org's AI mode turns off. Such a stage ends SKIPPED
    # with the mode's reason and is never run, not even to clear what an earlier run wrote: a mode is not an admin
    # turning the feature off, so the output stays for when the mode allows the stage again.
    ai_mode_off: dict[str, str] = {}

    def skip_reason(self, stage: str) -> str:
        step = self.ai_mode_off.get(stage)
        return ai_mode_reason([step]) if step is not None else NOT_APPLICABLE

    def off_by_ai_mode(self, stage: str) -> bool:
        return stage in self.ai_mode_off


DEFAULT_POLICY = PipelinePolicy()
