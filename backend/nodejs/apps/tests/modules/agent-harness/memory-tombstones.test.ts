/** ADR-MEM-03 D4: a tombstone names what was deleted without its words, by the same key ADR-MEM-02's check uses. */
import { expect } from 'chai';
import {
  memoryKey,
  tombstoneFor,
  tombstoneIdOf,
} from '../../../src/modules/agent-harness/domain/memory-tombstones';

const fact = { ownerId: 'alice', scope: 'user' as const, sessionId: null, content: 'Is the CTO of PipesHub.' };

describe('ADR-MEM-03 D4: memory tombstones', () => {
  it('the key sets aside case, spacing, quotes and sentence punctuation, never a name\'s symbols', () => {
    // The same pairs as ADR-MEM-02's `_key` (test_mem02_incidental_facts.py).
    expect(memoryKey('  "The user uses C++!"  ')).to.equal(memoryKey('the user uses c++'));
    expect(memoryKey('The user uses C#.')).to.not.equal(memoryKey('The user uses C++.'));
    expect(memoryKey('The user uses Node.js.')).to.equal('the user uses node.js');
    expect(memoryKey('The user uses Java.')).to.not.equal(memoryKey('The user uses JavaScript.'));
  });

  it('one id per owner, scope and conversation; never the text; none for an agent memory', () => {
    const id = tombstoneIdOf(fact)!;
    expect(id).to.match(/^[0-9a-f]{64}$/);
    expect(tombstoneIdOf({ ...fact, content: 'is the cto of pipeshub' })).to.equal(id);
    expect(tombstoneIdOf({ ...fact, ownerId: 'bob' })).to.not.equal(id);
    expect(tombstoneIdOf({ ...fact, scope: 'session', sessionId: 'ses-1' })).to.not.equal(id);
    expect(tombstoneIdOf({ ...fact, scope: 'session', sessionId: 'ses-2' })).to.not.equal(
      tombstoneIdOf({ ...fact, scope: 'session', sessionId: 'ses-1' }),
    );
    expect(tombstoneIdOf({ ...fact, scope: 'agent' })).to.equal(null);
    const tombstone = tombstoneFor({ ...fact, orgId: 'o1' }, 7)!;
    expect(JSON.stringify(tombstone)).to.not.include('CTO');
    expect(tombstone).to.deep.include({ orgId: 'o1', ownerId: 'alice', scope: 'user', sessionId: null, buriedAt: 7 });
  });
});
