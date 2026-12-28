/**
 * The pre-run memory packet's gate (memory v2 B1): which of the passages the worker's memory index found for a run's
 * request the run may be given, and their words. The index only nominates content keys; everything that decides is
 * read here, live: the parts registry, the conversation store and the serve gate on its `packet` path.
 *
 * - Only the run person's own partition (`person:<actor>`): their own words, and, for `recall_memories` alone and only
 *   while the deployment serves them (`HARNESS_MEMORY_PACKET_ANSWERS`), the answers they were given that the gate's
 *   rule for answers allows (`domain/memory-answers.ts`). An answer's label is the one stored on its row, joined over
 *   its copies: one unknown makes it unknown, never empty. The pushed packet never carries an answer (ADR-MEM-06 E11).
 * - The words come from the conversation store, re-checked against the content key, never from the index.
 * - The answer names only what is served: a key denied, erased or unknown is left out alike, with no count (E10).
 * - Anything that cannot be read is `incomplete`, never "nothing served".
 */
import { performance } from 'perf_hooks';
import type { ConversationRepository } from '../../../libs/repositories/conversation';
import { opensWithThreadText } from '../../../libs/utils/thread-text';
import type { MemoryItemOrigin } from '../domain/memory-scopes';
import {
  contentKeyOf,
  partitionKeyOf,
  type PartRow,
  type PartSpeaker,
} from '../domain/memory-parts';
import { indexLive } from '../domain/memory-index';
import { pinsHistory } from '../domain/admission';
import { answerMark } from '../domain/memory-answers';
import { HarnessNotFoundError } from '../domain/errors';
import {
  joinLabels,
  parseTurnLabel,
  type TurnLabel,
} from '../domain/turn-labels';
import type { ExecutionStore } from '../ports/execution-store';
import type { MemoryIndexFeed } from '../ports/memory-index-feed';
import type { PartRegistry } from '../ports/part-registry';
import type { ActorAuthority } from '../ports/schedules';
import {
  elapsedMs,
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';
import type {
  GateSubject,
  MemoryServeGate,
  ServeItem,
} from './memory-serve-gate';

/** Content keys one call may name: the worker's search asks for at most this many passages. */
export const MAX_PACKET_KEYS = 50;

/** Who asks for passages: the pre-run packet, or the run's `recall_memories` tool (memory v2 B2). The same gate. */
export const PACKET_VIA = ['push', 'tool'] as const;
export type PacketVia = (typeof PACKET_VIA)[number];

export interface PacketPart {
  contentKey: string;
  /** The message's words now, as the content key names them. */
  text: string;
  speaker: PartSpeaker;
  saidAt: number;
  /** `typed`, or `unknown` where the entry point sends no paste marks: the packet marks the second. */
  origin: MemoryItemOrigin;
}

export type PacketAnswer =
  | {
      outcome: 'checked';
      /** The partition's change sequence: the index may answer "none" only once it has caught up with it. */
      seq: number;
      parts: PacketPart[];
    }
  | { outcome: 'off' }
  | { outcome: 'incomplete' };

export interface MemoryPacketDeps {
  runs: Pick<ExecutionStore, 'readClaimSubject'>;
  registry: Pick<PartRegistry, 'byContentKeys'>;
  conversations: Pick<ConversationRepository, 'currentPartVersions'>;
  feed: Pick<MemoryIndexFeed, 'seq'>;
  gate: Pick<MemoryServeGate, 'gate'>;
  /** The run person's short-lived credential, for the gate's label check. */
  actors: Pick<ActorAuthority, 'authorize'>;
  /** `HARNESS_MEMORY_PACKET_ANSWERS`: `recall_memories` may be served the person's answers. */
  answers?: boolean;
  logger?: HarnessLogger;
}

/** A person's own words carry no record: the part's text is the message's `content` alone (attachments and selected
 * records are kept beside it, never in it), so nothing but the person could have written it. */
const OWN_WORDS: TurnLabel = {
  complete: true,
  sources: [],
  integrity: 'first_party',
};

/** One origin for the whole part: a paste or attachment anywhere in it wins, typed and unknown mixed read as unknown. */
export function partOrigin(row: Pick<PartRow, 'origins'>): MemoryItemOrigin {
  const found = new Set(row.origins.map((range) => range.origin));
  for (const strict of ['pasted', 'attached'] as const)
    if (found.has(strict)) return strict;
  return found.size === 1 && found.has('typed') ? 'typed' : 'unknown';
}

class Unreadable extends Error {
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
    throw new Unreadable(dependency);
  }
};

export class MemoryPacketService {
  private readonly logger: HarnessLogger;

  constructor(private readonly deps: MemoryPacketDeps) {
    this.logger = deps.logger ?? silentHarnessLogger;
  }

  /** `contentKeys` empty: only whether the run may be given memory, and the partition's sequence. */
  async serve(
    orgId: string,
    runId: string,
    contentKeys: readonly string[],
    via: PacketVia = 'push',
  ): Promise<PacketAnswer> {
    const started = performance.now();
    const subject = await this.deps.runs.readClaimSubject(orgId, runId);
    if (subject === null) throw new HarnessNotFoundError();
    const { run } = subject;
    const keys = [...new Set(contentKeys)].slice(0, MAX_PACKET_KEYS);
    const fields = {
      orgId,
      sessionId: run.sessionId,
      runId,
      via,
      asked: keys.length,
    };
    try {
      const answer = await this.decide(
        subject,
        keys,
        via === 'tool' && this.deps.answers === true,
      );
      this.logger.info(
        'memory.packet_served',
        harnessLogMeta('memory.packet_served', {
          ...fields,
          outcome: answer.outcome,
          served: answer.outcome === 'checked' ? answer.parts.length : 0,
          ms: elapsedMs(started),
        }),
      );
      return answer;
    } catch (error) {
      if (!(error instanceof Unreadable)) throw error;
      this.logger.warn(
        'memory.packet_unavailable',
        harnessLogMeta('memory.packet_unavailable', {
          ...fields,
          dependency: error.dependency,
        }),
      );
      return { outcome: 'incomplete' };
    }
  }

  private async decide(
    subject: NonNullable<
      Awaited<ReturnType<ExecutionStore['readClaimSubject']>>
    >,
    keys: readonly string[],
    answers: boolean,
  ): Promise<PacketAnswer> {
    const { run } = subject;
    // As at admission (`MemoryStep`): a memory could carry what the pinned turns leave out.
    if (pinsHistory(run)) return { outcome: 'off' };
    const orgId = run.orgId;
    const partitionKey = partitionKeyOf(run.actorId);
    const seq = await read('feed', () =>
      this.deps.feed.seq(orgId, partitionKey),
    );
    const candidates =
      keys.length === 0
        ? []
        : await this.candidates(
            orgId,
            run.actorId,
            partitionKey,
            keys,
            answers,
          );
    let authorization: string | undefined;
    if (candidates.length > 0) {
      const actor = await read('actor', () =>
        this.deps.actors.authorize(orgId, run.actorId),
      );
      if ('refused' in actor) return { outcome: 'off' };
      authorization = actor.authorization;
    }
    const gateSubject: GateSubject = {
      orgId,
      actorId: run.actorId,
      agentKey: run.agentKey ?? null,
      sessionId: run.sessionId,
      path: 'packet',
      requestMessageId: run.userMessageKey,
      authorization,
      answers,
      ...(subject.agentDefinition !== null && {
        // The owner and publisher are what let a person's own agent read their memory (PersonalAgentConsent):
        // without them every person-scope passage is withheld as agent_consent.
        agentDefinition: {
          definitionVersion: subject.agentDefinition.definitionVersion,
          ...(subject.agentDefinition.owner !== undefined && {
            owner: subject.agentDefinition.owner,
          }),
          ...(subject.agentDefinition.ownerPublished !== undefined && {
            ownerPublished: subject.agentDefinition.ownerPublished,
          }),
        },
      }),
    };
    const result = await this.deps.gate.gate(
      gateSubject,
      candidates.map(({ item }) => item),
    );
    if (result.outcome !== 'checked') return { outcome: result.outcome };
    const served = new Set(result.served.map((item) => item.itemId));
    return {
      outcome: 'checked',
      seq,
      parts: candidates
        .filter(({ item }) => served.has(item.itemId))
        .map(({ part }) => part),
    };
  }

  /** The keys that are the person's own live words now, each with its text and the item the gate decides on. */
  private async candidates(
    orgId: string,
    actorId: string,
    partitionKey: string,
    keys: readonly string[],
    answers: boolean,
  ): Promise<{ item: ServeItem; part: PacketPart }[]> {
    const rows = (
      await read('registry', () =>
        this.deps.registry.byContentKeys(orgId, keys),
      )
    ).filter(
      (row) =>
        row.partitionKey === partitionKey &&
        row.authorId === actorId &&
        (row.speaker === 'user' || answers) &&
        indexLive(row),
    );
    const messageIds = [
      ...new Set(
        rows.flatMap((row) =>
          row.holders.filter((h) => !h.suspended).map((h) => h.messageId),
        ),
      ),
    ];
    if (messageIds.length === 0) return [];
    const versions = new Map(
      (
        await read('conversations', () =>
          this.deps.conversations.currentPartVersions(orgId, messageIds),
        )
      ).map((v) => [v.messageId, v]),
    );
    const out: { item: ServeItem; part: PacketPart }[] = [];
    for (const row of rows) {
      const holders = row.holders.filter((h) => !h.suspended);
      const matching = holders
        .map((h) => versions.get(h.messageId))
        .filter(
          (v): v is NonNullable<typeof v> =>
            v !== undefined &&
            !v.removed &&
            v.content.length > 0 &&
            // A question from before threads were told apart holds others' words: it is not the person's own.
            !(row.speaker === 'user' && opensWithThreadText(v.content)) &&
            contentKeyOf({
              authorId: row.authorId,
              speaker: row.speaker,
              saidAt: row.saidAt,
              text: v.content,
            }) === row.contentKey,
        );
      const text = matching[0]?.content;
      if (text === undefined) continue;
      const origin = partOrigin(row);
      const answer = row.speaker === 'assistant';
      // Every copy of the answer must pass: one stored without a label makes the join unknown.
      const label = answer
        ? joinLabels(matching.map((v) => parseTurnLabel(v.label)))
        : OWN_WORDS;
      // The questions its copies answer: the gate withdraws the answer when one is edited or gone.
      const questions = answer
        ? matching.flatMap((v) => {
            const mark = answerMark(v.memoryServable);
            return mark === null ? [] : [mark.question];
          })
        : [];
      out.push({
        item: {
          itemId: row.contentKey,
          orgId,
          partitionKey,
          scope: { kind: 'person', id: actorId },
          authorId: row.authorId,
          label,
          status: 'kept',
          origin,
          speaker: answer ? 'assistant' : 'person',
          ...(label.integrity !== undefined && { integrity: label.integrity }),
          parts: [
            {
              authorId: row.authorId,
              holders: holders.map((h) => ({
                messageId: h.messageId,
                contentRev: h.contentRev,
              })),
            },
          ],
          references: questions.map((question) => ({
            authorId: actorId,
            holders: [question],
          })),
        },
        part: {
          contentKey: row.contentKey,
          text,
          speaker: row.speaker,
          saidAt: row.saidAt,
          origin,
        },
      });
    }
    return out;
  }
}
