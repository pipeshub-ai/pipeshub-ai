/**
 * CHAT-01 (Node half): a chat record is made only of conversation reads. The chat-records module imports nothing but
 * the conversation repository's types its own domain and the part registry's helpers, and calls only the repository's four reads, so nothing it
 * does can write a conversation, or reach the shared records collection, the graph or the records pipeline.
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import { expect } from 'chai';

const SRC = join(__dirname, '../../../src/modules/agent-harness');
const read = (rel: string): string => readFileSync(join(SRC, rel), 'utf8');
const importsOf = (text: string): string[] =>
  [...text.matchAll(/from\s+'([^']+)'/g)].map((m) => m[1]!);

describe('chat records are conversation reads only (CHAT-01)', () => {
  it('the module imports only the conversation repository types and its own domain', () => {
    expect(importsOf(read('application/chat-records.ts'))).to.deep.equal([
      '../../../libs/repositories/conversation/types',
      '../domain/chat-records',
      '../domain/memory-parts',
      // CHAT-4: the org's policy and the owner's switch, as port types only.
      '../ports/memory-store',
    ]);
    expect(importsOf(read('domain/chat-records.ts'))).to.deep.equal([
      '../../../libs/repositories/conversation/types',
      './memory-parts',
    ]);
  });

  it('it calls only the repository reads its store type names', () => {
    const text = read('application/chat-records.ts');
    const calls = new Set([...text.matchAll(/this\.conversations\.(\w+)/g)].map((m) => m[1]!));
    expect([...calls].sort()).to.deep.equal(['currentPartVersions', 'currentSessionStates', 'findHarnessSession', 'listMessages']);
    expect(text).to.match(/Pick<\s*ConversationRepository,\s*\| 'findHarnessSession'\s*\| 'listMessages'\s*\| 'currentPartVersions'\s*\| 'currentSessionStates'\s*>/);
  });

  it('the scan catches a write (negative control)', () => {
    const tampered = `${read('application/chat-records.ts')}\nvoid this.conversations.setSharing;`;
    const calls = new Set([...tampered.matchAll(/this\.conversations\.(\w+)/g)].map((m) => m[1]!));
    expect(calls.has('setSharing')).to.equal(true);
  });
});
