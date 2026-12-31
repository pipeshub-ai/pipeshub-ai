/**
 * Confidentiality labels of turns (P2.5a, REPORT 6.5.1). Pure.
 *
 * A turn's label names the records and live items whose content reached its
 * answer, and whether that list is complete. The worker journals the run's own
 * work on `x.pipeshub.answer.finalized`; the turn's label joins it with the
 * labels of the runs the turn's model saw and of its children. Labels only
 * rise: anything unknown (no label recorded, an incomplete one) makes the join
 * unknown. Who may read a source is never stored: a viewer's own credential
 * decides it at view time, through the record authorization C-6 uses.
 */
import {
  pipeshubTurnLabelSchema,
  type PipeshubTurnLabel,
} from '../contracts/generated/ext/pipeshub';
import type { JournalEvent } from './journal';
import type { SourceStatus } from '../ports/record-access';
import { CheckedSource, sourceKey } from '../projection/citation-source';

export type TurnLabel = PipeshubTurnLabel;

/** The worker feature a run whose audience lists visible runs needs (not a session feature). */
export const TURN_LABELS_FEATURE = 'turn_labels';

/** A larger set is recorded as unknown (P3.5's bound; the label's schema). */
export const MAX_LABEL_SOURCES = 2000;

/** A larger set of memory holders is recorded as unknown (ADR-MEM-06 E4's reference cap; the label's schema). */
export const MAX_LABEL_MEMORIES = 500;

/** Foreign runs one admission checks at most, newest first; older ones stay stubs. */
export const MAX_VISIBLE_RUNS = 100;

/**
 * The most turns of others admission judges by their stored answers: one from before the newest `MAX_VISIBLE_RUNS` says
 * what those were made with too. A chat with this many passes none.
 */
export const MAX_JUDGED_RUNS = 500;

/** Child runs below this depth are not read: their part of a label is unknown. */
export const MAX_LABEL_CHILD_DEPTH = 3;

const unknown = (): TurnLabel => ({ complete: false, sources: [] });

/** A recorded label, or null when absent or malformed (never read as empty). */
export function parseTurnLabel(value: unknown): TurnLabel | null {
  const parsed = pipeshubTurnLabelSchema.safeParse(value);
  return parsed.success ? parsed.data : null;
}

/** Who could have written what reached a turn (SEC-B-05, ADR-MEM-01); absent on a label means unknown. */
export type LabelIntegrity = NonNullable<TurnLabel['integrity']>;

/**
 * The join's integrity: external when any part is, first_party only when
 * every part says so, unknown (undefined) otherwise, so a part that did not
 * say (an older worker, a stored label from before) never reads as clean.
 */
export function joinIntegrity(
  labels: ReadonlyArray<TurnLabel | null | undefined>,
): LabelIntegrity | undefined {
  if (labels.some((label) => label?.integrity === 'external'))
    return 'external';
  return labels.length > 0 &&
    labels.every((label) => label?.integrity === 'first_party')
    ? 'first_party'
    : undefined;
}

const withIntegrity = (
  label: TurnLabel,
  integrity: LabelIntegrity | undefined,
): TurnLabel => (integrity === undefined ? label : { ...label, integrity });

/**
 * The join of `labels`: the union of their sources, unknown when any is
 * unknown or null (nobody recorded it), and their integrity (`joinIntegrity`).
 * Nothing to join is empty and complete, its integrity unsaid. Sources are
 * ordered by key, so equal labels are equal documents.
 */
export function joinLabels(
  labels: ReadonlyArray<TurnLabel | null | undefined>,
): TurnLabel {
  const integrity = joinIntegrity(labels);
  const sources = new Map<string, CheckedSource>();
  const memories = new Set<string>();
  for (const label of labels) {
    if (!label?.complete) {
      return withIntegrity(unknown(), integrity);
    }
    for (const source of label.sources) sources.set(sourceKey(source), source);
    for (const memoryId of label.memories ?? []) memories.add(memoryId);
  }
  if (sources.size > MAX_LABEL_SOURCES || memories.size > MAX_LABEL_MEMORIES)
    return withIntegrity(unknown(), integrity);
  return withIntegrity(
    {
      complete: true,
      sources: [...sources.entries()]
        .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
        .map(([, source]) => source),
      ...(memories.size > 0 ? { memories: [...memories].sort() } : {}),
    },
    integrity,
  );
}

/**
 * `label` with `memoryIds` added to its memory holders (ADR-MEM-06 E4), its sources and integrity unchanged. Unknown
 * stays unknown; past the cap it becomes unknown.
 */
export function withMemories(
  label: TurnLabel | null,
  memoryIds: readonly string[],
): TurnLabel | null {
  if (label === null || memoryIds.length === 0 || !label.complete) return label;
  const memories = new Set([...(label.memories ?? []), ...memoryIds]);
  if (memories.size > MAX_LABEL_MEMORIES)
    return withIntegrity(unknown(), label.integrity);
  return { ...label, memories: [...memories].sort() };
}

/**
 * The one rule (C-6, SS0, here): what carries `label` may be shown to a viewer
 * when the label is complete and every source is readable to them, as the
 * record authorization answered (`statuses` by `sourceKey`).
 */
export const labelPasses = (
  label: TurnLabel | null | undefined,
  statuses: ReadonlyMap<string, SourceStatus>,
): boolean =>
  label !== null &&
  label !== undefined &&
  label.complete &&
  label.sources.every(
    (source) => statuses.get(sourceKey(source)) === 'readable',
  );

/** A turn whose label is checked, by an id the caller chooses (a run, a message). */
export interface LabelledTurn {
  id: string;
  label: TurnLabel | null;
}

const ANSWER_EVENT = 'x.pipeshub.answer.finalized';
const CITATIONS_EVENT = 'x.pipeshub.citations.recorded';
const REPOSITORY_FETCHED_EVENT = 'x.pipeshub.repository.fetched';

type RunEvent = Pick<JournalEvent, 'type' | 'runId' | 'data'>;

const SPEC_PINNED_EVENT = 'run.spec_pinned';
const MEMORY_RECALLED_EVENT = 'x.pipeshub.memory.recalled';
const STATE_SAVED_EVENT = 'loop.state_saved';
/** The worker's packet slot and its passage references (`harness_core/memories/packet.py`). */
const PACKET_SLOT = 'pre_run.memory_packet';
export const PASSAGE_REF_PREFIX = 'passage:';

const record = (value: unknown): Record<string, unknown> | undefined =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;

const ids = (values: unknown, field?: string): string[] =>
  Array.isArray(values)
    ? (values as unknown[])
        .map((value) => (field === undefined ? value : record(value)?.[field]))
        .filter((id): id is string => typeof id === 'string' && id !== '')
    : [];

/** What a memory the run looked up is named by among its `skillLabels`, before its id: no skill's name holds a ":". */
const MEMORY_LABEL_PREFIX = 'memory:';

/** The id of the memory a `skillLabels` entry is of: named by its skill, or by a key of its own, as before. */
const foundMemory = (entry: unknown): unknown => {
  const { skill, memory } = record(entry) ?? {};
  return typeof skill === 'string' && skill.startsWith(MEMORY_LABEL_PREFIX)
    ? skill.slice(MEMORY_LABEL_PREFIX.length)
    : memory;
};

/**
 * The kept memories whose text could have reached the run's model, from its own journal (ADR-MEM-06 E4): those its
 * pinned spec names, those its worker says it rendered (`x.pipeshub.memory.recalled`), those its recall tool handed
 * over (`foundMemory`), and the passages its pre-run packet gave (their `passage:` references). Pinned ones count even when the worker left some out: a holder too many
 * only hides an answer from readers, one too few would show it.
 */
export function memoryHolders(
  events: readonly RunEvent[],
  runId: string,
): string[] {
  const found = new Set<string>();
  for (const event of events) {
    if (event.runId !== runId) continue;
    const data = event.data;
    switch (event.type) {
      case SPEC_PINNED_EVENT: {
        const pin = record(
          record(
            record(record(data?.['spec'])?.['extensions'])?.['x.pipeshub'],
          )?.['memory'],
        );
        for (const id of ids(pin?.['recalled'])) found.add(id);
        break;
      }
      case MEMORY_RECALLED_EVENT:
        for (const id of ids(data?.['entries'], 'memoryId')) found.add(id);
        break;
      case STATE_SAVED_EVENT: {
        // The pre-run packet's passages (memory v2 B1): an answer made of one restates it, so erasing it must reach here.
        const note = record(
          record(record(data?.['slots'])?.[PACKET_SLOT])?.['note'],
        );
        for (const ref of ids(note?.['refs']))
          if (ref.startsWith(PASSAGE_REF_PREFIX)) found.add(ref);
        break;
      }
      case CITATIONS_EVENT: {
        const labels = data?.['skillLabels'];
        if (Array.isArray(labels))
          for (const id of ids((labels as unknown[]).map(foundMemory)))
            found.add(id);
        break;
      }
      default:
        break;
    }
  }
  return [...found].sort();
}

/**
 * The labels of the memories whose text the run's journal says reached its model: those its worker rendered
 * (`x.pipeshub.memory.recalled`) and those its recall tool handed over (`foundMemory`). Each passed for the run's
 * person when it was given. A skill's entry is left out: an admin approved its words for everyone
 * who may load it, whoever could open what the run that wrote it had read.
 */
export function memoryLabels(
  events: readonly RunEvent[],
  runId: string,
): TurnLabel[] {
  const labels: TurnLabel[] = [];
  for (const event of events) {
    if (event.runId !== runId) continue;
    const entries =
      event.type === MEMORY_RECALLED_EVENT
        ? event.data?.['entries']
        : event.type === CITATIONS_EVENT
          ? event.data?.['skillLabels']
          : undefined;
    if (!Array.isArray(entries)) continue;
    for (const entry of entries as unknown[]) {
      if (event.type === CITATIONS_EVENT && foundMemory(entry) === undefined)
        continue;
      const label = parseTurnLabel(record(entry)?.['label']);
      if (label !== null) labels.push(label);
    }
  }
  return labels;
}

/** The own-work label the worker pinned on the run's answer; null when it pinned none. */
export function ownWorkLabel(
  events: readonly RunEvent[],
  runId: string,
): TurnLabel | null {
  const answer = events
    .filter((event) => event.type === ANSWER_EVENT && event.runId === runId)
    .pop();
  const label =
    answer === undefined ? null : parseTurnLabel(answer.data?.['label']);
  if (!readOutsideContent(events, runId)) return label;
  return { ...(label ?? unknown()), integrity: 'external' };
}

/** The run's own part of its turn's label: its own work, and the memories that reached its model (`memoryHolders`). */
export const runLabel = (
  events: readonly RunEvent[],
  runId: string,
): TurnLabel | null =>
  withMemories(ownWorkLabel(events, runId), memoryHolders(events, runId));

/**
 * Defence in depth for SEC-B-05: what the run's own journal shows an outsider
 * could have written, whatever its answer's label says (a worker that dropped
 * or mis-set the integrity). A tool outcome labelled external (an MCP server,
 * the web, an outsider-written record), a web page among its citations, a
 * fetched repository. The worker's own rule (`untrusted_in`) also names
 * outsider-written connectors, which only it knows.
 */
export function readOutsideContent(
  events: readonly RunEvent[],
  runId: string,
): boolean {
  return events.some((event) => {
    if (event.runId !== runId) return false;
    const data = event.data;
    switch (event.type) {
      case 'tool.outcome': {
        const labels = data?.['labels'];
        return (
          typeof labels === 'object' &&
          labels !== null &&
          (labels as { integrity?: unknown }).integrity === 'external'
        );
      }
      case CITATIONS_EVENT: {
        const web = data?.['webRecords'];
        return Array.isArray(web) && web.length > 0;
      }
      case REPOSITORY_FETCHED_EVENT:
        return true;
      default:
        return false;
    }
  });
}

const holds = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null;

const PROVENANCE_EVENT = 'x.pipeshub.provenance.recorded';

/**
 * Whether the event records a connector's call that went out and failed: it counts as something the run read that no
 * list names. An older worker records it and a refused one alike as `connector`, naming readers: an answered call has
 * none.
 */
export const isFailedConnectorCall = ({
  type,
  data,
}: Pick<JournalEvent, 'type' | 'data'>): boolean =>
  type === PROVENANCE_EVENT &&
  (data?.['rule'] === 'connector_failed' ||
    (data?.['rule'] === 'connector' &&
      (data['provenance'] as { readers?: unknown } | undefined)?.readers !==
        'unknown'));

/**
 * The platform's tools whose results are accounted for by other means, answered or failed: what code was given, the
 * agent's own files, a call's own arguments; and those that bring nothing. By the name a model calls each by. A tool
 * that is not here counts as one that is not: the worker's `_accounted_call` says the same of each
 * (`accounted-tools.json`, which says why).
 */
export const ACCOUNTED_TOOLS: ReadonlySet<string> = new Set([
  'run_code',
  'install_packages',
  'read_sandbox_file',
  'coding_sandbox__execute_python',
  'coding_sandbox__execute_typescript',
  'database_sandbox__execute_sqlite',
  'artifacts__save_artifact',
  'artifacts__update_artifact',
  'artifacts__promote_artifact',
  'artifacts__list_artifacts',
  'artifacts__get_artifact_download_url',
  'artifacts__get_artifact_content',
  'image_generator__generate_image',
  'calculator__calculate_single_operand',
  'calculator__calculate_two_operands',
  'calculator__evaluate_expression',
  'calculator__date_difference',
  'calculator__count_text',
  'date_calculator__get_exclusion_dates',
  'date_calculator__list_weekend_dates',
  'date_calculator__parse_holiday_dates',
  'internaltools__ask_user_question',
  'write_todos',
  'create_plan',
  'critique_plan',
  'verify_result',
  'list_toolsets',
  'fetch_tools',
  'search_tools',
  'remember',
]);

const SUB_AGENT_CALL =
  /^agents\/(web_agent|coding_agent|internal_exploration_agent)$/;

/** Whether a journaled call (`source@toolset/tool`) is one of `ACCOUNTED_TOOLS`, or a sub-agent, whose own calls count. */
export const isAccountedCall = (toolId: string): boolean => {
  const [, toolset, name] = /^pipeshub@([^/]*)\/(.+)$/.exec(toolId) ?? [];
  if (toolset === undefined || name === undefined) return false;
  return (
    ACCOUNTED_TOOLS.has(name) ||
    ACCOUNTED_TOOLS.has(`${toolset}__${name}`) ||
    SUB_AGENT_CALL.test(`${toolset}/${name}`)
  );
};

/**
 * Whether the event records a call that ran and failed of a tool whose results no list names, a connector's or one of
 * the platform's: for what a run read, it counts as one that names nothing. An older worker records the platform's as
 * `opaque`.
 */
export const isUnnamedFailure = (
  event: Pick<JournalEvent, 'type' | 'data'>,
): boolean => {
  if (isFailedConnectorCall(event)) return true;
  const { type, data } = event;
  return (
    type === PROVENANCE_EVENT &&
    (data?.['rule'] === 'opaque_failed' ||
      (data?.['rule'] === 'opaque' &&
        (data['provenance'] as { readers?: unknown } | undefined)?.readers !==
          'unknown')) &&
    !isAccountedCall(String(data['toolId']))
  );
};

/**
 * Whether what these events gave a model may rest on reads no label names: a skill or a memory whose label does not
 * say `unnamedReads: false`, turns taken over from another chat mode, which never say it, or a call that failed
 * (`isUnnamedFailure`). A child run's own reads
 * are in its own journal, which the caller reads too.
 */
export function mayLackReads(
  events: ReadonlyArray<Pick<JournalEvent, 'type' | 'data'>>,
): boolean {
  return events.some(({ type, data }) => {
    if (type === 'session.imported' || isUnnamedFailure({ type, data }))
      return true;
    const given =
      type === CITATIONS_EVENT
        ? data?.['skillLabels']
        : type === 'x.pipeshub.memory.recalled'
          ? data?.['entries']
          : undefined;
    return (
      Array.isArray(given) &&
      given.some(
        (entry: unknown) =>
          !holds(entry) ||
          !holds(entry.label) ||
          entry.label.unnamedReads !== false,
      )
    );
  });
}

/**
 * The name under which an attempt says, among its first `skillLabels`, that it marks whatever it hands the model that no
 * id names (`<name>/<attempt id>`). A worker from before it did says nothing.
 */
const MARKS_UNNAMED = 'harness/marks_unnamed';

/**
 * By the type of the event, whether it took something in. A `switch`, not a lookup by name: a type such as
 * `constructor` or `__proto__` names nothing here rather than what every object inherits, and no call goes to a target
 * the event chose.
 */
const tookIn = (type: string, data: Record<string, unknown>): boolean => {
  switch (type) {
    // The steps before the first model call.
    case 'loop.state_saved': {
      const { slots } = data;
      return (
        holds(slots) &&
        Object.keys(slots).some((key) => key.startsWith('pre_run.'))
      );
    }
    // An engine's own answer takes nothing in that its calls and its files did not.
    case 'model.response':
      return data['provider'] !== 'engine';
    case 'turn.started': {
      const { inputs } = data;
      return Array.isArray(inputs) && inputs.length > 0;
    }
    case 'tool.outcome':
      return data['status'] !== 'cancelled';
    default:
      return false;
  }
};

/** Whether the spec the server pinned a run to ran on the loop: one that names no executor is older than engines. */
const ranOnLoop = (data: JournalEvent['data']): boolean => {
  const spec = record(data?.['spec']);
  return (
    spec !== undefined &&
    (spec['executor'] === undefined ||
      record(spec['executor'])?.['kind'] === 'loop')
  );
};

/**
 * Which attempts took something in, which said that they mark what no id names, and which calls failed without a record:
 * noted page by page, asked at the end, since an attempt says it beside what it first took in. The worker's ledger reads
 * its session by the same rule.
 */
export class AttemptMarks {
  private readonly took = new Set<string>();
  private readonly said = new Set<string>();
  private readonly tools = new Map<string, string>();
  private readonly failed = new Set<string>();
  /** The calls that were still open when their run ended, with that run. */
  private readonly open = new Map<string, JournalEvent['runId']>();
  private readonly completed = new Set<JournalEvent['runId']>();
  private readonly onLoop = new Set<JournalEvent['runId']>();
  private readonly recorded = new Set<string>();

  note(
    events: ReadonlyArray<
      Pick<JournalEvent, 'type' | 'data' | 'writer' | 'runId' | 'attemptId'>
    >,
  ): this {
    for (const { type, data, writer, runId, attemptId } of events) {
      const call = JSON.stringify([runId, data?.['invocationId']]);
      if (type === 'tool.intent' && typeof data?.['toolId'] === 'string')
        this.tools.set(call, data['toolId']);
      if (type === PROVENANCE_EVENT || type === 'tool.denied')
        this.recorded.add(call);
      if (
        type === 'tool.outcome' &&
        (data?.['status'] === 'error' || data?.['status'] === 'timeout')
      )
        this.failed.add(call);
      if (type === 'tool.outcome' && data?.['status'] === 'cancelled')
        this.open.set(call, runId);
      if (type === 'run.completed') this.completed.add(runId);
      if (type === SPEC_PINNED_EVENT && writer === 'node' && ranOnLoop(data))
        this.onLoop.add(runId);
      if (writer !== 'worker') continue;
      const attempt = JSON.stringify([runId, attemptId]);
      if (tookIn(type, data ?? {})) this.took.add(attempt);
      const labels = type === CITATIONS_EVENT ? data?.['skillLabels'] : null;
      if (
        Array.isArray(labels) &&
        labels.some(
          (entry: unknown) =>
            holds(entry) && entry['skill'] === `${MARKS_UNNAMED}/${attemptId}`,
        )
      )
        this.said.add(attempt);
    }
    return this;
  }

  /**
   * Whether a call failed and no record says what became of it: its worker died, or it ended outside the tool's own
   * path. `isUnnamedFailure` reads the records of the others. One still open when its run ended counts too, unless the
   * run was stopped on the platform's own loop, which hands a model nothing before the call has its outcome.
   */
  get failedUnrecorded(): boolean {
    const open = [...this.open]
      .filter(([, run]) => this.completed.has(run) || !this.onLoop.has(run))
      .map(([call]) => call);
    return [...this.failed, ...open].some(
      (call) =>
        !this.recorded.has(call) &&
        !isAccountedCall(this.tools.get(call) ?? ''),
    );
  }

  /** Whether an attempt that took something in never said it. */
  get lacking(): boolean {
    return [...this.took].some((attempt) => !this.said.has(attempt));
  }
}

/** The child runs `runId` spawned, in spawn order. */
export function spawnedChildren(
  events: readonly RunEvent[],
  runId: string,
): string[] {
  const children = events
    .filter((event) => event.type === 'child.spawned' && event.runId === runId)
    .map((event) => event.data?.['childRunId'])
    .filter((child): child is string => typeof child === 'string');
  return [...new Set(children)];
}
