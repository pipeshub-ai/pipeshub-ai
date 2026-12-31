import { Logger } from '../../../libs/services/logger.service';
import {
  LAST_WAIT_MS,
  type LiveSources,
  TAKE_BACK,
} from '../../agent-harness/projection/live-sources';
import { CitationAccess } from '../../agent-harness/projection/citation-access';
import {
  OwnerRecords,
  RunReads,
} from '../../agent-harness/projection/owner-records';
import type { LiveAnswerSnapshot } from '../services/conversation/turn/turn-extension';
import { CHAT_ERROR_MESSAGES } from './chat-error-messages';
import type { StreamRelay } from './relay-events';
import type { SourcesGiven } from '../../agent-harness/domain/sources-given';
import {
  parseSourcesRead,
  readByAsker,
} from '../../agent-harness/domain/sources-read';

const logger = Logger.getInstance({ service: 'Checked relay' });

type Json = Record<string, unknown>;

const isPlain = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/** One relayed frame that names an answer's sources. */
interface CitingFrame {
  runId: unknown;
  citations: unknown[];
  /** It leaves out its citations: they are those of the copy before it. */
  repeats: boolean;
  /** The closing state of an answer: no word of it comes after. */
  last: boolean;
  /** `confirmed`: every source the run read is known and open to the asker now. */
  text(records: OwnerRecords, confirmed: boolean): string;
}

/** The citations of a frame, none for no value. Throws for anything but a list: its sources can't be checked. */
function listOf(value: unknown): unknown[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) throw new TypeError('Citations are not a list');
  return value as unknown[];
}

/** A frame that can't be read or made is left out; its error's message may quote it, so only the kind is logged. */
function logLeftOut(error: unknown): void {
  logger.warn('Left out a frame whose sources could not be checked', {
    errorType: error instanceof Error ? error.name : typeof error,
  });
}

/**
 * `frame` read as one that names sources; undefined for any other. Throws when it names some and can't be read. A
 * numbered copy of the answer without citations names `before`, the last ones: the AI backend sends only changes.
 */
function citing(
  frame: string,
  before: readonly unknown[],
): CitingFrame | undefined {
  const [head = '', ...rest] = frame.split('\ndata: ');
  const type = head.replace('event: ', '');
  const names = type === 'STATE_DELTA' && frame.includes('"/citations"');
  const repeats =
    type === 'STATE_DELTA' &&
    !names &&
    before.length > 0 &&
    frame.includes('"/normalizedAnswer"');
  const isDelta = names || repeats;
  if (!isDelta && type !== 'STATE_SNAPSHOT') return undefined;
  // The relay wrote it: one line of JSON.
  const body = JSON.parse(rest.join('\ndata: ')) as Json;
  const written = (next: Json): string =>
    `${head}\ndata: ${JSON.stringify(next)}\n\n`;
  if (isDelta) {
    const sent = body.delta as Json[];
    const ops: Json[] = repeats
      ? [{ op: 'replace', path: '/citations', value: before }, ...sent]
      : sent;
    const lists = ops.flatMap((op) =>
      op.path === '/citations' ? listOf(op.value) : [],
    );
    return {
      runId: body.runId,
      citations: lists,
      repeats,
      last: false,
      text: (records) =>
        written({
          ...body,
          delta: ops.map((op) =>
            op.path === '/citations'
              ? { ...op, value: records.citations(op.value) }
              : op,
          ),
        }),
    };
  }
  const { snapshot } = body;
  if (!isPlain(snapshot) || snapshot.final !== true) return undefined;
  return {
    runId: body.runId,
    citations: listOf(snapshot.citations),
    repeats: false,
    last: true,
    text: (records, confirmed) => {
      const { parts: _parts, ...bare } = snapshot;
      return written({
        ...body,
        // Its steps name what they read, so they wait for the saved answer unless all of it is confirmed.
        snapshot: {
          ...(confirmed ? snapshot : bare),
          ...('citations' in snapshot && {
            citations: records.citations(snapshot.citations),
          }),
        },
      });
    },
  };
}

/**
 * The frames that hold nothing a model wrote or a tool found, a tool's result, which waits for its own check, and the
 * final state, whose sources are checked afresh. Every other one waits as the model's words do, a new kind too, and so
 * do a step's name and a status, which can hold a label the model chose or a tool's own message.
 */
const WORDLESS =
  /^event: (HEARTBEAT|RUN_STARTED|RUN_FINISHED|TEXT_MESSAGE_START|TEXT_MESSAGE_END|REASONING_START|REASONING_MESSAGE_START|REASONING_MESSAGE_END|REASONING_END|TOOL_CALL_END|TOOL_CALL_RESULT)\n/;

/** What comes between a tool's result and the words, as a retry's notice does: these still get their own check. */
const PROGRESS = /^event: (STATE_SNAPSHOT|status)\n/;

/** What is left of `frames` once a source of the answer was lost: that the stream lives, and that its run failed. */
function withoutWords(frames: string): string {
  return frames
    .split(/(?<=\n\n)/)
    .map((frame) => {
      if (frame.startsWith('event: HEARTBEAT\n')) return frame;
      if (!frame.startsWith('event: RUN_ERROR\n')) return '';
      const [head = '', ...rest] = frame.split('\ndata: ');
      const { type, runId, parentRunId, code } = JSON.parse(
        rest.join('\ndata: '),
      ) as Json;
      if (parentRunId !== undefined) return '';
      // The failure's own words may quote what the run read.
      const error = { type, runId, code, message: CHAT_ERROR_MESSAGES.failed };
      return `${head}\ndata: ${JSON.stringify(error)}\n\n`;
    })
    .join('');
}

/**
 * Writes a turn's relayed frames to its asker, in order, with no source in them their chat would not count as open to
 * them now (`LiveSources`). A frame that has to wait for the check holds back those after it, never for long; one that
 * can't be made is left out, and those after it still go.
 *
 * Once a source the run read, cited or was given is lost to them (`LiveSources.lost`), no word of the answer goes out any
 * more: the turn's own last frame brings the saved answer as the chat shows it.
 *
 * While no check can say what is open, frames wait in order, but for the heartbeat; with no answer by the turn's end
 * they are left out, as they are once too much waits (`LiveSources.passes`, `holdsBack`).
 */
export class CheckedRelay {
  private waiting = 0;
  private tail: Promise<void> = Promise.resolve();
  private readonly records: OwnerRecords;
  /** What the run last said its tools read so far. */
  private heard: unknown;
  /** What the next frame waits for beside its own check. */
  private hold: Promise<void> | undefined;
  /** The last frame's sources the browser has, as they came. */
  private cited?: { runId: unknown; citations: unknown[] };
  /** The citations the AI backend named last. */
  private named: readonly unknown[] = [];
  /** Which of them the last frame written showed; undefined when none was. */
  private shownOf: string | undefined;

  constructor(
    private readonly write: (text: string) => void,
    /** None: every frame goes out as it came. */
    private readonly sources?: LiveSources,
    /** Called once a source is lost: what others were told of the answer goes now, not with the next frame. */
    private readonly onLost: () => void = () => undefined,
  ) {
    this.records = new OwnerRecords(
      sources ?? CitationAccess.denyRecords(),
      new RunReads(),
    );
    sources?.onLost(() => {
      this.sayLost();
      this.onLost();
    });
  }

  /** What the run was given as the chat's history, before its first frame. */
  given(sourcesGiven: SourcesGiven | undefined): void {
    if (this.sources?.watchGiven(sourcesGiven) === true) this.sources.brought();
  }

  /** The turn has ended: nothing is asked about it any more. */
  close(): void {
    this.sources?.close();
  }

  /** The last thing said of a lost answer: the places of the sources it named, those lost empty, and that it goes. */
  private sayLost(): void {
    this.put(() => {
      const { cited } = this;
      const frame = {
        type: 'STATE_DELTA',
        runId: cited?.runId,
        delta: [
          ...(cited === undefined
            ? []
            : [
                {
                  op: 'replace',
                  path: '/citations',
                  value: this.records.citations(cited.citations),
                },
              ]),
          TAKE_BACK,
        ],
      };
      this.write(`event: STATE_DELTA\ndata: ${JSON.stringify(frame)}\n\n`);
      return '';
    });
  }

  /** Whether the run said that its tools read something new. */
  private readsMore(
    sources: LiveSources,
    said: Pick<StreamRelay, 'readSoFar'>,
  ): boolean {
    if (said.readSoFar === undefined || said.readSoFar === this.heard)
      return false;
    this.heard = said.readSoFar;
    const read = parseSourcesRead(said.readSoFar);
    if (read === undefined) return false;
    const ids = readByAsker(read);
    return read.asAgent === true
      ? sources.watchAsAgent(ids)
      : sources.watch(ids);
  }

  /** `said`: what the run told the server alone of what it read, as `frames` were relayed. */
  send(
    frames: string,
    said: Pick<StreamRelay, 'read' | 'readSoFar' | 'asAgent'>,
  ): void {
    const { sources } = this;
    if (frames === '') return;
    if (sources === undefined) {
      this.write(frames);
      return;
    }
    let plain = '';
    // One check for all a chunk brought, until a word of it comes between.
    let brought = this.readsMore(sources, said);
    if (brought) sources.brought();
    for (const frame of frames.split(/(?<=\n\n)/)) {
      try {
        if (sources.isPaused && frame.startsWith('event: HEARTBEAT\n')) {
          this.write(frame);
          continue;
        }
        const cited = citing(frame, this.named);
        if (!WORDLESS.test(frame) && cited?.last !== true) {
          brought = false;
          const wait = sources.ready(!PROGRESS.test(frame));
          if (wait !== undefined) {
            this.pass(plain);
            plain = '';
            this.hold = wait;
          }
        }
        if (cited === undefined) {
          // What a tool found reached the model: it waits for a check from after it, as the words after it do.
          if (frame.startsWith('event: TOOL_CALL_RESULT\n')) {
            if (!brought) sources.brought();
            brought = true;
            this.pass(plain);
            plain = '';
            this.hold = sources.answered() ?? this.hold;
          }
          plain += frame;
          continue;
        }
        this.pass(plain);
        plain = '';
        this.named = cited.citations;
        const read = cited.last ? parseSourcesRead(said.read) : undefined;
        const named = [
          ...cited.citations,
          ...readByAsker(read).map((recordId) => ({
            metadata: { recordId },
          })),
        ];
        if (said.asAgent || read?.asAgent === true) sources.readAsAgent(named);
        const check = sources.refresh(
          named,
          cited.last ? { afresh: true, waitMs: LAST_WAIT_MS } : {},
        );
        this.put(
          () => {
            const text = cited.last
              ? cited.text(
                  this.records,
                  read?.complete === true && sources.confirmed(),
                )
              : this.copy(frame, cited);
            if (!sources.lost) this.cited = cited;
            return text;
          },
          check,
          frame.length,
        );
      } catch (error: unknown) {
        this.named = [];
        logLeftOut(error);
      }
    }
    this.pass(plain);
  }

  /** `copy` with the sources the frames name now: the same rule for the asker's other tabs. */
  shown<T extends LiveAnswerSnapshot>(copy: T): T {
    const { citations } = copy;
    if (this.sources?.silenced === true)
      return {
        ...copy,
        answer: '',
        ...(copy.steps !== undefined && { steps: [] }),
        ...(citations !== undefined && {
          citations: { settledLength: 0, items: [] },
        }),
      };
    if (this.sources === undefined || citations === undefined) return copy;
    const items = citations.items.filter(
      (item) => (this.records.citations([item]) as unknown[])[0] === item,
    );
    return items.length === citations.items.length
      ? copy
      : { ...copy, citations: { ...citations, items } };
  }

  /** Whether something sent still waits, so that `after` does too. */
  get isWaiting(): boolean {
    return this.waiting > 0 || this.sources?.isPaused === true;
  }

  /** Runs `step` once every frame sent before it is written: at once when none waits. */
  after(step: () => void): void {
    if (!this.isWaiting) step();
    else void this.tail.then(() => this.sources?.passes()).then(step);
  }

  /** The turn is over: settles once every frame sent so far is written, or left out when no check answered. */
  written(): Promise<void> {
    this.sources?.end();
    return this.tail;
  }

  /** A numbered copy with its sources; one that repeats them goes as it came while the same ones are open. */
  private copy(frame: string, cited: CitingFrame): string {
    if (!cited.repeats) this.shownOf = undefined;
    const shown = this.records.citations(cited.citations) as unknown[];
    const shownOf = shown.map((c, i) => c === cited.citations[i]).join();
    if (shownOf === this.shownOf) return frame;
    const text = cited.text(this.records, false);
    this.shownOf = shownOf;
    return text;
  }

  private pass(text: string): void {
    if (text !== '') this.put(() => text, undefined, text.length);
  }

  private put(text: () => string, asked?: Promise<void>, size = 0): void {
    const { hold } = this;
    this.hold = undefined;
    const check = hold === undefined ? asked : hold.then(() => asked);
    if (
      this.waiting === 0 &&
      check === undefined &&
      this.sources?.isPaused !== true
    ) {
      this.out(text);
      return;
    }
    this.sources?.holdsBack(size);
    const mark = this.sources?.mark;
    this.waiting += 1;
    // It never rejects: the end of the stream waits for it.
    this.tail = this.tail
      .then(() => check)
      .then(() => this.sources?.passes(mark))
      .then(
        () => {
          this.waiting -= 1;
          this.out(text);
        },
        (error: unknown) => {
          this.waiting -= 1;
          logLeftOut(error);
        },
      );
  }

  private out(text: () => string): void {
    try {
      const made = text();
      const frames =
        this.sources?.silenced === true ? withoutWords(made) : made;
      if (frames !== '') this.write(frames);
    } catch (error: unknown) {
      logLeftOut(error);
    }
  }
}
