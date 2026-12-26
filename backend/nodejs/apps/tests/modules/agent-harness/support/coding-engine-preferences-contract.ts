/**
 * ENGPICK: what every `CodingEnginePreferences` store must do. Runs against
 * the in-memory store (`coding-engine-preferences.test.ts`) and the user and
 * org documents (`coding-engine-preferences.mongo.itest.ts`) and the harness rows on PostgreSQL
 * (`engine-choices.pg.itest.ts`).
 */
import { expect } from 'chai';
import type { CodingEnginePreferences } from '../../../../src/modules/agent-harness/ports/coding-engines';
import type {
  PersonalAgentMemoryOptIns,
  PersonalMemoryChoice,
} from '../../../../src/modules/agent-harness/ports/memory-store';

export interface PreferencesWorld {
  store: CodingEnginePreferences & PersonalMemoryChoice & PersonalAgentMemoryOptIns;
  orgId: string;
  /** Two members of `orgId`. */
  users: [string, string];
  /** A member of another org. */
  stranger: { orgId: string; userId: string };
  /** A live conversation of `orgId`, made fresh for each call. */
  session: () => Promise<string>;
}

/** What a chat's hand-over leaves of its choices, on both stores: no repository, twice over; other chats keep theirs. */
export async function handOverClearsRepository(
  { store, orgId, users: [bob, ann], session }: Omit<PreferencesWorld, 'stranger'>,
  transfer: (sessionId: string, from: string, to: string) => Promise<string[]>,
): Promise<void> {
  const [moved, kept, none] = [await session(), await session(), await session()];
  const chosenBy = (name: string) => ({ url: `https://github.com/acme/${name}`, toolsetInstanceId: `ti-${name}` });
  for (const sessionId of [moved, kept]) {
    await store.writeSession(orgId, sessionId, 'codex');
    await store.writeSessionRepository(orgId, sessionId, chosenBy('bob'));
  }
  expect(await transfer(moved, ann, bob), 'not hers to hand over').to.deep.equal([]);
  expect(await store.readSessionRepository(orgId, moved)).to.deep.equal(chosenBy('bob'));

  expect(await transfer(moved, bob, ann)).to.deep.equal([moved]);
  expect(await store.readSessionRepository(orgId, moved)).to.equal(null);
  expect(await store.readSession(orgId, moved)).to.equal('codex');
  expect(await store.readSessionRepository(orgId, kept)).to.deep.equal(chosenBy('bob'));
  await store.writeSessionRepository(orgId, moved, chosenBy('ann'));
  expect(await store.readSessionRepository(orgId, moved)).to.deep.equal(chosenBy('ann'));

  // Back with its first owner: not the choice of the one between.
  expect(await transfer(moved, ann, bob)).to.deep.equal([moved]);
  expect(await store.readSessionRepository(orgId, moved)).to.equal(null);
  expect(await transfer(none, bob, ann), 'a chat with no choices').to.deep.equal([none]);
  expect(await store.readSessionRepository(orgId, none)).to.equal(null);
}

export function describeCodingEnginePreferencesContract(
  name: string,
  make: () => Promise<PreferencesWorld>,
): void {
  describe(`CodingEnginePreferences contract: ${name}`, () => {
    let world: PreferencesWorld;
    beforeEach(async () => {
      world = await make();
    });

    it('CP-1: nothing stored reads as no choice, no org default and automatic hand-off on', async () => {
      expect(await world.store.read(world.orgId, world.users[0])).to.deep.equal({
        user: null,
        org: null,
        orgAutoRoute: true,
      });
    });

    it('CP-4 (DEEPROUTE): the org turns automatic hand-off off and on, for that org only', async () => {
      await world.store.writeOrgAutoRoute(world.orgId, false);
      expect((await world.store.read(world.orgId, world.users[1])).orgAutoRoute).to.equal(false);
      const { orgId, userId } = world.stranger;
      expect((await world.store.read(orgId, userId)).orgAutoRoute).to.equal(true);
      await world.store.writeOrgAutoRoute(world.orgId, true);
      expect((await world.store.read(world.orgId, world.users[0])).orgAutoRoute).to.equal(true);
    });

    it('CP-2: a person’s choice is theirs alone; null clears it back to the org default', async () => {
      await world.store.writeUser(world.orgId, world.users[0], 'codex');
      expect((await world.store.read(world.orgId, world.users[0])).user).to.equal('codex');
      expect((await world.store.read(world.orgId, world.users[1])).user).to.equal(null);
      await world.store.writeUser(world.orgId, world.users[0], 'none');
      expect((await world.store.read(world.orgId, world.users[0])).user).to.equal('none');
      await world.store.writeUser(world.orgId, world.users[0], null);
      expect((await world.store.read(world.orgId, world.users[0])).user).to.equal(null);
    });

    it('CP-3: the org default is read by every member of that org only; null clears it', async () => {
      await world.store.writeOrg(world.orgId, 'opencode');
      expect((await world.store.read(world.orgId, world.users[1])).org).to.equal('opencode');
      const { orgId, userId } = world.stranger;
      expect((await world.store.read(orgId, userId)).org).to.equal(null);
      await world.store.writeOrg(world.orgId, null);
      expect((await world.store.read(world.orgId, world.users[0])).org).to.equal(null);
    });

    it("CP-5 (WP114-FU-ERASE): a person's erasure removes their choice only, once", async () => {
      const [me, colleague] = world.users;
      await world.store.writeUser(world.orgId, me, 'codex');
      await world.store.writeUser(world.orgId, colleague, 'opencode');
      await world.store.writeOrg(world.orgId, 'claude_code');
      expect(await world.store.eraseUser(world.orgId, me)).to.equal(1);
      expect(await world.store.read(world.orgId, me)).to.include({ user: null, org: 'claude_code' });
      expect((await world.store.read(world.orgId, colleague)).user).to.equal('opencode');
      expect(await world.store.eraseUser(world.orgId, me)).to.equal(0);
      const { orgId, userId } = world.stranger;
      expect(await world.store.eraseUser(orgId, userId)).to.equal(0);
    });

    it("CP-7 (MEMSW): a person's memory switch is on until they turn it off, theirs alone, and erased with them", async () => {
      const [me, colleague] = world.users;
      expect(await world.store.memoryOff(world.orgId, me)).to.equal(false);
      await world.store.writeMemoryOff(world.orgId, me, true);
      await world.store.writeUser(world.orgId, me, 'codex');
      expect(await world.store.memoryOff(world.orgId, me)).to.equal(true);
      expect(await world.store.memoryOff(world.orgId, colleague)).to.equal(false);
      expect(await world.store.memoryOff(world.stranger.orgId, me)).to.equal(false);
      await world.store.writeMemoryOff(world.orgId, me, false);
      expect(await world.store.memoryOff(world.orgId, me)).to.equal(false);
      expect((await world.store.read(world.orgId, me)).user).to.equal('codex');
      await world.store.writeMemoryOff(world.orgId, colleague, true);
      expect(await world.store.eraseUser(world.orgId, colleague)).to.equal(1);
      expect(await world.store.memoryOff(world.orgId, colleague)).to.equal(false);
    });

    describe('CP-8 (memory v2): the agents a person let read their memory', () => {
      // A real instant with milliseconds: stored and read back as the same integer, never a date string.
      const AT = 1_766_484_000_123;
      const AGENT = 'agent.with-dots:1';

      it('none until the person says yes; their yes is theirs alone, for that agent, read back exactly', async () => {
        const [me, colleague] = world.users;
        expect(await world.store.agentMemoryOptIn(world.orgId, me, AGENT)).to.equal(null);
        await world.store.writeAgentMemoryOptIn(world.orgId, me, AGENT, { definitionVersion: 3, grantedAt: AT });
        const read = await world.store.agentMemoryOptIn(world.orgId, me, AGENT);
        expect(read).to.deep.equal({ definitionVersion: 3, grantedAt: AT });
        expect(Number.isInteger(read?.grantedAt)).to.equal(true);
        expect(await world.store.agentMemoryOptIn(world.orgId, me, 'another-agent')).to.equal(null);
        expect(await world.store.agentMemoryOptIn(world.orgId, colleague, AGENT)).to.equal(null);
        expect(await world.store.agentMemoryOptIn(world.stranger.orgId, me, AGENT)).to.equal(null);
        expect(await world.store.memoryOff(world.orgId, me), 'the switch is untouched').to.equal(false);
      });

      it('a new yes replaces the old one for that agent only; taking one back keeps the others', async () => {
        const [me] = world.users;
        await world.store.writeMemoryOff(world.orgId, me, true);
        await world.store.writeAgentMemoryOptIn(world.orgId, me, AGENT, { definitionVersion: 3, grantedAt: AT });
        await world.store.writeAgentMemoryOptIn(world.orgId, me, 'b', { definitionVersion: 1, grantedAt: AT + 1 });
        await world.store.writeAgentMemoryOptIn(world.orgId, me, AGENT, { definitionVersion: 4, grantedAt: AT + 2 });
        expect(await world.store.agentMemoryOptIn(world.orgId, me, AGENT)).to.deep.equal({ definitionVersion: 4, grantedAt: AT + 2 });
        await world.store.writeAgentMemoryOptIn(world.orgId, me, AGENT, null);
        expect(await world.store.agentMemoryOptIn(world.orgId, me, AGENT)).to.equal(null);
        expect(await world.store.agentMemoryOptIn(world.orgId, me, 'b')).to.deep.equal({ definitionVersion: 1, grantedAt: AT + 1 });
        await world.store.writeAgentMemoryOptIn(world.orgId, me, 'b', null);
        await world.store.writeAgentMemoryOptIn(world.orgId, me, 'b', null);
        expect(await world.store.agentMemoryOptIn(world.orgId, me, 'b')).to.equal(null);
        expect(await world.store.memoryOff(world.orgId, me), 'the switch is kept').to.equal(true);
      });

      it('yeses for several agents written at once are all kept', async () => {
        const [me] = world.users;
        const agents = ['a1', 'a2', 'a3', 'a4', 'a5', 'a6'];
        await Promise.all(
          agents.map((agent, i) => world.store.writeAgentMemoryOptIn(world.orgId, me, agent, { definitionVersion: i + 1, grantedAt: AT + i })),
        );
        for (const [i, agent] of agents.entries()) {
          expect(await world.store.agentMemoryOptIn(world.orgId, me, agent), agent).to.deep.equal({ definitionVersion: i + 1, grantedAt: AT + i });
        }
      });

      it("erased with the person, and only theirs", async () => {
        const [me, colleague] = world.users;
        await world.store.writeAgentMemoryOptIn(world.orgId, me, AGENT, { definitionVersion: 1, grantedAt: AT });
        await world.store.writeAgentMemoryOptIn(world.orgId, colleague, AGENT, { definitionVersion: 1, grantedAt: AT });
        expect(await world.store.eraseUser(world.orgId, me)).to.equal(1);
        expect(await world.store.agentMemoryOptIn(world.orgId, me, AGENT)).to.equal(null);
        expect(await world.store.agentMemoryOptIn(world.orgId, colleague, AGENT)).to.deep.equal({ definitionVersion: 1, grantedAt: AT });
      });
    });

    it("CP-6 (WP114-FU-ERASE): a conversation's erasure removes its choice, pin and repository only, once", async () => {
      const [erased, kept] = [await world.session(), await world.session()];
      for (const sessionId of [erased, kept]) {
        await world.store.writeSession(world.orgId, sessionId, 'codex');
        await world.store.writeSessionPin(world.orgId, sessionId, 'codex@1.2.3');
        await world.store.writeSessionRepository(world.orgId, sessionId, {
          url: 'https://git.example/r.git',
          toolsetInstanceId: 'ti-1',
        });
      }
      expect(await world.store.eraseSession(world.orgId, erased)).to.equal(1);
      expect(await world.store.readSession(world.orgId, erased)).to.equal(null);
      expect(await world.store.readSessionPin(world.orgId, erased)).to.equal(null);
      expect(await world.store.readSessionRepository(world.orgId, erased)).to.equal(null);
      expect(await world.store.readSession(world.orgId, kept)).to.equal('codex');
      expect(await world.store.readSessionPin(world.orgId, kept)).to.equal('codex@1.2.3');
      expect(await world.store.eraseSession(world.orgId, erased)).to.equal(0);
    });
  });
}
