/**
 * Who may work on a custom source push at once. Places are counted in this
 * process's memory: nothing is shared between processes, so none is needed
 * outside it, and a process that dies takes its places with it.
 *
 * The connectors service counts its own the same way
 * (`connectors/sources/custom_source/places.py`); both run the cases in
 * `contracts/custom-source/places-cases.json`.
 */
import { INGEST_LIMITS } from './limits';

export type PlaceKind = 'normal' | 'urgent' | 'upload';

export interface PlaceCaps {
  process: number;
  org: number;
  source: number;
  /** Of `process`, kept for urgent calls: one at a time for an org, on top of its own limit. */
  urgent: number;
  upload: number;
  /** Of `upload`, for one org. */
  orgUpload: number;
  /** Requests of one org that may wait for a place; one more is refused at once. */
  waiting: number;
  /** Of `waiting`, only for urgent calls, so that ordinary requests cannot fill it. */
  urgentWaiting: number;
}

const WAITING = { waiting: 16, urgentWaiting: 4 };

export const WORKING_CAPS: PlaceCaps = {
  process: INGEST_LIMITS.requestsInFlightPerProcess,
  org: INGEST_LIMITS.requestsInFlightPerOrg,
  source: INGEST_LIMITS.requestsInFlight,
  urgent: 2,
  upload: INGEST_LIMITS.uploadRequestsInFlight,
  orgUpload: 2,
  ...WAITING,
};

/** Held while a body is read, which Node does before it has a working place. */
export const READING_CAPS: PlaceCaps = {
  process: INGEST_LIMITS.readingPlacesPerProcess,
  org: INGEST_LIMITS.readingPlacesPerOrg,
  source: INGEST_LIMITS.readingPlacesPerOrg,
  urgent: 2,
  upload: INGEST_LIMITS.readingPlacesPerProcess,
  orgUpload: INGEST_LIMITS.readingPlacesPerOrg,
  ...WAITING,
};

/** State and problem reads need no working place, and have this limit of their own. */
export const STATE_READ_CAPS: PlaceCaps = { ...WORKING_CAPS, urgent: 0 };

export const PLACE_WAIT_MS = 5_000;

const MAX_RETRY_AFTER_SECONDS = 30;
/** Orgs and sources whose last turn is remembered; a forgotten one counts as never served. */
const MAX_REMEMBERED = 10_000;

export interface Ticket {
  readonly org: string;
  /** The org and the source: one org cannot use up another's source by naming it. */
  readonly source: string;
  readonly kind: PlaceKind;
  readonly arrived: number;
  kept: boolean;
  granted?: () => void;
}

/** The rule itself, with no clock: who holds a place and who gets the next one. */
export class PlaceRule {
  private readonly held = new Set<Ticket>();
  private readonly queue = new Set<Ticket>();
  private readonly orgServed = new Map<string, number>();
  private readonly sourceServed = new Map<string, number>();
  /** Turns in kept places, apart: an org that sends only urgent calls must not count as never served. */
  private readonly keptServed = new Map<string, number>();
  private turn = 0;
  private arrivals = 0;

  constructor(private readonly caps: PlaceCaps) {}

  request(org: string, source: string, kind: PlaceKind): Ticket {
    const ticket: Ticket = {
      org,
      source: `${org}\n${source}`,
      kind,
      arrived: ++this.arrivals,
      kept: false,
    };
    // Refused before it is queued, so that a flood costs no scan of the queue.
    if (this.placeFor(ticket) === null && this.listIsFull(ticket)) {
      return ticket;
    }
    this.queue.add(ticket);
    this.dispatch();
    return ticket;
  }

  /** Gives a place back, or stops waiting for one. Returns who got a place. */
  release(ticket: Ticket): Ticket[] {
    const removed = this.held.delete(ticket) || this.queue.delete(ticket);
    return removed ? this.dispatch() : [];
  }

  holds(ticket: Ticket): boolean {
    return this.held.has(ticket);
  }

  /** False for a ticket that holds a place, and for one refused because too many of its org wait. */
  waits(ticket: Ticket): boolean {
    return this.queue.has(ticket);
  }

  /** By how many of the org's own requests wait: what others do is not told. */
  retryAfterSeconds(org: string): number {
    let waiting = 0;
    for (const ticket of this.queue) if (ticket.org === org) waiting += 1;
    return Math.min(MAX_RETRY_AFTER_SECONDS, 1 + Math.floor(waiting / 4));
  }

  private listIsFull({ org, source, kind }: Ticket): boolean {
    // A source may always queue one removal, so that another source's cannot shut it out.
    if (
      kind === 'urgent' &&
      ![...this.queue].some((o) => o.kind === 'urgent' && o.source === source)
    ) {
      return false;
    }
    const { waiting, urgentWaiting } = this.caps;
    let all = 0;
    let ordinary = 0;
    for (const other of this.queue) {
      if (other.org !== org) continue;
      all += 1;
      if (other.kind !== 'urgent') ordinary += 1;
    }
    return (
      all >= waiting ||
      (kind !== 'urgent' && ordinary >= waiting - urgentWaiting)
    );
  }

  private placeFor(ticket: Ticket): 'kept' | 'ordinary' | null {
    let kept = 0;
    let orgKept = false;
    let all = 0;
    let org = 0;
    let source = 0;
    let uploads = 0;
    let orgUploads = 0;
    for (const other of this.held) {
      if (other.kept) {
        kept += 1;
        orgKept ||= other.org === ticket.org;
        continue;
      }
      all += 1;
      if (other.org === ticket.org) org += 1;
      if (other.source === ticket.source) source += 1;
      if (other.kind === 'upload') {
        uploads += 1;
        if (other.org === ticket.org) orgUploads += 1;
      }
    }
    if (ticket.kind === 'urgent' && kept < this.caps.urgent && !orgKept) {
      return 'kept';
    }
    const free =
      all < this.caps.process - this.caps.urgent &&
      org < this.caps.org &&
      source < this.caps.source &&
      (ticket.kind !== 'upload' ||
        (uploads < this.caps.upload && orgUploads < this.caps.orgUpload));
    return free ? 'ordinary' : null;
  }

  /**
   * A kept place first: among those, by the turns in kept places. Else by the
   * other turns. Both times the org and in it the source served longest ago,
   * and last whoever asked first.
   */
  private next(): { ticket: Ticket; kept: boolean } | null {
    let best: { ticket: Ticket; kept: boolean; rank: number[] } | null = null;
    for (const ticket of this.queue) {
      const place = this.placeFor(ticket);
      if (place === null) continue;
      const rank =
        place === 'kept'
          ? [
              0,
              this.keptServed.get(ticket.org) ?? 0,
              this.keptServed.get(ticket.source) ?? 0,
              ticket.arrived,
            ]
          : [
              1,
              this.orgServed.get(ticket.org) ?? 0,
              this.sourceServed.get(ticket.source) ?? 0,
              ticket.arrived,
            ];
      if (!best || isBefore(rank, best.rank)) {
        best = { ticket, kept: place === 'kept', rank };
      }
    }
    return best;
  }

  private dispatch(): Ticket[] {
    const granted: Ticket[] = [];
    for (let found = this.next(); found !== null; found = this.next()) {
      const { ticket, kept } = found;
      this.queue.delete(ticket);
      ticket.kept = kept;
      this.held.add(ticket);
      this.turn += 1;
      // A removal in a kept place does not cost the source its turn.
      if (kept) {
        remember(this.keptServed, ticket.org, this.turn);
        remember(this.keptServed, ticket.source, this.turn);
      } else {
        remember(this.orgServed, ticket.org, this.turn);
        remember(this.sourceServed, ticket.source, this.turn);
      }
      granted.push(ticket);
      ticket.granted?.();
    }
    return granted;
  }
}

/** Ranks have one length and differ at the latest in the arrival number. */
const isBefore = (a: number[], b: number[]): boolean => {
  for (const [index, value] of a.entries()) {
    if (value !== b[index]) return value < (b[index] ?? 0);
  }
  return false;
};

const remember = (
  map: Map<string, number>,
  key: string,
  turn: number,
): void => {
  map.delete(key);
  map.set(key, turn);
  if (map.size <= MAX_REMEMBERED) return;
  const [oldest] = map.keys();
  if (oldest !== undefined) map.delete(oldest);
};

export class PlacesBusy extends Error {
  constructor(readonly retryAfterSeconds: number) {
    super('No place is free');
  }
}

export class Places {
  private readonly rule: PlaceRule;

  constructor(
    caps: PlaceCaps,
    private readonly waitMs = PLACE_WAIT_MS,
  ) {
    this.rule = new PlaceRule(caps);
  }

  /**
   * Resolves with the function that gives the place back; call it in `finally`.
   * Rejects with `PlacesBusy` after the wait, or at once when too many of the org
   * wait; with the signal's reason when the caller goes away first.
   */
  take(
    org: string,
    source: string,
    kind: PlaceKind,
    signal?: AbortSignal,
  ): Promise<() => void> {
    signal?.throwIfAborted();
    const ticket = this.rule.request(org, source, kind);
    const release = (): void => {
      this.rule.release(ticket);
    };
    if (this.rule.holds(ticket)) return Promise.resolve(release);
    if (!this.rule.waits(ticket)) {
      return Promise.reject(new PlacesBusy(this.rule.retryAfterSeconds(org)));
    }

    return new Promise((resolve, reject) => {
      const stop = (): void => {
        clearTimeout(timer);
        signal?.removeEventListener('abort', gone);
        ticket.granted = undefined;
      };
      const give = (reason: Error): void => {
        stop();
        release();
        reject(reason);
      };
      const gone = (): void => {
        give(signal?.reason as Error);
      };
      const timer = setTimeout(() => {
        const retryAfter = this.rule.retryAfterSeconds(org);
        give(new PlacesBusy(retryAfter));
      }, this.waitMs);
      ticket.granted = (): void => {
        stop();
        resolve(release);
      };
      signal?.addEventListener('abort', gone, { once: true });
    });
  }
}
