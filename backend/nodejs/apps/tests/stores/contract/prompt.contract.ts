/**
 * Contract every PromptRepository must meet. Store-neutral: the store under test supplies the repository and fresh ids.
 */
import { expect } from 'chai';
import type {
  PromptDto,
  PromptRepository,
  PromptWriter,
} from '../../../src/libs/repositories/prompt';

export interface PromptFixture {
  repo: PromptRepository;
  newId(): string;
}

export function describePromptContract(fx: () => PromptFixture): void {
  describe('prompt repository contract', () => {
    let repo: PromptRepository;
    let orgId: string;
    let owner: string;
    let other: string;
    let admin: string;

    const member = (userId: string): PromptWriter => ({ userId, isAdmin: false });
    const asAdmin = (userId: string): PromptWriter => ({ userId, isAdmin: true });
    const make = (createdBy: string, title = 'Weekly bugs', content = 'Summarise open bugs'): Promise<PromptDto> =>
      repo.create({ orgId, createdBy, title, content });
    const ids = async (viewer: string, scope: 'mine' | 'org', search?: string): Promise<string[]> =>
      (await repo.list(orgId, viewer, { scope, search, skip: 0, limit: 100 })).rows.map((r) => r._id);
    const tick = (): Promise<void> => new Promise((r) => setTimeout(r, 10));

    beforeEach(() => {
      repo = fx().repo;
      [orgId, owner, other, admin] = [fx().newId(), fx().newId(), fx().newId(), fx().newId()];
    });

    it('creates a private prompt with the documented shape', async () => {
      const p = await make(owner);
      expect(p).to.include({ orgId, createdBy: owner, title: 'Weekly bugs', content: 'Summarise open bugs', visibility: 'private' });
      expect(Object.keys(p).sort()).to.deep.equal(['_id', 'content', 'createdAt', 'createdBy', 'orgId', 'title', 'updatedAt', 'visibility']);
      expect(p._id).to.match(/^[0-9a-f]{24}$/);
      expect(p.createdAt).to.be.instanceOf(Date);
      expect(await repo.findVisible(orgId, owner, p._id)).to.deep.equal(p);
    });

    it('stores the text exactly as given: whitespace, markup, unicode', async () => {
      const content = '  Explain List<String> & <id>\n\tनमस्ते 🚀 {{x}}  ';
      const p = await make(owner, 't', content);
      expect((await repo.findVisible(orgId, owner, p._id))?.content).to.equal(content);
    });

    it('hides a private prompt from everyone else, admins included', async () => {
      const p = await make(owner);
      expect(await repo.findVisible(orgId, other, p._id)).to.equal(null);
      expect(await repo.findVisible(orgId, admin, p._id)).to.equal(null);
      expect(await ids(other, 'mine')).to.deep.equal([]);
      expect(await ids(other, 'org')).to.deep.equal([]);
      expect(await ids(owner, 'org')).to.deep.equal([]);
    });

    it('answers an id that is not an id with nothing', async () => {
      expect(await repo.findVisible(orgId, owner, 'nope')).to.equal(null);
      expect(await repo.update(orgId, 'nope', member(owner), { title: 'x' })).to.equal(null);
      expect(await repo.delete(orgId, 'nope', member(owner))).to.equal(false);
      expect(await repo.publish(orgId, owner, 'nope')).to.equal(null);
      expect(await repo.unpublish(orgId, 'nope')).to.equal(null);
    });

    it('never reads or changes a prompt through another organisation', async () => {
      const p = await make(owner);
      await repo.publish(orgId, owner, p._id);
      const elsewhere = fx().newId();
      expect(await repo.findVisible(elsewhere, owner, p._id)).to.equal(null);
      expect((await repo.list(elsewhere, owner, { scope: 'org', skip: 0, limit: 10 })).total).to.equal(0);
      expect((await repo.list(elsewhere, owner, { scope: 'mine', skip: 0, limit: 10 })).total).to.equal(0);
      expect(await repo.update(elsewhere, p._id, asAdmin(owner), { title: 'x' })).to.equal(null);
      expect(await repo.delete(elsewhere, p._id, asAdmin(owner))).to.equal(false);
      expect(await repo.unpublish(elsewhere, p._id)).to.equal(null);
      expect(await repo.publish(elsewhere, owner, p._id)).to.equal(null);
      expect((await repo.findVisible(orgId, owner, p._id))?.title).to.equal('Weekly bugs');
    });

    it('keeps two populated organisations apart: reads, searches and writes', async () => {
      // Organisation B holds every kind of prompt, all carrying a word nothing else in the store has.
      const orgB = fx().newId();
      const [adminB, memberB] = [fx().newId(), fx().newId()];
      const canaryB = `canary${orgB}`;
      const makeInB = (createdBy: string, title: string): Promise<PromptDto> =>
        repo.create({ orgId: orgB, createdBy, title: `${title} ${canaryB}`, content: `Text ${canaryB}` });
      const publishedB = await makeInB(adminB, 'Published');
      expect(await repo.publish(orgB, adminB, publishedB._id)).to.include({ visibility: 'org' });
      const privateB = await makeInB(adminB, 'Private');
      const memberPrivateB = await makeInB(memberB, 'Member');
      const idsB = [publishedB._id, privateB._id, memberPrivateB._id];
      const rowsB = (): Promise<(PromptDto | null)[]> =>
        Promise.all([
          repo.findVisible(orgB, adminB, publishedB._id),
          repo.findVisible(orgB, adminB, privateB._id),
          repo.findVisible(orgB, memberB, memberPrivateB._id),
        ]);
      const before = await rowsB();
      expect(before.every((r) => r !== null)).to.equal(true);
      // Organisation A has rows of its own, so an answer that is empty for the wrong reason shows.
      const publishedA = await make(admin, 'Published A', 'Text A');
      await repo.publish(orgId, admin, publishedA._id);
      const privateA = await make(owner, 'Private A', 'Text A');

      // Reads in A, as A's people and as B's own user ids: none of B's prompts, by any scope or search.
      for (const viewer of [owner, admin, other, adminB, memberB]) {
        for (const scope of ['mine', 'org'] as const)
          for (const search of [undefined, canaryB, 'Text']) {
            const page = await repo.list(orgId, viewer, { scope, search, skip: 0, limit: 100 });
            const label = `${scope} ${String(search)} as ${viewer}`;
            expect(page.rows.map((r) => r._id).filter((id) => idsB.includes(id)), label).to.deep.equal([]);
            expect(page.rows.every((r) => r.orgId === orgId), label).to.equal(true);
          }
        for (const id of idsB) expect(await repo.findVisible(orgId, viewer, id)).to.equal(null);
      }
      expect(await ids(other, 'org')).to.deep.equal([publishedA._id]);
      expect(await ids(owner, 'mine')).to.deep.equal([privateA._id]);
      expect(await ids(other, 'org', canaryB)).to.deep.equal([]);

      // Writes in A on B's prompts, by A's admin and member and by B's own creators: all refused.
      for (const writer of [asAdmin(admin), member(owner), asAdmin(adminB), member(memberB)])
        for (const id of idsB) {
          expect(await repo.update(orgId, id, writer, { title: 'stolen' })).to.equal(null);
          expect(await repo.delete(orgId, id, writer)).to.equal(false);
          expect(await repo.publish(orgId, writer.userId, id)).to.equal(null);
          expect(await repo.unpublish(orgId, id)).to.equal(null);
        }
      expect(await rowsB(), "B's prompts are exactly as before").to.deep.equal(before);
      expect((await repo.list(orgB, memberB, { scope: 'org', skip: 0, limit: 100 })).rows.map((r) => r._id)).to.deep.equal([
        publishedB._id,
      ]);
    });

    it('publishes the same record, visible to the organisation', async () => {
      const p = await make(admin);
      const published = await repo.publish(orgId, admin, p._id);
      expect(published).to.include({ _id: p._id, visibility: 'org', createdBy: admin });
      expect(await ids(other, 'org')).to.deep.equal([p._id]);
      expect(await ids(admin, 'mine')).to.deep.equal([p._id]);
      expect(await ids(other, 'mine')).to.deep.equal([]);
      expect((await repo.findVisible(orgId, other, p._id))?._id).to.equal(p._id);
    });

    it('publishes only the creator’s own prompt', async () => {
      const p = await make(owner);
      expect(await repo.publish(orgId, admin, p._id)).to.equal(null);
      expect((await repo.findVisible(orgId, owner, p._id))?.visibility).to.equal('private');
    });

    it('unpublishes back to private; a private prompt is left alone', async () => {
      const p = await make(admin);
      await repo.publish(orgId, admin, p._id);
      expect(await repo.unpublish(orgId, p._id)).to.include({ visibility: 'private', createdBy: admin });
      expect(await repo.findVisible(orgId, other, p._id)).to.equal(null);
      expect(await repo.unpublish(orgId, p._id)).to.equal(null);
    });

    it('private: only the creator may change it, not even an admin', async () => {
      const p = await make(owner);
      for (const writer of [member(other), asAdmin(admin)]) {
        expect(await repo.update(orgId, p._id, writer, { title: 'stolen' })).to.equal(null);
        expect(await repo.delete(orgId, p._id, writer)).to.equal(false);
      }
      expect((await repo.findVisible(orgId, owner, p._id))?.title).to.equal('Weekly bugs');
      expect((await repo.update(orgId, p._id, member(owner), { title: 'mine' }))?.title).to.equal('mine');
      expect(await repo.delete(orgId, p._id, member(owner))).to.equal(true);
      expect(await repo.findVisible(orgId, owner, p._id)).to.equal(null);
    });

    it('published: any admin may change it, and nobody else, its creator included', async () => {
      const p = await make(admin);
      await repo.publish(orgId, admin, p._id);
      for (const writer of [member(other), member(admin)]) {
        expect(await repo.update(orgId, p._id, writer, { title: 'no' })).to.equal(null);
        expect(await repo.delete(orgId, p._id, writer)).to.equal(false);
      }
      const secondAdmin = fx().newId();
      const edited = await repo.update(orgId, p._id, asAdmin(secondAdmin), { title: 'edited' });
      expect(edited).to.include({ title: 'edited', visibility: 'org', createdBy: admin });
      expect(await repo.delete(orgId, p._id, asAdmin(secondAdmin))).to.equal(true);
      expect(await ids(other, 'org')).to.deep.equal([]);
    });

    it('changes only the fields given and moves updatedAt', async () => {
      const p = await make(owner);
      await tick();
      const a = await repo.update(orgId, p._id, member(owner), { content: 'new text' });
      expect(a).to.include({ title: 'Weekly bugs', content: 'new text', visibility: 'private', createdBy: owner });
      expect(a!.createdAt).to.deep.equal(p.createdAt);
      expect(a!.updatedAt.getTime()).to.be.greaterThan(p.updatedAt.getTime());
      const b = await repo.update(orgId, p._id, member(owner), { title: 'new title' });
      expect(b).to.include({ title: 'new title', content: 'new text' });
    });

    it('orders by last change, and pages with the total', async () => {
      const made: string[] = [];
      for (let i = 0; i < 5; i++) {
        made.push((await make(owner, `p${String(i)}`))._id);
        await tick();
      }
      await repo.update(orgId, made[0]!, member(owner), { content: 'touched' });
      const want = [made[0]!, made[4]!, made[3]!, made[2]!, made[1]!];
      expect(await ids(owner, 'mine')).to.deep.equal(want);
      const page = await repo.list(orgId, owner, { scope: 'mine', skip: 2, limit: 2 });
      expect(page.total).to.equal(5);
      expect(page.rows.map((r) => r._id)).to.deep.equal(want.slice(2, 4));
    });

    it('searches title and content without case, as plain text', async () => {
      const inTitle = await make(owner, 'Release NOTES', 'x');
      await tick();
      const inContent = await make(owner, 'y', 'draft the release notes');
      await tick();
      const symbols = await make(owner, '100% (a+b)*', 'a_b \\ c');
      expect(await ids(owner, 'mine', 'release notes')).to.deep.equal([inContent._id, inTitle._id]);
      for (const text of ['%', '(a+b)*', 'a_b', '\\']) {
        expect(await ids(owner, 'mine', text), text).to.deep.equal([symbols._id]);
      }
      expect(await ids(owner, 'mine', '.*')).to.deep.equal([]);
    });

    it('never lets a search widen who sees what', async () => {
      await make(owner, 'secret plan', 'secret');
      expect(await ids(other, 'org', 'secret')).to.deep.equal([]);
      expect(await ids(other, 'mine', 'secret')).to.deep.equal([]);
    });
  });
}
