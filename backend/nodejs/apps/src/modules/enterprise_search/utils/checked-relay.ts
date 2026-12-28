import { Logger } from '../../../libs/services/logger.service';
import {
  LAST_WAIT_MS,
  type LiveSources,
} from '../../agent-harness/projection/live-sources';
import { CitationAccess } from '../../agent-harness/projection/citation-access';
import {
  OwnerRecords,
  RunReads,
} from '../../agent-harness/projection/owner-records';
import type { LiveAnswerSnapshot } from '../services/conversation/turn/turn-extension';
import type { StreamRelay } from './relay-events';
import { parseSourcesRead } from '../../agent-harness/domain/sources-read';

const logger = Logger.getInstance({ service: 'Checked relay' });

type Json = Record<string, unknown>;

const isPlain = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/** One relayed frame that names an answer's sources. */
interface CitingFrame {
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
 * Writes a turn's relayed frames to its asker, in order, with no source in them their chat would not count as open to
 * them now (`LiveSources`). A frame that has to wait for the check holds back those after it, never for long; one that
 * can't be made is left out, and those after it still go.
 */
export class CheckedRelay {
  private waiting = 0;
  private tail: Promise<void> = Promise.resolve();
  private readonly records: OwnerRecords;
  /** The citations the AI backend named last. */
  private named: readonly unknown[] = [];
  /** Which of them the last frame written showed; undefined when none was. */
  private shownOf: string | undefined;

  constructor(
    private readonly write: (text: string) => void,
    /** None: every frame goes out as it came. */
    private readonly sources?: LiveSources,
  ) {
    this.records = new OwnerRecords(
      sources ?? CitationAccess.denyRecords(),
      new RunReads(),
    );
  }

  /** `said`: what the run told the server alone of what it read, as `frames` were relayed. */
  send(frames: string, said: Pick<StreamRelay, 'read' | 'asAgent'>): void {
    const { sources } = this;
    if (frames === '') return;
    if (sources === undefined) {
      this.write(frames);
      return;
    }
    let plain = '';
    for (const frame of frames.split(/(?<=\n\n)/)) {
      try {
        const cited = citing(frame, this.named);
        if (cited === undefined) {
          plain += frame;
          continue;
        }
        this.pass(plain);
        plain = '';
        this.named = cited.citations;
        const read = cited.last ? parseSourcesRead(said.read) : undefined;
        const named = [
          ...cited.citations,
          ...(read?.recordIds ?? []).map((recordId) => ({
            metadata: { recordId },
          })),
        ];
        if (said.asAgent || read?.asAgent === true) sources.readAsAgent(named);
        const check = sources.refresh(
          named,
          cited.last ? { afresh: true, waitMs: LAST_WAIT_MS } : {},
        );
        this.put(
          () =>
            cited.last
              ? cited.text(
                  this.records,
                  read?.complete === true && sources.confirmed(),
                )
              : this.copy(frame, cited),
          check,
        );
      } catch (error: unknown) {
        logLeftOut(error);
      }
    }
    this.pass(plain);
  }

  /** `copy` with the sources the frames name now: the same rule for the asker's other tabs. */
  shown<T extends LiveAnswerSnapshot>(copy: T): T {
    const { citations } = copy;
    if (this.sources === undefined || citations === undefined) return copy;
    const items = citations.items.filter(
      (item) => (this.records.citations([item]) as unknown[])[0] === item,
    );
    return items.length === citations.items.length
      ? copy
      : { ...copy, citations: { ...citations, items } };
  }

  /** Runs `step` once every frame sent before it is written: at once when none waits. */
  after(step: () => void): void {
    if (this.waiting === 0) step();
    else void this.tail.then(step);
  }

  /** Settles once every frame sent so far is written. */
  written(): Promise<void> {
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
    if (text !== '') this.put(() => text);
  }

  private put(text: () => string, check?: Promise<void>): void {
    if (this.waiting === 0 && check === undefined) {
      this.out(text);
      return;
    }
    this.waiting += 1;
    // It never rejects: the end of the stream waits for it.
    this.tail = this.tail
      .then(() => check)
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
      this.write(text());
    } catch (error: unknown) {
      logLeftOut(error);
    }
  }
}
