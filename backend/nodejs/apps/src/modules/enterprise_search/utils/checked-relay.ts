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

type Json = Record<string, unknown>;

const isPlain = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/** One relayed frame that names an answer's sources. */
interface CitingFrame {
  citations: unknown[];
  /** The closing state of an answer: no word of it comes after. */
  last: boolean;
  /** `confirmed`: every source the run read is known and open to the asker now. */
  text(records: OwnerRecords, confirmed: boolean): string;
}

/** `frame` read as one that names sources; undefined for any other. */
function citing(frame: string): CitingFrame | undefined {
  const [head = '', ...rest] = frame.split('\ndata: ');
  const type = head.replace('event: ', '');
  const isDelta = type === 'STATE_DELTA' && frame.includes('"/citations"');
  const isLast = type === 'STATE_SNAPSHOT' && frame.includes('"final":true');
  if (!isDelta && !isLast) return undefined;
  // The relay wrote it: one line of JSON.
  const body = JSON.parse(rest.join('\ndata: ')) as Json;
  const written = (next: Json): string =>
    `${head}\ndata: ${JSON.stringify(next)}\n\n`;
  if (isDelta) {
    const ops = body.delta as Json[];
    const lists = ops.flatMap((op) =>
      op.path === '/citations' && Array.isArray(op.value)
        ? (op.value as unknown[])
        : [],
    );
    return {
      citations: lists,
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
  const citations = Array.isArray(snapshot.citations)
    ? (snapshot.citations as unknown[])
    : [];
  return {
    citations,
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
 * them now (`LiveSources`). A frame that has to wait for the check holds back those after it, never for long.
 */
export class CheckedRelay {
  private waiting = 0;
  private tail: Promise<void> = Promise.resolve();
  private readonly records: OwnerRecords;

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
      const cited = citing(frame);
      if (cited === undefined) {
        plain += frame;
        continue;
      }
      this.pass(plain);
      plain = '';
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
          cited.text(
            this.records,
            read?.complete === true && sources.confirmed(),
          ),
        check,
      );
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

  private pass(text: string): void {
    if (text !== '') this.put(() => text);
  }

  private put(text: () => string, check?: Promise<void>): void {
    if (this.waiting === 0 && check === undefined) {
      this.write(text());
      return;
    }
    this.waiting += 1;
    this.tail = this.tail
      .then(() => check)
      .then(() => {
        this.waiting -= 1;
        this.write(text());
      });
  }
}
