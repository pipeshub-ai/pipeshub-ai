/**
 * The serve gate (memory v2, design 3.10): the one place that decides which memory items may leave memory for a
 * run, pushed by a hook or fetched by a tool call. Nothing calls it yet; the paths that serve memory to runs move
 * onto it in their own changes.
 *
 * Run recall only. The person's own controls (the Memories page, and an export when there is one) feed no model and
 * never call it: it answers `off` for a paused person and needs the run's conversation, and pause keeps a person's
 * memories theirs to see, edit and delete. Those surfaces read through `MemoryService` (`listOwn`, `getOwn`), and the
 * `export` path is refused here by type and at run time.
 *
 * At the moment of the call an item is served only if: the org's policy and the person's switch are on; the run's
 * conversation still exists with memory on; for every part the item rests on, some holder is the current version
 * of its message, in a live, non-temporary conversation with memory on, is not the run's own request message (already
 * in its prompt), and `mayServe` allows that holder; every holder in its reference set passes the same way; its status and origin allow the path; and its label passes for
 * the person now. Everything is read live from the conversation store, never from a change row or a cached copy.
 *
 * Fails closed: when any of those cannot be read the answer is `incomplete`, never "allowed" and never "none".
 */
import type {
  ConversationRepository,
  HistoryRevisions,
  PartVersionDto,
} from '../../../libs/repositories/conversation';
import { opensWithThreadText } from '../../../libs/utils/thread-text';
import {
  audienceContains,
  mayServe,
  pathAllows,
  type ItemNature,
  type RunPlace,
  type ScopeRef,
  type ServePath,
  type ServeSubject,
  type SharedScopeMembership,
} from '../domain/memory-scopes';
import {
  answerMark,
  answerRestsOnOwnWords,
  markStands,
} from '../domain/memory-answers';
import { contentKeyOf, type PartRow } from '../domain/memory-parts';
import type { LabelledTurn, TurnLabel } from '../domain/turn-labels';
import type {
  MemorySettings,
  PersonalMemoryChoice,
} from '../ports/memory-store';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';
import type { CitationViewer } from './shared-citations';

/** A message version an item rests on, as it was when the item was made from it. */
export interface HolderRef {
  messageId: string;
  contentRev: number;
}

/** One part an item rests on: whose words, and every message version that carries the same text. */
export interface EvidencePart {
  authorId: string;
  holders: readonly HolderRef[];
  /** The content the holders must still carry, recomputed from their text now (an answer's `passage:` references). */
  content?: Pick<PartRow, 'contentKey' | 'speaker' | 'saidAt'>;
}

/** What the gate needs to know about one memory item. */
export interface ServeItem extends ItemNature {
  itemId: string;
  orgId: string;
  /** The store partition the item lives in (`person:<author>`): the flow rule's source name. */
  partitionKey: string;
  scope: ScopeRef;
  authorId: string;
  label: TurnLabel | null;
  /** At least one; each needs a holder that passes. */
  parts: readonly EvidencePart[];
  /** The conversation reference set it carries: every holder named here must pass too. */
  references: ReadonlyArray<EvidencePart | 'erased' | 'suspended'>;
}

export interface GateSubject extends ServeSubject {
  path: RecallPath;
  /** A message of the run's conversation (its request): the run's own place comes back in the same read. */
  requestMessageId?: string;
  /** The person's own credential, for the label check. */
  authorization: string | undefined;
  requestId?: string;
  /** The run's agent as admission pinned it; absent with an agent key, the person's memory never reaches it. */
  agentDefinition?: RunAgent;
  /** This call may serve the person's answers (memory v2, answer passages); absent, no answer is served. */
  answers?: boolean;
}

/** The paths into a run; the person's own `export` is not one (see the module comment). */
export type RecallPath = Exclude<ServePath, 'export'>;

/** The run's agent, as far as the consent rule needs it. */
export interface RunAgent {
  /** Its owner by user id; absent when the authority could not say. */
  owner?: string;
  /** Whether the owner published the running version; absent when the authority could not say. */
  ownerPublished?: boolean;
  definitionVersion: number;
}

/** Whether the person's memory may reach an agent (design 3.2, "Agents"). */
export interface AgentMemoryConsent {
  /** Throws when it cannot be read. */
  mayReadPerson(
    orgId: string,
    actorId: string,
    agent: RunAgent & { agentKey: string },
  ): Promise<boolean>;
}

/** The label check, as `SharedCitationService.checkTurns` makes it: an outage is `{ unavailable }`, not "none pass". */
export interface MemoryLabelCheck {
  checkTurns(
    viewer: CitationViewer,
    turns: readonly LabelledTurn[],
    choice: string,
  ): Promise<Set<string> | { unavailable: string }>;
}

export type WithheldReason =
  | 'org'
  | 'path'
  | 'not_current'
  | 'scope'
  | 'audience'
  | 'agent_consent'
  | 'reference'
  | 'label'
  | 'answer'
  | 'own_request';

export type GateResult<T extends ServeItem> =
  | {
      outcome: 'checked';
      served: T[];
      /** Counts only: a reason never reaches a model, which would make the gate an oracle. */
      withheld: Partial<Record<WithheldReason, number>>;
      /** The flow rule's sensitivity facts (`memory:<partition>`); never part of an answer's label. */
      flowSources: string[];
    }
  | {
      outcome: 'off';
      reason:
        'org_off' | 'person_off' | 'conversation_off' | 'conversation_gone';
    }
  | { outcome: 'incomplete'; reason: 'check_unavailable' };

export interface MemoryServeGateDeps {
  conversations: Pick<
    ConversationRepository,
    'currentPartVersions' | 'historyRevisions'
  >;
  settings: MemorySettings;
  personal: Pick<PersonalMemoryChoice, 'memoryOff'>;
  consent: AgentMemoryConsent;
  labels: MemoryLabelCheck;
  /** An edition's shared scopes; unbound, none is ever served. */
  sharedScopes?: SharedScopeMembership;
  logger?: HarnessLogger;
}

class Unavailable extends Error {
  constructor(readonly dependency: string) {
    super(dependency);
  }
}

const read = async <T>(
  dependency: string,
  fn: () => Promise<T>,
): Promise<T> => {
  try {
    return await fn();
  } catch {
    throw new Unavailable(dependency);
  }
};

export class MemoryServeGate {
  private readonly logger: HarnessLogger;

  constructor(private readonly deps: MemoryServeGateDeps) {
    this.logger = deps.logger ?? silentHarnessLogger;
  }

  async gate<T extends ServeItem>(
    subject: GateSubject,
    items: readonly T[],
  ): Promise<GateResult<T>> {
    if ((subject.path as ServePath) === 'export') {
      throw new Error(
        "The memory serve gate serves runs, not the person's own export",
      );
    }
    try {
      return await this.decide(subject, items);
    } catch (error) {
      if (!(error instanceof Unavailable)) throw error;
      this.logger.warn(
        'memory.serve_gate.unavailable',
        harnessLogMeta('memory.serve_gate.unavailable', {
          orgId: subject.orgId,
          sessionId: subject.sessionId,
          requestId: subject.requestId,
          path: subject.path,
          dependency: error.dependency,
          items: items.length,
        }),
      );
      return { outcome: 'incomplete', reason: 'check_unavailable' };
    }
  }

  private async decide<T extends ServeItem>(
    subject: GateSubject,
    items: readonly T[],
  ): Promise<GateResult<T>> {
    const { orgId, actorId } = subject;
    const [policy, personOff] = await read('switches', () =>
      Promise.all([
        this.deps.settings.read(orgId),
        this.deps.personal.memoryOff(orgId, actorId),
      ]),
    );
    if (policy.mode === 'off') return { outcome: 'off', reason: 'org_off' };
    if (personOff) return { outcome: 'off', reason: 'person_off' };

    if (
      subject.requestMessageId === undefined ||
      subject.sessionId === undefined
    ) {
      return { outcome: 'off', reason: 'conversation_gone' };
    }
    const ids = new Set<string>([subject.requestMessageId]);
    for (const item of items) {
      for (const part of [...item.parts, ...item.references]) {
        if (typeof part !== 'string')
          for (const h of part.holders) ids.add(h.messageId);
      }
    }
    const rows = await read('conversations', () =>
      this.deps.conversations.currentPartVersions(orgId, [...ids]),
    );
    const versions = new Map<string, PartVersionDto>(
      rows.map((row) => [row.messageId, row]),
    );
    const ahead = await this.answerHistories(subject, versions, items);

    const run = versions.get(subject.requestMessageId);
    if (
      run === undefined ||
      !run.session.live ||
      run.sessionId !== subject.sessionId
    ) {
      return { outcome: 'off', reason: 'conversation_gone' };
    }
    if (!run.session.memoryOn)
      return { outcome: 'off', reason: 'conversation_off' };
    const place: RunPlace = {
      agentMemoryOn: policy.mode === 'agent',
      audience: run.session.audience,
      agentMayReadPerson: await this.agentMayReadPerson(subject, items),
    };

    const withheld: Partial<Record<WithheldReason, number>> = {};
    const candidates: T[] = [];
    for (const item of items) {
      const refusal = this.refusal(subject, place, versions, ahead, item);
      if (refusal === null) candidates.push(item);
      else withheld[refusal] = (withheld[refusal] ?? 0) + 1;
    }

    let passing = new Set<string>();
    if (candidates.length > 0) {
      const viewer: CitationViewer = {
        authorization: subject.authorization,
        orgId,
        sessionId: subject.sessionId,
        ...(subject.requestId !== undefined && {
          requestId: subject.requestId,
        }),
        surface: 'memory',
      };
      const checked = await read('labels', () =>
        this.deps.labels.checkTurns(
          viewer,
          candidates.map((item) => ({ id: item.itemId, label: item.label })),
          'memory_withheld',
        ),
      );
      if (!(checked instanceof Set)) throw new Unavailable('labels');
      passing = checked;
    }
    const served = candidates.filter((item) => passing.has(item.itemId));
    if (served.length < candidates.length) {
      withheld.label =
        (withheld.label ?? 0) + candidates.length - served.length;
    }
    return {
      outcome: 'checked',
      served,
      withheld,
      flowSources: [
        ...new Set(served.map((item) => `memory:${item.partitionKey}`)),
      ].sort(),
    };
  }

  /** The built-in assistant always; another agent only as the consent rule says, asked only when it matters. */
  private async agentMayReadPerson(
    subject: GateSubject,
    items: readonly ServeItem[],
  ): Promise<boolean> {
    const { agentKey, agentDefinition } = subject;
    if (
      agentKey === null ||
      !items.some(
        (i) => i.scope.kind === 'person' || i.scope.kind === 'project',
      )
    )
      return true;
    if (agentDefinition === undefined) return false;
    return read('agent_consent', () =>
      this.deps.consent.mayReadPerson(subject.orgId, subject.actorId, {
        ...agentDefinition,
        agentKey,
      }),
    );
  }

  /**
   * The rows ahead of every answer row an answer item rests on or references, now (`historyRevisions`): a second
   * batched read, only for the answers this call may serve. A failed read makes the call incomplete.
   */
  private async answerHistories(
    subject: GateSubject,
    versions: ReadonlyMap<string, PartVersionDto>,
    items: readonly ServeItem[],
  ): Promise<ReadonlyMap<string, HistoryRevisions>> {
    const ids = new Set<string>();
    if (subject.answers === true && subject.path === 'packet') {
      for (const item of items) {
        if (item.speaker !== 'assistant') continue;
        for (const part of item.parts)
          for (const h of part.holders) ids.add(h.messageId);
        for (const ref of item.references) {
          if (typeof ref === 'string') continue;
          for (const h of ref.holders)
            if (versions.get(h.messageId)?.messageType === ANSWER_ROW)
              ids.add(h.messageId);
        }
      }
    }
    if (ids.size === 0) return new Map();
    // shortcut: no deadline on this read or the label references' reads yet; add one once their latency is measured.
    const revisions = await read('history', () =>
      this.deps.conversations.historyRevisions(subject.orgId, [...ids]),
    );
    return new Map(revisions.map((r) => [r.messageId, r]));
  }

  /** Why `item` may not be served, before its label is checked; null when nothing stops it. */
  private refusal(
    subject: GateSubject,
    place: RunPlace,
    versions: ReadonlyMap<string, PartVersionDto>,
    ahead: ReadonlyMap<string, HistoryRevisions>,
    item: ServeItem,
  ): WithheldReason | null {
    if (item.orgId !== subject.orgId) return 'org';
    if (!pathAllows(subject.path, item)) return 'path';
    if (item.parts.length === 0) return 'not_current';
    // On the packet path an answer is a passage of what the assistant said; on the others it is a kept memory.
    const answer = subject.path === 'packet' && item.speaker === 'assistant';
    if (answer) {
      const refused = answerRefusal(subject, versions, ahead, item);
      if (refused !== null) return refused;
    }
    let worst: WithheldReason | null = null;
    for (const part of item.parts) {
      let best: WithheldReason | null = 'not_current';
      for (const holder of part.holders) {
        // The run's own request is already in its prompt: as memory it would only echo the question back.
        if (holder.messageId === subject.requestMessageId) {
          best = 'own_request';
          continue;
        }
        const version = currentHolder(versions, holder);
        if (version === null) continue;
        const refused = mayServe(
          subject,
          place,
          {
            scope: item.scope,
            authorId: item.authorId,
            holderSessionId: version.sessionId,
            holderProjectId: version.session.projectId,
            holderAudience: version.session.audience,
            answer,
          },
          this.deps.sharedScopes,
        );
        if (refused === null) {
          best = null;
          break;
        }
        best = refused;
      }
      if (best !== null) {
        worst = best;
        break;
      }
    }
    if (worst !== null) return worst;
    for (const ref of item.references) {
      if (typeof ref === 'string') return 'reference';
      const passes = ref.holders.some((holder) => {
        const version = currentHolder(versions, holder);
        return (
          version !== null &&
          // An answer an answer rests on stands only while its own mark does; nothing recurses past it.
          (!answer ||
            version.messageType !== ANSWER_ROW ||
            markStands(version, ahead.get(holder.messageId))) &&
          (ref.content === undefined ||
            contentKeyOf({
              authorId: ref.authorId,
              speaker: ref.content.speaker,
              saidAt: ref.content.saidAt,
              text: version.content,
            }) === ref.content.contentKey) &&
          place.audience !== undefined &&
          audienceContains(
            place.audience,
            version.session.audience,
            ref.authorId,
          )
        );
      });
      if (!passes) return 'reference';
    }
    return null;
  }
}

/**
 * Why an answer may not be served, before the rules every item keeps; null when nothing here stops it. Only on a call
 * that serves answers, only of a label that rests on the person's own words, only when every reference is the reader's
 * own words (its passages and its question; the reference loop then checks each holder is current and readable), and
 * only when every holder is a current version whose v2 mark stands (`markStands`: marked at its run's end for these
 * words, with every row ahead of it in its conversation as it was then), and whose question is among the item's
 * references (so an edited or removed question withdraws its answer).
 */
function answerRefusal(
  subject: GateSubject,
  versions: ReadonlyMap<string, PartVersionDto>,
  ahead: ReadonlyMap<string, HistoryRevisions>,
  item: ServeItem,
): WithheldReason | null {
  if (subject.answers !== true || !answerRestsOnOwnWords(item.label))
    return 'answer';
  for (const ref of item.references)
    if (typeof ref === 'string' || ref.authorId !== subject.actorId)
      return 'reference';
  const questions = new Set(
    item.references.flatMap((ref) =>
      typeof ref === 'string'
        ? []
        : ref.holders.map((h) => `${h.messageId}:${h.contentRev}`),
    ),
  );
  for (const part of item.parts) {
    for (const holder of part.holders) {
      const version = currentHolder(versions, holder);
      const mark = version === null ? null : answerMark(version.memoryServable);
      if (
        version === null ||
        mark === null ||
        !markStands(version, ahead.get(holder.messageId)) ||
        // Marked before threads were told apart: its question holds what others said.
        opensWithThreadText(
          versions.get(mark.question.messageId)?.content ?? '',
        ) ||
        !questions.has(`${mark.question.messageId}:${mark.question.contentRev}`)
      )
        return 'answer';
    }
  }
  return null;
}

/** The message type of an answer row, the only one `markAnswerServable` marks. */
const ANSWER_ROW = 'bot_response';

/** The holder's message as it is now, when it is still that version, in a live conversation with memory on. */
function currentHolder(
  versions: ReadonlyMap<string, PartVersionDto>,
  holder: HolderRef,
): PartVersionDto | null {
  const version = versions.get(holder.messageId);
  if (
    version === undefined ||
    version.removed ||
    version.contentRev !== holder.contentRev ||
    !version.session.live ||
    version.session.temporary ||
    !version.session.memoryOn
  ) {
    return null;
  }
  return version;
}
