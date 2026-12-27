import type { CitationDecision, HiddenReason } from './citation-access';
import { citationSource } from './citation-source';
import { ownerSources, type SourceAccess } from './owner-records';

/**
 * Which of these records count as open to a person now for an answer of their own, as their chat judges it (the
 * conversation module's check). A record it can't say is left out.
 */
export type OwnSourceCheck = (asked: {
  orgId: string;
  userId: string;
  recordIds: readonly string[];
}) => Promise<ReadonlySet<string>>;

/**
 * What a person brought to a chat themselves, with @ or as a file (the conversation module's reading of it). It is
 * asked about for them, whoever a later run read it as. Rejects when that can't be told.
 */
export type OwnBroughtCheck = (asked: {
  orgId: string;
  userId: string;
  sessionId: string;
}) => Promise<ReadonlySet<string>>;

/** How long the words of an answer wait for the check of a source they cite for the first time. */
const LIVE_WAIT_MS = 500;
/**
 * How long a check may take before nothing it asked about counts as open any more, and how long the end of an answer
 * waits for its last one: no word comes after it.
 */
export const LAST_WAIT_MS = 5000;
/** Frames repeat the sources of an answer, so while it is written they are asked about again this often. */
const ASK_AGAIN_MS = 5000;

/**
 * What the asker of an answer being written can open of its sources: a source is in a frame only once the check has
 * said it is open. Until then, and when nothing can say it, its place is empty; the saved answer fills it in. One
 * already shown stays while it is asked about again, until that is answered or took too long.
 */
export class LiveSources implements SourceAccess {
  /** By record id: an answer cites a record under more than one source key. */
  private readonly decisions = new Map<string, CitationDecision>();
  private readonly asAgent = new Set<string>();
  /** What the asker brought themselves, once a service agent's reads have to be told from it. */
  private brought: Promise<ReadonlySet<string>> | undefined;
  private readonly broughtNow = new Set<string>();
  /** Whose read a source already asked about was is said anew: it is asked about at once. */
  private again = false;
  private asked = 0;
  /** The check last heard of: the answer to one from before it says nothing any more. */
  private heard = 0;
  private askedAt = 0;

  constructor(
    private readonly check: (
      recordIds: readonly string[],
    ) => Promise<ReadonlySet<string>>,
    private readonly broughtByAsker: () => Promise<ReadonlySet<string>>,
    private readonly now: () => number = Date.now,
  ) {}

  /**
   * `items` were read as a service agent: its users read what it found, so they are not the asker's to have lost, but
   * for what the asker brought.
   */
  readAsAgent(items: readonly unknown[]): void {
    for (const id of recordsOf(items)) {
      if (this.decisions.has(id) && !this.asAgent.has(id)) this.again = true;
      this.asAgent.add(id);
    }
  }

  /** The asker brought these files or records while the answer was written. */
  bringsNow(files: readonly unknown[]): void {
    for (const file of files) {
      const id = (file as { recordId?: unknown } | null)?.recordId;
      if (typeof id !== 'string' || id === '') continue;
      if (this.asAgent.has(id) && !this.broughtNow.has(id)) this.again = true;
      this.broughtNow.add(id);
    }
  }

  /** Those of `ids` that count as open now: the check's, and what a service agent read that the asker did not bring. */
  private async openOf(ids: readonly string[]): Promise<ReadonlySet<string>> {
    const agents = ids.filter((id) => this.asAgent.has(id));
    if (agents.length === 0) return this.check(ids);
    this.brought ??= this.broughtByAsker().catch((error: unknown) => {
      // Asked again with the next check.
      this.brought = undefined;
      throw error;
    });
    const brought = await this.brought;
    const theirs = new Set(
      agents.filter((id) => !brought.has(id) && !this.broughtNow.has(id)),
    );
    const asked = ids.filter((id) => !theirs.has(id));
    return asked.length === 0
      ? theirs
      : new Set([...theirs, ...(await this.check(asked))]);
  }

  /**
   * Asks about the sources named so far, `citations` among them, where that is due: at once for a new one, when `due`
   * or when `afresh` (nothing said before counts then), else now and then. Only new sources and `afresh` are waited
   * for: settles when that is answered, or after `waitMs`, with what is not known by then hidden until the answer
   * comes. Undefined when there is nothing to wait for.
   */
  refresh(
    citations: readonly unknown[],
    { afresh = false, due = false, waitMs = LIVE_WAIT_MS } = {},
  ): Promise<void> | undefined {
    let isNew = this.again;
    this.again = false;
    for (const id of recordsOf(citations)) {
      if (this.decisions.has(id)) continue;
      this.decisions.set(id, 'unverifiable');
      isNew = true;
    }
    const asking = [...this.decisions.keys()];
    if (asking.length === 0) return undefined;
    const waits = afresh || isNew;
    if (!waits && !due && this.now() - this.askedAt < ASK_AGAIN_MS)
      return undefined;
    this.askedAt = this.now();
    this.asked += 1;
    const turn = this.asked;
    const settle = (open: ReadonlySet<string> | null): void => {
      if (turn < this.heard) return;
      this.heard = turn;
      for (const id of asking) {
        this.decisions.set(
          id,
          open === null ? 'unverifiable' : open.has(id) ? 'shown' : 'denied',
        );
      }
    };
    if (afresh) settle(null);
    const limit = setTimeout(() => {
      settle(null);
    }, LAST_WAIT_MS);
    limit.unref();
    const answered = this.openOf(asking)
      .then(settle, () => {
        settle(null);
      })
      .finally(() => {
        clearTimeout(limit);
      });
    if (!waits) return undefined;
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, waitMs);
      void answered.then(() => {
        clearTimeout(timer);
        resolve();
      });
    });
  }

  /** Why `citation` is hidden now, or undefined when it is shown. */
  reason(citation: unknown): HiddenReason | undefined {
    if (citationSource(citation).kind === 'web') return undefined;
    const [id] = recordsOf([citation]);
    const decision = id === undefined ? undefined : this.decisions.get(id);
    return decision === 'shown' ? undefined : (decision ?? 'unverifiable');
  }

  /** Whether something a tool read is asked about and not confirmed; what was never asked is not. */
  hides(item: unknown): boolean {
    return recordsOf([item]).some((id) => {
      const decision = this.decisions.get(id);
      return decision !== undefined && decision !== 'shown';
    });
  }

  /** Whether every source asked about is confirmed. */
  confirmed(): boolean {
    return [...this.decisions.values()].every((d) => d === 'shown');
  }
}

/** The records of these citations; the asker's own live items are theirs and never asked about. */
const recordsOf = (citations: readonly unknown[]): string[] =>
  ownerSources(citations).flatMap((source) =>
    source.kind === 'live' ? [] : [source.recordId],
  );
