import { expect } from 'chai';
import { sourcesGivenAsRead } from '../../../src/modules/agent-harness/domain/admission';
import { HistoryMovedError } from '../../../src/modules/agent-harness/domain/errors';
import {
  broughtSources,
  joinSourcesGiven,
  MAX_READ_GIVEN,
  MAX_SOURCES_GIVEN,
  openedByAsker,
  parseSourcesGiven,
  readsDeleted,
  recordsBehindText,
  type SourcesGiven,
  sourcesGivenToOthers,
  sourcesGivenToRun,
  sourcesOfCopy,
  withPicksClosed,
  withSourcesLeft,
} from '../../../src/modules/agent-harness/domain/sources-given';

/** What an answer keeps of the sources of the earlier answers its run was given: all of them, or the first and unknown. */

const ids = (count: number, prefix = 'rec') => Array.from({ length: count }, (_, i) => `${prefix}-${i}`);

describe('the sources of the earlier answers an answer was given', () => {
  it('joins them once each; nothing given is an empty list, complete', () => {
    expect(joinSourcesGiven([])).to.deep.equal({ recordIds: [], complete: true });
    expect(
      joinSourcesGiven([
        { recordIds: ['b', 'a'], read: ['c', 'a'], complete: true },
        undefined,
        { recordIds: ['a'], urls: ['https://a.test'], picked: ['kb'], complete: true },
      ]),
    ).to.deep.equal({ recordIds: ['a', 'b'], urls: ['https://a.test'], picked: ['kb'], read: ['c'], complete: true });
  });

  it('an id stays counted only while no part says anything more of it, for a copy as well', () => {
    const counts: SourcesGiven = { recordIds: ['a'], read: ['b', 'c'], counted: ['b', 'c'], complete: true };
    const joined = joinSourcesGiven([counts, { recordIds: ['c'], complete: true }]);
    expect(joined).to.deep.equal({ recordIds: ['a', 'c'], read: ['b'], counted: ['b'], complete: true });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(joined)))).to.deep.equal(joined);
    expect(sourcesGivenToOthers(joined)).to.deep.equal({ recordIds: ['a', 'b', 'c'], counted: ['b'], complete: true });
    expect(joinSourcesGiven([counts, { recordIds: [], complete: false }])).to.not.have.property('counted');
  });

  it('what only a figure the asker was told rests on is told apart, also in a list that was cut, and counts for anyone else', () => {
    const tallies: SourcesGiven = { recordIds: ['a'], read: ['b', 'c', 'd'], tallied: ['b', 'c', 'd'], complete: true };
    const joined = joinSourcesGiven([tallies, { recordIds: ['c'], complete: true }, { recordIds: [], read: ['d'], counted: ['d'], complete: true }]);
    expect(joined).to.deep.equal({ recordIds: ['a', 'c'], read: ['b', 'd'], counted: ['d'], tallied: ['b'], complete: true });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(joined)))).to.deep.equal(joined);
    expect(sourcesGivenToOthers(joined)).to.deep.equal({ recordIds: ['a', 'b', 'c', 'd'], counted: ['b', 'd'], complete: true });
    expect(joinSourcesGiven([tallies, { recordIds: [], readCut: true, complete: true }])).to.deep.include({ tallied: ['b', 'c', 'd'], readCut: true });
    expect(withSourcesLeft({ recordIds: [], complete: true }, tallies)).to.deep.include({ read: ['a', 'b', 'c', 'd'], tallied: ['b', 'c', 'd'] });
    expect(sourcesGivenToRun(joined)).to.deep.equal({ recordIds: ['a', 'c', 'b', 'd'], tallied: ['b'], complete: true });
    expect(openedByAsker(joined)).to.deep.equal(['a', 'c', 'd']);
  });

  it('a list past its limit drops what was only tallied first', () => {
    const read = Array.from({ length: MAX_READ_GIVEN }, (_, i) => `r${i}`);
    const joined = joinSourcesGiven([{ recordIds: [], read, complete: true }, { recordIds: [], read: ['a', 'b'], tallied: ['a', 'b'], complete: true }]);
    expect([...(joined.read ?? [])].sort()).to.deep.equal([...read].sort());
    expect(joined).to.not.have.property('tallied');
    expect(joined.readCut).to.equal(true);
  });

  it('a deletion takes no text along that only a figure rests on it, whatever the lists say', () => {
    const sourcesRead = { recordIds: ['read', 'told'], tallied: ['told'], complete: true };
    for (const sourcesGiven of [undefined, { recordIds: [], complete: true }, { recordIds: ['told'], readCut: true, complete: true }]) {
      expect(recordsBehindText({ sourcesRead, sourcesGiven })).to.deep.equal(['read']);
      expect(readsDeleted({ sourcesRead, sourcesGiven }, new Set(['told']))).to.equal(false);
      expect(readsDeleted({ sourcesRead, sourcesGiven }, new Set(['read']))).to.equal(true);
    }
    // An earlier answer that only told a figure of a record says nothing more of it than one that counted it.
    const counts = { recordIds: ['x'], counted: ['x'], complete: true };
    expect(recordsBehindText({ sourcesRead: counts, sourcesGiven: { recordIds: [], read: ['x'], tallied: ['x'], complete: true } })).to.deep.equal([]);
    expect(recordsBehindText({ sourcesRead: counts, sourcesGiven: { recordIds: ['x'], complete: true } })).to.deep.equal(['x']);
  });

  it("another person's copy counts what the figures rest on as the answer's other readers did", () => {
    const row = { sourcesRead: { recordIds: ['a', 'b', 'c'], counted: ['a'], tallied: ['c'], complete: true }, sourcesGiven: { recordIds: [], read: ['d'], tallied: ['d'], complete: true } };
    expect(sourcesOfCopy(row, [])).to.deep.equal({
      sourcesRead: { recordIds: ['a', 'b', 'c'], counted: ['a', 'c'], complete: true },
      sourcesGiven: { recordIds: ['d'], counted: ['d'], complete: true },
    });
  });

  it('one that is incomplete leaves the whole incomplete', () => {
    expect(joinSourcesGiven([{ recordIds: ['a'], complete: true }, { recordIds: [], complete: false }]).complete).to.equal(false);
  });

  it('a list cut only by older answers given as text says so while every part does, and is stored with it', () => {
    const older: SourcesGiven = { recordIds: ['a'], readCut: true, olderText: true, complete: true };
    const whole = { recordIds: ['b'], complete: true };
    const both = joinSourcesGiven([older, whole, { recordIds: ['c'], readCut: true, allNamed: true, complete: true }]);
    expect(both).to.deep.equal({ recordIds: ['a', 'b', 'c'], readCut: true, olderText: true, complete: true });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(both)))).to.deep.equal(both);
    expect(withPicksClosed(both, [], ['kb'])).to.deep.equal({ ...both, unopened: ['kb'] });
    for (const [why, given] of Object.entries({
      'one cut for another reason': joinSourcesGiven([older, { recordIds: [], readCut: true, complete: true }]),
      'one that is not whole': joinSourcesGiven([older, { recordIds: [], complete: false }]),
      'more than are kept': joinSourcesGiven([older, { recordIds: ids(MAX_SOURCES_GIVEN + 1), complete: true }]),
      'more read than are kept': joinSourcesGiven([older, { recordIds: [], read: ids(MAX_READ_GIVEN + 1), complete: true }]),
      'an answer left': withSourcesLeft(whole, older),
      'a copy': sourcesGivenToOthers(older)!,
    })) {
      expect(given, why).to.not.have.property('olderText');
      expect(given.readCut === true || !given.complete, why).to.equal(true);
    }
    // One written since is not given unchecked, whatever the list says of older ones.
    expect(() => sourcesGivenAsRead({ sourcesGiven: older, sourcesGivenThrough: 1 } as never, [{ seq: 2 }])).to.throw(HistoryMovedError);
    expect(sourcesGivenToOthers({ ...older, read: ['r'] }, true)).to.deep.equal({ ...older, recordIds: ['a', 'r'] });
    expect(sourcesGivenToRun(older)).to.deep.equal({ recordIds: ['a'], complete: false });
  });

  it('past the cap the first are kept, and that is said; unknown to everyone else, and to all where something unnamed is among them', () => {
    expect(joinSourcesGiven([{ recordIds: ids(MAX_SOURCES_GIVEN), complete: true }]).complete).to.equal(true);
    const over = joinSourcesGiven([{ recordIds: ids(MAX_SOURCES_GIVEN + 1), read: ['x'], complete: true }]);
    expect(over).to.deep.equal({
      recordIds: ids(MAX_SOURCES_GIVEN + 1).sort().slice(0, MAX_SOURCES_GIVEN),
      read: ['x'],
      readCut: true,
      tooMany: true,
      complete: false,
    });
    // A file made of them still closes with those that are kept, the used ones first.
    expect(sourcesGivenToRun(over)).to.deep.equal({ recordIds: [...over.recordIds, 'x'], complete: false });
    // The next answer keeps saying so, beside what it can still name.
    const next = joinSourcesGiven([{ recordIds: [], readCut: true, tooMany: true, complete: false }, { recordIds: ['a'], complete: true }]);
    expect(next).to.deep.equal({ recordIds: ['a'], readCut: true, tooMany: true, complete: false });
    expect(joinSourcesGiven([over, { recordIds: ['a'], complete: true }])).to.include({ tooMany: true, complete: false });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(over)))).to.deep.equal(over);
    const others = sourcesGivenToOthers(over)!;
    expect(others).to.not.have.property('tooMany');
    expect(others.complete).to.equal(false);
    for (const parts of [
      [over, { recordIds: [], complete: false }],
      [{ recordIds: ids(MAX_SOURCES_GIVEN + 1), complete: false }],
    ])
      expect(joinSourcesGiven(parts)).to.not.have.property('tooMany');
  });

  it('too many that count for others only: unknown to others, still known to the asker', () => {
    const read = ids(MAX_READ_GIVEN + 1, 'read');
    const cut = joinSourcesGiven([{ recordIds: ['a'], read, complete: true }]);
    expect(cut).to.deep.equal({ recordIds: ['a'], read: read.sort().slice(0, MAX_READ_GIVEN), readCut: true, complete: true });
    expect(sourcesGivenToOthers(cut)).to.deep.equal({ recordIds: ['a', ...cut.read!].sort(), complete: false });
    // What the asker could open is kept before what they may not.
    const last = joinSourcesGiven([{ recordIds: [], read: [...read, 'zz'], mayLack: read, complete: true }]);
    expect(last.read).to.include('zz').and.have.length(MAX_READ_GIVEN);
    expect(last.mayLack).to.have.length(MAX_READ_GIVEN - 1);
  });

  it('something unnamed beside them drops none of what is named', () => {
    const joined = joinSourcesGiven([{ recordIds: [], read: ['r'], complete: true }, { recordIds: [], readCut: true, complete: true }]);
    expect(joined).to.deep.equal({ recordIds: [], read: ['r'], readCut: true, complete: true });
    expect(sourcesGivenToRun(joined)).to.deep.equal({ recordIds: ['r'], complete: false });
  });

  it('what the asker may not have been able to open is told apart, unless another answer shows that they could', () => {
    const agents = { recordIds: [], read: ['r'], mayLack: ['r'], complete: true };
    expect(sourcesGivenToRun(joinSourcesGiven([agents]))).to.deep.equal({ recordIds: ['r'], mayLack: ['r'], complete: true });
    for (const own of [{ recordIds: [], read: ['r'], complete: true }, { recordIds: ['r'], complete: true }])
      expect(sourcesGivenToRun(joinSourcesGiven([agents, own]))).to.deep.equal({ recordIds: ['r'], complete: true });
    expect(parseSourcesGiven(joinSourcesGiven([agents]))).to.deep.equal(agents);
    // An answer a regeneration leaves may be one they have lost.
    expect(sourcesGivenToRun(withSourcesLeft({ recordIds: ['a'], complete: true }, { recordIds: ['b'], complete: true }))).to.deep.equal({
      recordIds: ['a', 'b'],
      mayLack: ['b'],
      complete: true,
    });
  });

  it('a file is told that all is named where the AI backend said so, and only then; readers of the answer are not', () => {
    const code = { recordIds: ['a'], readCut: true as const, allNamed: true as const, complete: true };
    expect(sourcesGivenToRun(joinSourcesGiven([code]))).to.deep.equal({ recordIds: ['a'], complete: true });
    expect(parseSourcesGiven(joinSourcesGiven([code]))).to.deep.equal(code);
    expect(sourcesGivenToRun(joinSourcesGiven([code, { recordIds: [], readCut: true, complete: true }])).complete).to.equal(false);
    // Another person's next turn: the answers stay unconfirmed for them, a file of what they were shown does not.
    const others = sourcesGivenToOthers(code)!;
    expect(others.complete).to.equal(false);
    expect(sourcesGivenToRun(others).complete).to.equal(true);
    const many = joinSourcesGiven([{ ...code, recordIds: ids(MAX_SOURCES_GIVEN + 1) }]);
    expect(sourcesGivenToRun(many).complete).to.equal(false);
  });

  it('keeps what a service agent read by agent, for the chat; a copy for someone else asks nothing of the agent', () => {
    const joined = joinSourcesGiven([
      { recordIds: [], read: ['a'], asAgents: [{ agentKey: 'g', recordIds: ['a'] }], complete: true },
      { recordIds: [], read: ['a', 'b'], asAgents: [{ agentKey: 'g', recordIds: [], read: ['a', 'b'] }], complete: true },
    ]);
    expect(joined).to.deep.equal({ recordIds: [], read: ['a', 'b'], asAgents: [{ agentKey: 'g', recordIds: ['a'], read: ['b'] }], complete: true });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(joined)))).to.deep.equal(joined);
    expect(sourcesGivenToOthers(joined)).to.deep.equal({ recordIds: ['a', 'b'], complete: true });
    // One that can't be read is unknown, never none.
    expect(parseSourcesGiven({ ...joined, asAgents: [{ recordIds: ['a'] }] })?.complete).to.equal(false);
    // Too many to keep: the asker is judged by the chat's earlier answers.
    const over = joinSourcesGiven([{ recordIds: [], asAgents: [{ agentKey: 'g', recordIds: ids(MAX_SOURCES_GIVEN + 1) }], complete: true }]);
    expect(over).to.deep.equal({ recordIds: [], readCut: true, tooMany: true, complete: false });
  });

  it('an answer written after they were found is not given unchecked; the ones before it change nothing', () => {
    const sourcesGiven = { recordIds: ['a'], read: ['b'], complete: true };
    const read = [{ seq: 1 }, { seq: 2 }];
    const by = (over: Record<string, unknown>) => sourcesGivenAsRead({ sourcesGiven, sourcesGivenThrough: 2, ...over }, read);
    expect(by({})).to.equal(sourcesGiven);
    expect(() => by({ sourcesGivenThrough: 1 })).to.throw(HistoryMovedError);
    expect(() => by({ sourcesGivenThrough: 0 })).to.throw(HistoryMovedError);
    // The pinned turns are what its run gets; a command from before the check said how far it read is left as it is.
    expect(by({ pinnedHistory: [], sourcesGivenThrough: 0 })).to.equal(sourcesGiven);
    expect(by({ sourcesGivenThrough: undefined })).to.equal(sourcesGiven);
  });

  it('a run told of its earlier answers in any way but a whole and empty list was brought sources', () => {
    const brought = (sourcesGiven?: SourcesGiven) =>
      broughtSources({ input: { query: 'q', attachments: [], recordIds: [] }, sourcesGiven } as unknown as Parameters<typeof broughtSources>[0]);
    const none = { recordIds: [], complete: true };
    expect(brought()).to.equal(false);
    expect(brought(none)).to.equal(false);
    expect(brought({ ...none, picked: ['kb'] }), 'a filter only narrows a search').to.equal(false);
    // Enough for a reader to see the answer, not to say that it read nothing.
    for (const less of [{ readCut: true, olderText: true }, { readCut: true, allNamed: true }, { readCut: true }, { complete: false, tooMany: true }] as const)
      expect(brought({ ...none, ...less }), JSON.stringify(less)).to.equal(true);
    for (const named of [{ recordIds: ['a'] }, { read: ['a'] }, { urls: ['https://a.test'] }])
      expect(brought({ ...none, ...named }), JSON.stringify(named)).to.equal(true);
  });

  it('a copy for someone else is judged by all of it', () => {
    expect(sourcesGivenToOthers({ recordIds: ['a'], read: ['b'], complete: true })).to.deep.equal({ recordIds: ['a', 'b'], complete: true });
    expect(sourcesGivenToOthers(undefined)).to.equal(undefined);
  });

  it('a run is told every record of them, used or only read, and that not all are named', () => {
    expect(sourcesGivenToRun({ recordIds: ['b'], urls: ['https://a.test'], picked: ['kb'], read: ['a', 'b'], complete: true })).to.deep.equal({
      recordIds: ['b', 'a'],
      complete: true,
    });
    expect(sourcesGivenToRun({ recordIds: ['a'], readCut: true, complete: true })).to.deep.equal({ recordIds: ['a'], complete: false });
    expect(sourcesGivenToRun({ recordIds: ['a'], complete: false })).to.deep.equal({ recordIds: ['a'], complete: false });
  });

  it('a picked source closed to the asker as they asked: kept apart, and one like any other for everyone else', () => {
    const given = withPicksClosed({ recordIds: ['a'], complete: true }, ['kb', 'kb-2'], ['kb']);
    expect(given).to.deep.equal({ recordIds: ['a'], unopened: ['kb'], complete: true });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(given)))).to.deep.equal(given);
    expect(sourcesGivenToOthers(given)).to.deep.equal({ recordIds: ['a'], picked: ['kb'], complete: true });
    // Open to one of the turns: it counts.
    expect(joinSourcesGiven([given, { recordIds: [], picked: ['kb'], complete: true }])).to.deep.equal({ recordIds: ['a'], picked: ['kb'], complete: true });
    // Asked for again, and open by now: the mark of the earlier turn is not this one's.
    expect(withPicksClosed(given, ['kb'], [])).to.deep.equal({ recordIds: ['a'], complete: true });
    expect(joinSourcesGiven([{ recordIds: [], unopened: ids(MAX_SOURCES_GIVEN + 1), complete: true }]).tooMany).to.equal(true);
    expect(parseSourcesGiven({ recordIds: [], unopened: [1], complete: true })?.complete).to.equal(false);
  });

  it('says one of them was reached by a memory, also joined, left by a regenerate, kept for others or read back', () => {
    const told = { recordIds: ['a'], memories: true as const, complete: true };
    const none = { recordIds: ['b'], complete: true };
    for (const given of [joinSourcesGiven([none, told]), withSourcesLeft(none, told), sourcesGivenToOthers(told), parseSourcesGiven(told)])
      expect(given?.memories).to.equal(true);
    expect(joinSourcesGiven([none])).to.not.have.property('memories');
  });

  it('none stored is not known, an empty list is; a malformed one is incomplete', () => {
    for (const none of [undefined, null]) expect(parseSourcesGiven(none)).to.equal(undefined);
    expect(parseSourcesGiven({ recordIds: [], complete: true })).to.deep.equal({ recordIds: [], complete: true });
    for (const bad of [{}, 'x', { recordIds: [1], complete: true }, { recordIds: [''], complete: true }])
      expect(parseSourcesGiven(bad)?.complete, JSON.stringify(bad)).to.equal(false);
  });
});
