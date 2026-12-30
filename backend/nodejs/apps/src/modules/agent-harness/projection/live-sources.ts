import type { CitationDecision, HiddenReason } from './citation-access';
import { citationSource } from './citation-source';
import { LIVE_RECORD_ID_PREFIX } from './citation-source';
import { ownerSources, type SourceAccess } from './owner-records';
import type { SourcesGiven } from '../domain/sources-given';
import {
  bindOrgContext,
  detachedInterval,
} from '../../../libs/context/orgContext';
import { bindKnowledgeLimit } from '../../../libs/context/request-context';

const ADDRESS = 'address:';

/** The page at `url`, which names no record, as one of the `recordIds` a check is asked about. */
export const addressSource = (url: string): string => `${ADDRESS}${url}`;

/** The address `source` stands for; undefined for a record id. */
export const addressOf = (source: string): string | undefined =>
  source.startsWith(ADDRESS) ? source.slice(ADDRESS.length) : undefined;

/** What a check said of the records it was asked about. One it could not say is in none of the sets. */
export interface OwnSources {
  open: ReadonlySet<string>;
  /** Said not to be open: not accessible or no longer there, never which of the two. */
  denied: ReadonlySet<string>;
}

/**
 * Which of these records count as open to a person now for an answer of their own, as their chat judges it (the
 * conversation module's check).
 */
export type OwnSourceCheck = (asked: {
  orgId: string;
  userId: string;
  /** Record ids, and pages by their address (`addressSource`). */
  recordIds: readonly string[];
  /**
   * The clock's own checks, and those after one that failed: whether they fail is not held against the organization's other reads, and while its checks
   * keep failing no more than one record is asked about.
   */
  again?: true;
}) => Promise<OwnSources>;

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
/**
 * While an answer is written, all it is known to rest on is asked about again this often, whether it says anything or
 * not. That is 12 checks a minute for each open stream or panel of it, each one call for all its sources; what is new to
 * the answer, the first words after it, the end of a reply and each read from the start ask beside that.
 */
export const ASK_AGAIN_MS = 5000;
/** While checks get no answer the clock asks less and less often, down to this: 2 a minute for each open stream. */
export const MAX_ASK_AGAIN_MS = 30_000;
/**
 * What may wait for a check in one open stream, in characters: at most double, as what a check has just covered is no
 * longer counted while it is written. A run can write for long, and many may read it.
 */
export const MAX_PAUSED = 256 * 1024;
/** Tells the page to take back all it shows of a running answer, its steps included: a source of it was lost. */
export const TAKE_BACK = {
  op: 'add',
  path: '/answerHidden',
  value: { redacted: true, reason: 'no_longer_accessible' },
} as const;
/**
 * Looks at the request a job belongs to again and again, whatever the job does meanwhile, one look at a time, until
 * `look` says that nothing more is to come of it.
 */
export const watchRequestAgain = (
  enqueue: (step: () => Promise<void>) => void,
  look: () => Promise<boolean>,
): NodeJS.Timeout => {
  let looking = false;
  const timer = detachedInterval(
    () => {
      if (looking) return;
      looking = true;
      enqueue(async () => {
        if (await look()) clearInterval(timer);
        looking = false;
      });
    },
    ASK_AGAIN_MS,
    { name: 'job-request' },
  );
  return timer;
};
/** The first words after a tool's result go out on a check that started at most this long ago. */
const FIRST_WORDS_MS = 1000;

/** Settles with `work`, or after `ms` when that takes longer. */
const within = (work: Promise<unknown>, ms: number): Promise<void> =>
  new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    void work.then(() => {
      clearTimeout(timer);
      resolve();
    });
  });

/**
 * What the asker of an answer being written can open of its sources: a source is in a frame only once the check has
 * said it is open. Until then, and when nothing can say it, its place is empty; the saved answer fills it in. One
 * already shown stays while it is asked about again, until that is answered or took too long.
 *
 * What the run read or was given counts as well, cited or not (`watch`): once a check says that any source of the
 * answer is not open to the asker, the answer is `lost` and its stream says nothing more of it. A check that fails, takes
 * too long or leaves a source out loses nothing, but no word goes out after it (`passes`) until a check of everything
 * has answered: the words wait, in order. One still missing when the run ends says no more of the answer (`silenced`).
 * A read from the answer's start (`confirm`) is `held` until a check has said that all of it is open.
 */
export class LiveSources implements SourceAccess {
  /** By record id: an answer cites a record under more than one source key. */
  private readonly decisions = new Map<string, CitationDecision>();
  private readonly asAgent = new Set<string>();
  /** What the asker brought themselves, once a service agent's reads have to be told from it. */
  private askersOwn: Promise<ReadonlySet<string>> | undefined;
  private readonly broughtNow = new Set<string>();
  /** Whose read a source already asked about was is said anew: it is asked about at once. */
  private again = false;
  private asked = 0;
  /** The check last heard of: the answer to one from before it says nothing any more. */
  private heard = 0;
  private askedAt = 0;
  /** What the run read as its asker or was given. */
  private readonly watched = new Set<string>();
  /** What the run read as a service agent, cited or not. */
  private readonly agentRead = new Set<string>();
  private isLost = false;
  private timer: NodeJS.Timeout | null = null;
  /** The clock's last check, or the one that followed it at once, while it is still out. */
  private asking: Promise<void> | undefined;
  private closed = false;
  private told: () => void = () => undefined;
  /** A read from the start waits for a check that says all of it is open. */
  private isHeld = false;
  /** It rests on something no check can decide: a check of the rest never says that all of it is open. */
  private isUnnamed = false;
  private toldOpen: () => void = () => undefined;
  /** Something new reached the model, and no word came after it yet. */
  private opens = false;
  /** A frame that leaves the check to those words has had its own (`ready`): a tool can send any number of them. */
  private hasState = false;
  /**
   * The last check did not say of every source whether it is open. Until one does, none counts for the organization's
   * breaker: one slow answer is one failure, however often it asks.
   */
  private unanswered = false;
  /** The last check got no whole answer: words wait until one of everything does. */
  private isUnsure = false;
  private hasEnded = false;
  /**
   * Set while what the answer rests on is not all known (`unread`): reads the rest, or rejects. A failure told
   * from outside puts `missed` past every check begun by then, one of a check's own read up to that check. Only a check
   * no older than `missed` clears this and ends the pause, in whatever order those that are out together come back.
   */
  private readRest: (() => Promise<void>) | undefined;
  /** How many whole checks in a row got no answer: the clock asks less often with each (`ASK_AGAIN_MS`). */
  private misses = 0;
  private missedAt = 0;
  /** The newest check that got no answer, and the newest of everything that did. */
  private missed = 0;
  private answeredAll = 0;
  /**
   * How often something new came, during a pause or not; how much of that the last check of everything was asked about,
   * and the last one that answered (none since a check got no answer: -1). A pause ends only with nothing uncovered.
   */
  private came = 0;
  private askedTo = 0;
  private coveredTo = -1;
  /** The characters that ever waited for a check, those that no longer do, and whether what waits grew past `MAX_PAUSED`. */
  private heldBack = 0;
  private letGo = 0;
  private isLeftOut = false;
  /** Those who wait for that answer, each with its `mark`. */
  private waiting: Array<{ mark: number; resolve: () => void }> = [];
  /** The newest check of everything since then. */
  private newest?: { at: number; failed: boolean; answered: Promise<void> };

  private readonly check: (
    recordIds: readonly string[],
    again?: true,
  ) => Promise<OwnSources>;

  private readonly broughtByAsker: () => Promise<ReadonlySet<string>>;

  /**
   * Made in the asker's request: every check, the clock's too, is held to the sources that request's token may reach
   * and reads as that request does.
   */
  constructor(
    check: (recordIds: readonly string[], again?: true) => Promise<OwnSources>,
    broughtByAsker: () => Promise<ReadonlySet<string>> = () =>
      Promise.reject(new Error('Nothing can say what the asker brought')),
    private readonly now: () => number = () => Date.now(),
  ) {
    this.check = bindOrgContext(bindKnowledgeLimit(check));
    this.broughtByAsker = bindOrgContext(broughtByAsker);
  }

  /**
   * `items` were read as a service agent: its users read what it found, so they are not the asker's to have lost, but
   * for what the asker brought and for what the answer rests on as the asker's own besides (`watch`).
   */
  readAsAgent(items: readonly unknown[]): void {
    for (const id of recordsOf(items)) {
      if (this.decisions.has(id) && !this.asAgent.has(id)) this.again = true;
      this.asAgent.add(id);
    }
  }

  /** Records the run read as a service agent, cited or not. Whether one of them is new. */
  watchAsAgent(recordIds: readonly string[]): boolean {
    let isNew = false;
    for (const id of recordIds) {
      if (id === '' || id.startsWith(LIVE_RECORD_ID_PREFIX)) continue;
      isNew ||= !this.agentRead.has(id);
      this.agentRead.add(id);
      this.asAgent.add(id);
    }
    if (isNew) this.came += 1;
    return isNew;
  }

  /** The asker brought these files or records while the answer was written. */
  bringsNow(files: readonly unknown[]): void {
    for (const file of files) {
      const id = (file as { recordId?: unknown } | null)?.recordId;
      if (typeof id !== 'string' || id === '') continue;
      if (this.asAgent.has(id) && !this.broughtNow.has(id)) {
        this.again = true;
        this.came += 1;
      }
      this.broughtNow.add(id);
    }
  }

  /** What the check says of `ids`; what a service agent read that is not the asker's in any way counts as open. */
  private async sayOf(
    ids: readonly string[],
    repeated?: true,
  ): Promise<OwnSources> {
    const agents = ids.filter(
      (id) => this.asAgent.has(id) && !this.watched.has(id),
    );
    if (agents.length === 0) return this.askCheck(ids, repeated);
    this.askersOwn ??= this.broughtByAsker().catch((error: unknown) => {
      // Asked again with the next check.
      this.askersOwn = undefined;
      throw error;
    });
    const brought = await this.askersOwn;
    const theirs = new Set(
      agents.filter((id) => !brought.has(id) && !this.broughtNow.has(id)),
    );
    const asked = ids.filter((id) => !theirs.has(id));
    if (asked.length === 0) return { open: theirs, denied: new Set() };
    const said = await this.askCheck(asked, repeated);
    return { ...said, open: new Set([...theirs, ...said.open]) };
  }

  private askCheck(
    ids: readonly string[],
    repeated?: true,
  ): Promise<OwnSources> {
    return repeated === true ? this.check(ids, true) : this.check(ids);
  }

  /** A check said that a source of the answer is not open to its asker: true from then on. */
  get lost(): boolean {
    return this.isLost;
  }

  /** No word of the answer goes out any more: a source was lost, too much waited for a check, or the run ended with none. */
  get silenced(): boolean {
    return this.isLost || this.isLeftOut || (this.isUnsure && this.hasEnded);
  }

  /** What comes waits for a check that answers (`passes`). */
  get isPaused(): boolean {
    return this.isUnsure && !this.hasEnded && !this.silenced && !this.held;
  }

  /**
   * `size` more characters wait for a check. Past `MAX_PAUSED` nothing waits any longer: what did is left out, nothing
   * more is asked, and the run's end brings the saved answer.
   */
  holdsBack(size: number): void {
    if (!this.isPaused) return;
    this.heldBack += size;
    if (this.heldBack - this.letGo > MAX_PAUSED) this.leaveOut();
  }

  /** What waits is left out, and all that comes before the run's end; a run that goes on after all shows no word again. */
  leaveOut(): void {
    this.isLeftOut = true;
    this.stop();
    this.goOn();
  }

  /** Where a frame that comes now stands: a check that starts later is asked about all it can hold. */
  get mark(): number {
    return this.came;
  }

  /**
   * What the next frame waits for while no check can say what is open: a check of everything that answers, a source
   * lost or the run's end. With its `mark`, a check that was asked about all that came before it is enough, so a run
   * that goes on reading doesn't hold it back. Undefined when it may go. A read that is `held` shows nothing anyway.
   */
  passes(mark = Infinity): Promise<void> | undefined {
    if (!this.isPaused || mark <= this.coveredTo) return undefined;
    return new Promise((resolve) => {
      this.waiting.push({ mark, resolve });
    });
  }

  /** The run has ended: nobody waits for a check any more. */
  end(): void {
    this.hasEnded = true;
    this.goOn();
  }

  private goOn(): void {
    const { waiting } = this;
    this.waiting = [];
    this.letGo = this.heldBack;
    for (const { resolve } of waiting) resolve();
  }

  /** A check answered that was asked about the first `came` things: what waits for no more than those goes on. */
  private covers(came: number, heldBack: number): void {
    this.coveredTo = Math.max(this.coveredTo, came);
    this.letGo = Math.max(this.letGo, heldBack);
    const { waiting } = this;
    this.waiting = waiting.filter(({ mark }) => mark > this.coveredTo);
    for (const { mark, resolve } of waiting)
      if (mark <= this.coveredTo) resolve();
  }

  /** `told` runs once, when the answer is lost while its stream is open, as the request that asked to be told. */
  onLost(told: () => void): void {
    this.told = bindOrgContext(bindKnowledgeLimit(told));
  }

  /** Nothing of the answer may be shown yet: no check has said since `confirm` that all it rests on is open. */
  get held(): boolean {
    return this.isHeld && !this.isLost;
  }

  /** `told` runs when a check ends what `held` a read, as the request that asked to be told. */
  onOpen(told: () => void): void {
    this.toldOpen = bindOrgContext(bindKnowledgeLimit(told));
  }

  /**
   * The check a read from the start makes before it repeats what was said so far. Like a finished answer's, one that
   * fails or takes longer than `waitMs` shows nothing: the read is `held`, and the clock goes on asking.
   */
  async confirm(
    citations: readonly unknown[] = [],
    waitMs = LAST_WAIT_MS,
  ): Promise<void> {
    this.isHeld = true;
    const asked = this.refresh(citations, { afresh: true, waitMs });
    if (asked === undefined) this.isHeld = this.isUnnamed;
    await asked;
  }

  /**
   * What the answer rests on is not all known: a read from the start is `held`, and told to read again (`onOpen`) by
   * the clock, once nothing that is known stands in its way.
   */
  doubt(): void {
    this.isHeld = true;
    this.start();
  }

  /**
   * What an answer already shown rests on is not all known, as a journal could not be read: a check that gets no answer.
   * What comes waits (`passes`), and every check calls `read` first, now and then by the clock, until it no longer
   * rejects. A `held` read is made again as a whole instead (`doubt`).
   */
  unread(read: () => Promise<void>): void {
    if (this.closed || this.held || this.silenced || this.hasEnded) return;
    // A check already out knows nothing of the rest.
    this.missed = this.asked + 1;
    if (this.readRest !== undefined && this.isUnsure) return;
    this.readRest = bindOrgContext(bindKnowledgeLimit(read));
    this.isUnsure = true;
    this.coveredTo = -1;
    void this.askAgain();
  }

  /** What the check says of `ids`, once all that the answer rests on is known. */
  private async readAndSay(
    read: () => Promise<void>,
    ids: readonly string[],
  ): Promise<OwnSources> {
    const turn = this.asked;
    try {
      await read();
    } catch (error) {
      // Another check's read may have succeeded since this one began: what is out since then says nothing either.
      this.missed = Math.max(
        this.missed,
        this.readRest === undefined ? this.asked + 1 : turn,
      );
      this.readRest ??= read;
      throw error;
    }
    if (this.missed <= turn) this.readRest = undefined;
    return ids.length === 0
      ? { open: new Set(), denied: new Set() }
      : this.sayOf(ids, true);
  }

  private open(): void {
    this.isHeld = false;
    if (!this.closed) this.toldOpen();
  }

  /** What it rests on is not all named, and never will be: a read from the start stays `held`. */
  leaveUnnamed(): void {
    this.isUnnamed = true;
  }

  get unnamed(): boolean {
    return this.isUnnamed;
  }

  /** The stream has ended: nothing is asked by the clock any more. */
  close(): void {
    this.closed = true;
    this.stop();
    this.end();
  }

  /** Records the run read, or was given. Whether one of them is new. */
  watch(recordIds: readonly string[]): boolean {
    const before = this.watched.size;
    for (const id of recordIds)
      if (id !== '' && !id.startsWith(LIVE_RECORD_ID_PREFIX))
        this.watched.add(id);
    const isNew = this.watched.size > before;
    if (isNew) this.came += 1;
    return isNew;
  }

  /**
   * What the run was given as the chat's history; not what its asker may never have been able to open. Of the sources
   * picked as filters it names those of earlier questions, and any the run searches beside those its own question
   * stores. A stored pick of its own question that the run read nothing from is judged with the saved answer only.
   * A list that is incomplete for another reason than its length leaves the answer unconfirmed for its asker too.
   */
  watchGiven(given: SourcesGiven | undefined): boolean {
    if (given?.complete === false && given.tooMany !== true)
      this.leaveUnnamed();
    return this.watch([
      ...(given?.recordIds ?? []),
      ...(given?.picked ?? []),
      ...(given?.urls ?? []).map(addressSource),
    ]);
  }

  /**
   * Something new reached the model: a tool's result, or what the run was given. The next words can hold it, so they
   * wait for a check from after it (`ready`). It starts now, beside the model's thinking, unless the caller makes one.
   */
  brought(asks = true): void {
    this.opens = true;
    this.hasState = false;
    this.came += 1;
    this.newest = undefined;
    if (asks) void this.checkAll();
  }

  /**
   * What the next words wait for: the first ones after `brought`, once, for a check that started no longer than
   * `FIRST_WORDS_MS` ago. After one that fails or takes too long they wait on (`passes`). Undefined when there is
   * nothing to wait for. `isWords` false: a progress state, which can hold a tool's own message. The first one after
   * `brought` waits as they do and leaves the check to them; a later one goes on the clock's check, as later words do.
   */
  ready(isWords = true): Promise<void> | undefined {
    if (!this.opens) return undefined;
    if (isWords) this.opens = false;
    else if (this.hasState) return undefined;
    this.hasState = true;
    const { newest } = this;
    return newest !== undefined &&
      !newest.failed &&
      this.now() - newest.at <= FIRST_WORDS_MS
      ? within(newest.answered, LAST_WAIT_MS)
      : this.checkAll();
  }

  /** What a tool's result itself waits for: the check that started with it, which the next words may use as well. */
  answered(): Promise<void> | undefined {
    return this.opens && this.newest !== undefined
      ? within(this.newest.answered, LAST_WAIT_MS)
      : undefined;
  }

  /** One check of everything the answer is known to rest on, started now. Undefined when there is nothing to ask. */
  private checkAll(again?: true): Promise<void> | undefined {
    const all = this.all();
    if (this.isLost || this.isLeftOut) return undefined;
    if (all.length === 0 && this.readRest === undefined) return undefined;
    // In a pause only the clock asks, however much the run goes on to read.
    if (this.isPaused && again !== true) return undefined;
    this.start();
    return within(this.ask(all, { again }), LAST_WAIT_MS);
  }

  private start(): void {
    if (this.timer !== null || this.closed || this.isLost) return;
    this.timer = detachedInterval(
      () => {
        if (this.asking !== undefined || this.now() < this.askAt()) return;
        const asked = this.askAgain();
        if (asked === undefined && this.held && !this.isUnnamed) this.open();
      },
      ASK_AGAIN_MS,
      { name: 'live-sources' },
    );
  }

  /** One check of everything, beside which the clock asks nothing for as long as it is waited for. */
  private askAgain(): Promise<void> | undefined {
    const asked = this.checkAll(true);
    this.asking = asked;
    void asked?.then(() => {
      if (this.asking === asked) this.asking = undefined;
    });
    return asked;
  }

  /** When the clock may ask again: after each check in a row that got no answer it waits twice as long, to a limit. */
  private askAt(): number {
    if (this.misses < 2) return 0;
    return (
      this.askedAt +
      Math.min(ASK_AGAIN_MS * 2 ** (this.misses - 1), MAX_ASK_AGAIN_MS)
    );
  }

  private stop(): void {
    if (this.timer !== null) clearInterval(this.timer);
    this.timer = null;
  }

  private judge({ denied }: OwnSources): void {
    if (this.isLost) return;
    this.isLost = [...denied].some(
      (id) =>
        this.decisions.has(id) ||
        this.agentRead.has(id) ||
        this.watched.has(id),
    );
    if (!this.isLost) return;
    this.stop();
    this.goOn();
    if (!this.closed) this.told();
  }

  /** What the answer named. */
  private named(): string[] {
    return [...this.decisions.keys()];
  }

  /** Everything the answer is known to rest on, for one check. */
  all(): string[] {
    return [...new Set([...this.named(), ...this.watched, ...this.agentRead])];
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
    if (isNew) this.came += 1;
    const waits = afresh || isNew;
    // A new source is waited for on the words' way out: its check asks for no more than the answer names.
    const whole = afresh || !isNew;
    const asking = whole ? this.all() : this.named();
    if (asking.length === 0 || this.isLost) return undefined;
    if (this.isLeftOut && !this.hasEnded) return undefined;
    if (this.isPaused && !afresh) return undefined;
    this.start();
    if (!waits && !due && this.now() - this.askedAt < ASK_AGAIN_MS)
      return undefined;
    const answered = this.ask(asking, { afresh, whole });
    return waits ? within(answered, waitMs) : undefined;
  }

  /** One check of `asking` (`whole`: of everything); settles when it is answered, or can't be. */
  private ask(
    asking: readonly string[],
    {
      afresh = false,
      whole = true,
      again,
    }: { afresh?: boolean; whole?: boolean; again?: true } = {},
  ): Promise<void> {
    this.askedAt = this.now();
    this.asked += 1;
    if (whole) this.askedTo = this.came;
    const turn = this.asked;
    const { came, heldBack } = this;
    const settle = (found: OwnSources | null): void => {
      // Late for what is shown, not for a source lost: a newer check may not have asked about that one.
      if (found !== null && turn < this.heard) this.judge(found);
      if (turn < this.heard) return;
      this.heard = turn;
      for (const id of asking) {
        if (!this.decisions.has(id)) continue;
        this.decisions.set(
          id,
          found?.open.has(id) === true
            ? 'shown'
            : found?.denied.has(id) === true
              ? 'denied'
              : 'unverifiable',
        );
      }
      if (found === null) return;
      this.judge(found);
      if (!this.held || this.isUnnamed || !whole || came !== this.came) return;
      if (!asking.every((id) => found.open.has(id))) return;
      this.open();
    };
    if (afresh) settle(null);
    const check = {
      at: this.now(),
      failed: false,
      answered: Promise.resolve(),
    };
    let hasMissed = false;
    const miss = (): void => {
      this.unanswered = true;
      if (turn > this.answeredAll) {
        this.isUnsure = true;
        this.coveredTo = -1;
      }
      this.missed = Math.max(this.missed, turn);
      // Those that were out together are one miss.
      if (whole && !hasMissed && check.at >= this.missedAt) {
        this.misses += 1;
        this.missedAt = this.now();
      }
      hasMissed = true;
    };
    const limit = setTimeout(() => {
      miss();
      settle(null);
    }, LAST_WAIT_MS);
    limit.unref();
    const { readRest } = this;
    const answer =
      readRest !== undefined
        ? this.readAndSay(readRest, asking)
        : this.sayOf(
            asking,
            again === true || this.unanswered ? true : undefined,
          );
    check.answered = answer
      .then(
        (found) => {
          this.unanswered = asking.some(
            (id) => !found.open.has(id) && !found.denied.has(id),
          );
          if (this.unanswered) miss();
          else if (whole && turn >= this.missed) {
            this.answeredAll = Math.max(this.answeredAll, turn);
            this.misses = 0;
            // What came while it was out is asked or read about before anything goes on, unless it names nothing.
            this.isUnsure &&=
              this.readRest !== undefined ||
              (came !== this.came && this.all().length > 0);
          }
          settle(found);
          if (!this.isUnsure) this.goOn();
          else if (whole && !this.unanswered && turn === this.answeredAll) {
            // What it had to read first may name more than it was asked about.
            if (readRest === undefined) this.covers(came, heldBack);
            // One for all that came meanwhile, so never more than the run reads.
            if (this.askedTo < this.came) void this.askAgain();
          }
        },
        () => {
          miss();
          check.failed = true;
          settle(null);
        },
      )
      .finally(() => {
        clearTimeout(limit);
      });
    if (whole) this.newest = check;
    return check.answered;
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
