import { expect } from 'chai';
import {
  joinSourcesGiven,
  MAX_READ_GIVEN,
  MAX_SOURCES_GIVEN,
  parseSourcesGiven,
  sourcesGivenToOthers,
} from '../../../src/modules/agent-harness/domain/sources-given';

/** What an answer keeps of the sources of the earlier answers its run was given: all of them, or none and unknown. */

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

  it('one that is incomplete leaves the whole incomplete', () => {
    expect(joinSourcesGiven([{ recordIds: ['a'], complete: true }, { recordIds: [], complete: false }]).complete).to.equal(false);
  });

  it('past the cap none is kept, and that is said; unknown to everyone else, and to all where something unnamed is among them', () => {
    expect(joinSourcesGiven([{ recordIds: ids(MAX_SOURCES_GIVEN), complete: true }]).complete).to.equal(true);
    expect(joinSourcesGiven([{ recordIds: ids(MAX_SOURCES_GIVEN + 1), complete: true }])).to.deep.equal({
      recordIds: [],
      readCut: true,
      tooMany: true,
      complete: false,
    });
    const over = joinSourcesGiven([{ recordIds: ids(MAX_SOURCES_GIVEN + 1), complete: true }]);
    // The next answer keeps saying so, beside what it can still name.
    expect(joinSourcesGiven([over, { recordIds: ['a'], complete: true }])).to.deep.equal({ recordIds: ['a'], readCut: true, tooMany: true, complete: false });
    expect(parseSourcesGiven(JSON.parse(JSON.stringify(over)))).to.deep.equal(over);
    expect(sourcesGivenToOthers(over)).to.deep.equal({ recordIds: [], complete: false });
    for (const parts of [
      [over, { recordIds: [], complete: false }],
      [{ recordIds: ids(MAX_SOURCES_GIVEN + 1), complete: false }],
    ])
      expect(joinSourcesGiven(parts)).to.not.have.property('tooMany');
  });

  it('too many that count for others only: unknown to others, still known to the asker', () => {
    const cut = joinSourcesGiven([{ recordIds: ['a'], read: ids(MAX_READ_GIVEN + 1, 'read'), complete: true }]);
    expect(cut).to.deep.equal({ recordIds: ['a'], readCut: true, complete: true });
    expect(sourcesGivenToOthers(cut)).to.deep.include({ recordIds: ['a'], complete: false });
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

  it('a copy for someone else is judged by all of it', () => {
    expect(sourcesGivenToOthers({ recordIds: ['a'], read: ['b'], complete: true })).to.deep.equal({ recordIds: ['a', 'b'], complete: true });
    expect(sourcesGivenToOthers(undefined)).to.equal(undefined);
  });

  it('none stored is not known, an empty list is; a malformed one is incomplete', () => {
    for (const none of [undefined, null]) expect(parseSourcesGiven(none)).to.equal(undefined);
    expect(parseSourcesGiven({ recordIds: [], complete: true })).to.deep.equal({ recordIds: [], complete: true });
    for (const bad of [{}, 'x', { recordIds: [1], complete: true }, { recordIds: [''], complete: true }])
      expect(parseSourcesGiven(bad)?.complete, JSON.stringify(bad)).to.equal(false);
  });
});
