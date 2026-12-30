import { expect } from 'chai';
import fc from 'fast-check';
import type { AudienceDescriptor } from '../../../src/libs/repositories/conversation';
import {
  audienceContains,
  mayServe,
  MEMORY_ITEM_STATUSES,
  pathAllows,
  type HeldItem,
  type ItemNature,
  type RunPlace,
  type ScopeKind,
  type ServePath,
  type ServeSubject,
} from '../../../src/modules/agent-harness/domain/memory-scopes';

const ALICE = 'alice';
const BOB = 'bob';
const CAROL = 'carol';

const privateTo = (owner: string): AudienceDescriptor => ({ owner, shareUsers: [], shareTeams: [] });
const openTo = (owner: string, project: string): AudienceDescriptor => ({ ...privateTo(owner), openProject: project });
const sharedWith = (owner: string, users: string[], teams: string[] = []): AudienceDescriptor => ({
  owner,
  shareUsers: users,
  shareTeams: teams,
});

describe('memory scopes: who may be served a memory item', () => {
  describe('the audience rule on descriptors', () => {
    const cases: Array<[string, AudienceDescriptor, AudienceDescriptor, string, boolean]> = [
      ['private run, own private statement', privateTo(ALICE), privateTo(ALICE), ALICE, true],
      ['private run, own statement in a project-open chat', privateTo(ALICE), openTo(ALICE, 'p'), ALICE, true],
      ["private run, own words in bob's chat shared with her", privateTo(ALICE), sharedWith(BOB, [ALICE]), ALICE, true],
      ['open run, private statement (T-13g)', openTo(ALICE, 'p'), privateTo(ALICE), ALICE, false],
      ['open run, statement open to the same project', openTo(ALICE, 'p'), openTo(ALICE, 'p'), ALICE, true],
      ['open run, statement open to another project', openTo(ALICE, 'p'), openTo(ALICE, 'q'), ALICE, false],
      ['shared run, statement shared with the same people (T-13j)', sharedWith(ALICE, [BOB]), sharedWith(ALICE, [BOB]), ALICE, true],
      ['shared run, statement shared with others (T-13j)', sharedWith(ALICE, [CAROL]), sharedWith(ALICE, [BOB]), ALICE, false],
      ['run shared with a team the statement lacks', sharedWith(ALICE, [], ['t1']), sharedWith(ALICE, [BOB]), ALICE, false],
      ['run shared with a team the statement has', sharedWith(ALICE, [], ['t1']), sharedWith(ALICE, [], ['t1', 't2']), ALICE, true],
      ["bob's run in his own chat, alice's statement in a chat with bob", privateTo(BOB), sharedWith(ALICE, [BOB]), ALICE, true],
      ["bob's run, alice's private statement", privateTo(BOB), privateTo(ALICE), ALICE, false],
    ];
    for (const [name, run, holder, author, allowed] of cases) {
      it(`${name}: ${allowed ? 'served' : 'withheld'}`, () => {
        expect(audienceContains(run, holder, author)).to.equal(allowed);
      });
    }

    describe('T-13g property: served implies the run’s readers are truly a subset of the holder’s', () => {
      const PEOPLE = ['u0', 'u1', 'u2', 'u3'];
      const TEAMS = ['t0', 't1'];
      const PROJECTS = ['p0', 'p1'];
      const world = fc.record({
        teams: fc.dictionary(fc.constantFrom(...TEAMS), fc.subarray(PEOPLE)),
        projects: fc.dictionary(fc.constantFrom(...PROJECTS), fc.subarray(PEOPLE)),
      });
      const descriptor = fc
        .record({
          owner: fc.constantFrom(...PEOPLE),
          shareUsers: fc.subarray(PEOPLE),
          shareTeams: fc.subarray(TEAMS),
          openProject: fc.option(fc.constantFrom(...PROJECTS), { nil: undefined }),
        })
        .map(({ openProject, ...d }): AudienceDescriptor => (openProject === undefined ? d : { ...d, openProject }));
      const readers = (
        d: AudienceDescriptor,
        w: { teams: Record<string, string[]>; projects: Record<string, string[]> },
      ): Set<string> =>
        new Set([
          d.owner,
          ...d.shareUsers,
          ...d.shareTeams.flatMap((t) => w.teams[t] ?? []),
          ...(d.openProject !== undefined ? (w.projects[d.openProject] ?? []) : []),
        ]);
      const sound = (check: typeof audienceContains) =>
        fc.property(world, descriptor, descriptor, fc.constantFrom(...PEOPLE), (w, run, holder, author) => {
          if (!check(run, holder, author)) return true;
          const allowed = readers(holder, w).add(author);
          return [...readers(run, w)].every((p) => allowed.has(p));
        });

      it('holds over generated worlds of people, teams and projects', () => {
        fc.assert(sound(audienceContains), { numRuns: 2000, seed: 20261223 });
      });

      it('negative control: "the author is enough" fails it', () => {
        const authorOnly: typeof audienceContains = (run, _holder, author) => run.owner === author;
        expect(fc.check(sound(authorOnly), { numRuns: 2000, seed: 20261223 }).failed).to.equal(true);
      });

      it('negative control: "same project" alone (the container chain) fails it', () => {
        const container: typeof audienceContains = (run, holder) =>
          run.openProject === undefined || run.openProject === holder.openProject;
        expect(fc.check(sound(container), { numRuns: 2000, seed: 20261223 }).failed).to.equal(true);
      });
    });
  });

  describe('T-13h: every cell of the rule table', () => {
    const subject = (over: Partial<ServeSubject> = {}): ServeSubject => ({
      orgId: 'o',
      actorId: ALICE,
      agentKey: null,
      sessionId: 'run-chat',
      path: 'tool',
      ...over,
    });
    const place = (over: Partial<RunPlace> = {}): RunPlace => ({
      audience: privateTo(ALICE),
      agentMemoryOn: false,
      agentMayReadPerson: true,
      ...over,
    });
    const held = (kind: ScopeKind, over: Partial<HeldItem> = {}): HeldItem => ({
      scope: { kind, id: kind === 'conversation' ? 'run-chat' : kind === 'project' ? 'p' : 'x' },
      authorId: ALICE,
      holderSessionId: 'other-chat',
      holderProjectId: kind === 'project' ? 'p' : null,
      holderAudience: privateTo(ALICE),
      ...over,
    });

    const PATHS: ServePath[] = ['hook', 'tool'];
    for (const path of PATHS) {
      describe(`path ${path}`, () => {
        it('conversation scope: the same conversation and the author is the actor', () => {
          expect(mayServe(subject({ path }), place(), held('conversation', { holderSessionId: 'run-chat' }))).to.equal(null);
          expect(mayServe(subject({ path }), place(), held('conversation')), 'said elsewhere').to.equal('scope');
          expect(mayServe(subject({ path }), place(), held('conversation', { holderSessionId: 'run-chat', authorId: BOB })), 'a participant').to.equal('scope');
          expect(mayServe(subject({ path, sessionId: 'another' }), place(), held('conversation', { holderSessionId: 'run-chat' }))).to.equal('scope');
        });

        it("agent scope: the run's agent, and only while the org lets agent memory be served", () => {
          const item = held('agent', { scope: { kind: 'agent', id: 'ag' }, authorId: BOB });
          expect(mayServe(subject({ path, agentKey: 'ag' }), place({ agentMemoryOn: true }), item)).to.equal(null);
          expect(mayServe(subject({ path, agentKey: 'ag' }), place({ agentMemoryOn: false }), item)).to.equal('scope');
          expect(mayServe(subject({ path, agentKey: 'other' }), place({ agentMemoryOn: true }), item)).to.equal('scope');
          expect(mayServe(subject({ path }), place({ agentMemoryOn: true }), item), 'the built-in assistant').to.equal('scope');
        });

        it('agent scope: the audience rule still holds', () => {
          const saidPrivately = held('agent', { scope: { kind: 'agent', id: 'ag' }, authorId: BOB, holderAudience: privateTo(BOB) });
          const on = place({ agentMemoryOn: true });
          expect(mayServe(subject({ path, agentKey: 'ag' }), on, saidPrivately), "Bob's private words into Alice's run").to.equal('audience');
          expect(mayServe(subject({ path, agentKey: 'ag' }), place({ agentMemoryOn: true, audience: undefined }), saidPrivately), 'no run audience').to.equal('audience');
          const sharedWithAlice = held('agent', { scope: { kind: 'agent', id: 'ag' }, authorId: BOB, holderAudience: { ...privateTo(BOB), shareUsers: [ALICE] } });
          expect(mayServe(subject({ path, agentKey: 'ag' }), on, sharedWithAlice)).to.equal(null);
        });

        for (const kind of ['person', 'project'] as const) {
          it(`${kind} scope: own words only, the audience rule, and the agent rule`, () => {
            expect(mayServe(subject({ path }), place(), held(kind))).to.equal(null);
            expect(mayServe(subject({ path }), place(), held(kind, { authorId: BOB })), "someone else's").to.equal('scope');
            expect(mayServe(subject({ path }), place({ audience: openTo(ALICE, 'p') }), held(kind)), 'into an open chat').to.equal('audience');
            expect(mayServe(subject({ path, agentKey: 'ag' }), place({ agentMayReadPerson: false }), held(kind)), 'agent without opt-in').to.equal('agent_consent');
            expect(mayServe(subject({ path, agentKey: 'ag' }), place({ agentMayReadPerson: true }), held(kind))).to.equal(null);
            expect(mayServe(subject({ path }), place({ audience: undefined }), held(kind)), 'no run place').to.equal('audience');
          });
        }

        it('project scope: a holder outside the project is not its place', () => {
          expect(mayServe(subject({ path }), place(), held('project', { holderProjectId: 'q' }))).to.equal('scope');
          expect(mayServe(subject({ path }), place(), held('project', { holderProjectId: null }))).to.equal('scope');
        });

        for (const kind of ['team', 'product', 'org'] as const) {
          it(`${kind} scope: never served without an edition's binding; with one, as it says`, () => {
            expect(mayServe(subject({ path }), place(), held(kind))).to.equal('scope');
            expect(mayServe(subject({ path }), place(), held(kind), () => true)).to.equal(null);
            expect(mayServe(subject({ path }), place(), held(kind), () => false)).to.equal('scope');
          });
        }
      });
    }

    it('export: the author is enough for person and project scope, after leaving a project too', () => {
      const exporting = subject({ path: 'export', sessionId: undefined });
      const noRun = place({ audience: undefined, agentMayReadPerson: false });
      expect(mayServe(exporting, noRun, held('person', { holderAudience: openTo(ALICE, 'gone') }))).to.equal(null);
      expect(mayServe(exporting, noRun, held('project'))).to.equal(null);
      expect(mayServe(exporting, noRun, held('person', { authorId: BOB }))).to.equal('scope');
      expect(mayServe(exporting, place({ agentMemoryOn: true }), held('agent'))).to.equal('scope');
      expect(mayServe(exporting, noRun, held('team'), () => true)).to.equal('scope');
    });
  });

  describe('which paths may carry an item', () => {
    const nature = (over: Partial<ItemNature> = {}): ItemNature => ({
      status: 'kept',
      origin: 'typed',
      speaker: 'person',
      integrity: 'first_party',
      ...over,
    });

    it('a kept, typed, first-party statement of the person goes on every path', () => {
      for (const path of ['hook', 'packet', 'tool', 'export'] as const) expect(pathAllows(path, nature())).to.equal(true);
    });

    it('statuses: hidden, proposed, suspended and erased never reach a model; stale and superseded only by tool', () => {
      const byStatus = Object.fromEntries(
        MEMORY_ITEM_STATUSES.map((status) => [
          status,
          (['hook', 'packet', 'tool', 'export'] as const).map((path) => pathAllows(path, nature({ status }))),
        ]),
      );
      expect(byStatus).to.deep.equal({
        proposed: [false, false, false, true],
        kept: [true, true, true, true],
        hidden: [false, false, false, true],
        superseded: [false, false, true, true],
        stale: [false, false, true, true],
        unverified: [true, true, true, true],
        suspended: [false, false, false, true],
        erased: [false, false, false, false],
      });
    });

    it('never by hook: pasted, attached, unknown, imported or derived text, an answer, external or unknown integrity', () => {
      const tooled: Array<Partial<ItemNature>> = [
        { origin: 'pasted' },
        { origin: 'attached' },
        { origin: 'unknown' },
        { origin: 'imported' },
        { origin: 'derived' },
        { speaker: 'assistant' },
        { integrity: 'external' },
        { integrity: undefined },
      ];
      for (const over of tooled) {
        expect(pathAllows('hook', nature(over)), JSON.stringify(over)).to.equal(false);
        expect(pathAllows('tool', nature(over)), JSON.stringify(over)).to.equal(true);
      }
    });

    it('by packet (memory v2 B1): first-party words, typed or of unrecorded origin, and nothing else', () => {
      expect(pathAllows('packet', nature({ origin: 'unknown' }))).to.equal(true);
      // An answer reaches the serve gate's own rule for answers (memory-packet-answers.test.ts), first-party only.
      expect(pathAllows('packet', nature({ origin: 'unknown', speaker: 'assistant' }))).to.equal(true);
      expect(pathAllows('packet', nature({ speaker: 'assistant', integrity: 'external' }))).to.equal(false);
      const refused: Array<Partial<ItemNature>> = [
        { origin: 'pasted' },
        { origin: 'attached' },
        { origin: 'imported' },
        { origin: 'derived' },
        { integrity: 'external' },
        { integrity: undefined },
      ];
      for (const over of refused) expect(pathAllows('packet', nature(over)), JSON.stringify(over)).to.equal(false);
    });
  });
});
