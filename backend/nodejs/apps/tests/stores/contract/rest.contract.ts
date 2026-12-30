/**
 * Contract of the remaining repositories: org, project, connectors config,
 * Slack thread, delegation, org metrics job, and the user/group lookups added
 * with them. Store-neutral: only the repository interfaces are used.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { ValidationError } from '../../../src/libs/errors/validation.error';
import { VersionConflictError } from '../../../src/libs/repositories/errors';
import type { NewOrgIds, NewOrgWithAdmin, OrgRepository } from '../../../src/libs/repositories/org/types';
import type { ProjectRepository } from '../../../src/libs/repositories/project/types';
import type { ConnectorsConfigRepository } from '../../../src/libs/repositories/connectors-config/types';
import type { SlackThreadRepository } from '../../../src/libs/repositories/slack-thread/types';
import type { DelegationRepository } from '../../../src/libs/repositories/delegation/types';
import type { OrgMetricsJobRepository } from '../../../src/libs/repositories/org-metrics-job/types';
import type { UserRepository } from '../../../src/libs/repositories/user/types';
import type { GroupRepository } from '../../../src/libs/repositories/group/types';
import type { CredentialRepository } from '../../../src/libs/repositories/credential/types';
import type { OrgAuthConfigRepository } from '../../../src/libs/repositories/org-auth-config/types';
import type { Tx, UnitOfWork } from '../../../src/libs/repositories/uow';
import { setProjectRepository } from '../../../src/libs/repositories/project';
import { ProjectKnowledgeBaseService } from '../../../src/modules/projects/services/project-kb.service';
import * as connectorUtils from '../../../src/modules/tokens_manager/utils/connector.utils';
import { getIdentityPort } from '../../../src/libs/repositories/identity';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { runWithRequestContext } from '../../../src/libs/context/request-context';

/** What the organisation, metrics and lookup suites need. */
export interface OrgFixture {
  orgs: OrgRepository;
  metrics: OrgMetricsJobRepository;
  users: UserRepository;
  groups: GroupRepository;
  credentials: CredentialRepository;
  orgAuth: OrgAuthConfigRepository;
  uow: UnitOfWork;
  transactional: boolean;
  newId(): string;
  /** Runs `fn` as the organisation being created (PostgreSQL binds its context from the ids; Mongo needs nothing). */
  asNewOrg<T>(ids: NewOrgIds, fn: () => Promise<T>): Promise<T>;
  /** An organisation with a live account of its own that the calls may run as (PostgreSQL only needs it for the metrics suite). */
  withJobs?: boolean;
  /** Makes the store refuse every admin credential write until the returned function is called. */
  failCredentialWrites(): Promise<() => Promise<void>>;
  /** Makes the organisation look like one an older release created. */
  forgetSourceMark(orgId: string): Promise<void>;
}

export interface RestFixture extends OrgFixture {
  projects: ProjectRepository;
  /** False on a store that refuses access-version bumps (PostgreSQL keeps none). */
  aclVersions: boolean;
  connectors: ConnectorsConfigRepository;
  slack: SlackThreadRepository;
  delegation: DelegationRepository;
  /** Runs `meanwhile` inside a project save, after it read the project (default: both at once, for a store that locks the row). */
  whileSaving?: <T>(save: () => Promise<T>, meanwhile: () => Promise<unknown>) => Promise<T>;
  /** The organisation a Slack link is saved for, where the store does not take it from the bound one (default: the identity port's). */
  installOrg?: () => Promise<string | null>;
}

let n = 0;
const uniq = (p: string): string => `${p}${process.pid}x${Date.now()}x${n++}`;

/**
 * Creates an organisation the way sign-up does: ids first, then the creation unit as that organisation (the administrator's first
 * password is stored in that same unit). `inside` runs in the unit after the creation.
 */
export async function createOrgLikeSignUp(
  fx: OrgFixture,
  input: Omit<NewOrgWithAdmin, 'ids'>,
  inside?: (tx: Tx, created: Awaited<ReturnType<OrgRepository['createWithAdmin']>>) => Promise<void>,
): Promise<Awaited<ReturnType<OrgRepository['createWithAdmin']>>> {
  const ids = fx.orgs.allocateIds();
  const created = await fx.asNewOrg(ids, () =>
    fx.uow.run(async (tx) => {
      const r = await fx.orgs.createWithAdmin({ ...input, ids }, tx);
      await inside?.(tx, r);
      return r;
    }),
  );
  return created;
}

export function describeRestContract(fx: RestFixture): void {
  const { projects, connectors, slack, delegation, users, groups } = fx;
  describeOrgContract(fx);
  describeMetricsContract(fx);
  describeLookupContract(fx);
  describeRemainingContract(fx, { projects, connectors, slack, delegation, users, groups, aclVersions: fx.aclVersions, installOrg: fx.installOrg, whileSaving: fx.whileSaving });
}

const orgInput = (extra: Record<string, unknown> = {}): Omit<NewOrgWithAdmin, 'ids'> => ({
  org: {
    registeredName: uniq('Acme'),
    domain: 'acme.example.com',
    contactEmail: `${uniq('o')}@acme.example.com`,
    accountType: 'business',
    onBoardingStatus: 'notConfigured',
    ...extra,
  },
  admin: { fullName: 'Admin One', email: `${uniq('a')}@Acme.example.com` },
  passwordHash: 'hash-value-1',
  ipAddress: '10.0.0.1',
});

export function describeOrgContract(fx: OrgFixture): void {
  const { orgs, users, groups } = fx;
  const newOrg = (extra: Record<string, unknown> = {}) => createOrgLikeSignUp(fx, orgInput(extra));

  describe('org', () => {
    it('remembers that it had a custom source, for itself only, and never hands that out', async () => {
      const [a, b] = [(await newOrg()).org._id, (await newOrg()).org._id];
      expect(await orgs.hadCustomSource(a)).to.equal(false);
      await orgs.noteCustomSource(a);
      await orgs.noteCustomSource(a);
      expect([await orgs.hadCustomSource(a), await orgs.hadCustomSource(b)]).to.deep.equal([true, false]);
      expect(await orgs.getLive(a)).to.not.have.property('hadCustomSource');
    });

    it('an organisation without a mark is not known to have had none, whatever else is written to it, until a source is noted', async () => {
      const [old, had] = [(await newOrg()).org._id, (await newOrg()).org._id];
      await orgs.noteCustomSource(had);
      await fx.forgetSourceMark(old);
      expect(await orgs.hadCustomSource(old)).to.equal(null);
      await orgs.setOnboardingStatus(old, 'configured');
      expect([await orgs.hadCustomSource(old), await orgs.hadCustomSource(had)]).to.deep.equal([null, true]);
      await orgs.noteCustomSource(old);
      expect(await orgs.hadCustomSource(old)).to.equal(true);
    });

    it('after a restore a no is not known any more, a yes stays, and no other organisation is touched', async () => {
      const [no, yes, other] = [(await newOrg()).org._id, (await newOrg()).org._id, (await newOrg()).org._id];
      await orgs.noteCustomSource(yes);
      for (const org of [no, yes, no]) await orgs.forgetNoCustomSource(org);
      expect([await orgs.hadCustomSource(no), await orgs.hadCustomSource(yes), await orgs.hadCustomSource(other)]).to.deep.equal([null, true, false]);
    });

    it('a custom source of an organisation that is not there cannot be noted', async () => {
      const gone = fx.orgs.allocateIds().orgId;
      const error = await orgs.noteCustomSource(gone).then(() => undefined, (e: { statusCode?: number }) => e.statusCode);
      expect(error).to.equal(404);
      expect(await orgs.hadCustomSource(gone)).to.equal(null);
    });

    it('creates the organisation with its administrator, groups and sign-in config', async () => {
      const { org, adminUserId, adminEmail } = await newOrg();
      expect(org._id).to.be.a('string');
      expect(org.slug).to.match(/^org-\d+$/);
      expect(org.isDeleted).to.equal(false);
      expect(org.__v).to.equal(0);
      expect(adminEmail).to.equal(adminEmail.toLowerCase());
      const admin = await users.getLive(org._id, adminUserId);
      expect(admin?.role).to.equal('admin');
      expect(admin?.email).to.equal(adminEmail);
      const mine = await groups.groupsOfUser(org._id, adminUserId);
      expect(mine.map((g) => g.type)).to.have.members(['everyone']);
      expect((await orgs.getLive(org._id))?.onBoardingStatus).to.equal('notConfigured');
      const cfg = await fx.orgAuth.getLive(org._id);
      expect(cfg?.authSteps[0]!.allowedMethods[0]!.type).to.equal('password');
      const cred = await fx.credentials.find(adminUserId, org._id);
      expect(cred?.hashedPassword).to.equal('hash-value-1');
    });

    it('gives each organisation the next slug number', async () => {
      const a = await newOrg();
      const b = await newOrg();
      const num = (s?: string): number => Number((s ?? '').replace('org-', ''));
      expect(num(b.org.slug)).to.equal(num(a.org.slug) + 1);
    });

    it('keeps the slug the caller passes, and numbers the next organisation as before', async () => {
      const slug = `org-${uniq('given')}`;
      const given = await createOrgLikeSignUp(fx, { ...orgInput(), slug });
      expect(given.org.slug).to.equal(slug);
      expect((await orgs.getLive(given.org._id))?.slug).to.equal(slug);
      const a = await newOrg();
      const b = await createOrgLikeSignUp(fx, { ...orgInput(), slug: '' });
      const num = (s?: string): number => Number((s ?? '').replace('org-', ''));
      expect(num(b.org.slug)).to.equal(num(a.org.slug) + 1);
    });

    it('refuses a taken, malformed or counter-shaped slug with one answer, and the counter keeps working', async () => {
      const slug = `org-${uniq('taken')}`;
      await createOrgLikeSignUp(fx, { ...orgInput(), slug });
      for (const bad of [slug, 'Not A Slug', 'org-', `org-${'x'.repeat(61)}`, 'org-1001', 'org-99999999']) {
        const err = await createOrgLikeSignUp(fx, { ...orgInput(), slug: bad }).then(
          () => null,
          (e: unknown) => e,
        );
        expect(err, bad).to.be.instanceOf(ValidationError);
        expect((err as ValidationError).message, bad).to.equal('slug is not available');
      }
      const a = await newOrg();
      const b = await newOrg();
      expect(b.org.slug).to.match(/^org-\d+$/).and.not.equal(a.org.slug);
    });

    it('takes the slug from input.slug only, never from the org fields', async () => {
      const { org } = await newOrg({ slug: `org-${uniq('field')}` });
      expect(org.slug).to.match(/^org-\d+$/);
    });

    it('rolls everything back when the unit of work fails (replica set); keeps partial writes otherwise', async () => {
      const email = `${uniq('rb')}@acme.example.com`;
      let createdOrg = '';
      await createOrgLikeSignUp(
        fx,
        {
          org: { registeredName: 'RB', domain: 'acme.example.com', contactEmail: email, accountType: 'business' },
          admin: { fullName: 'RB', email },
          passwordHash: 'hash-value',
          ipAddress: '10.0.0.2',
        },
        async (_tx, r) => {
          createdOrg = r.org._id;
          throw new Error('boom');
        },
      ).catch((e: Error) => {
        expect(e.message).to.equal('boom');
      });
      const found = await orgs.getLive(createdOrg);
      if (fx.transactional) expect(found).to.equal(null);
      else expect(found).to.not.equal(null);
    });

    it('creates the organisation whole or not at all: a refused credential write leaves no org, user, group or sign-in config', async () => {
      const ids = orgs.allocateIds();
      const restore = await fx.failCredentialWrites();
      let failed = false;
      try {
        await fx.asNewOrg(ids, () => fx.uow.run((tx) => orgs.createWithAdmin({ ...orgInput(), ids }, tx)));
      } catch {
        failed = true;
      } finally {
        await restore();
      }
      expect(failed, 'the credential write was refused').to.equal(true);
      expect(await orgs.getLive(ids.orgId)).to.equal(null);
      expect(await users.getLive(ids.orgId, ids.adminUserId)).to.equal(null);
      expect(await groups.groupsOfUser(ids.orgId, ids.adminUserId)).to.deep.equal([]);
      expect((await groups.list(ids.orgId, { skip: 0, limit: 10 })).total, 'no group of the organisation, members or not').to.equal(0);
      expect(await fx.orgAuth.getLive(ids.orgId)).to.equal(null);
    });

    it('reads, updates and soft-deletes', async () => {
      const { org } = await newOrg({ shortName: 'AC' });
      // exact shapes: a store that adds a field (MongoDB's default `_id` in a projection) shows as a shadow-read difference
      expect(await orgs.getAccountType(org._id)).to.deep.equal({ accountType: 'business' });
      expect(await orgs.getNames(org._id)).to.deep.equal({ registeredName: org.registeredName, shortName: 'AC' });
      expect(await orgs.getOnboardingStatus(org._id)).to.deep.equal({ onBoardingStatus: 'notConfigured' });
      const set = await orgs.setOnboardingStatus(org._id, 'configured');
      expect(set?.onBoardingStatus).to.equal('configured');
      const upd = await orgs.update(org._id, { shortName: 'NEW' });
      expect(upd?.shortName).to.equal('NEW');
      expect(await orgs.update(fx.newId(), { shortName: 'x' })).to.equal(null);
      expect(await orgs.count()).to.be.greaterThan(0);
      expect(await orgs.getFirstLive()).to.not.equal(null);
      expect(await orgs.isActive(org._id)).to.equal(true);
      expect(await orgs.isActive(fx.newId())).to.equal(false);
      expect((await orgs.liveSummary()).count).to.be.greaterThan(0);
      const live = await orgs.countLive();
      const all = await orgs.count();
      const gone = await orgs.softDelete(org._id);
      expect(gone?.isDeleted).to.equal(true);
      // A removed organisation stays as a record but is no longer live.
      expect(await orgs.countLive()).to.equal(live - 1);
      expect(await orgs.count()).to.equal(all);
      expect(await orgs.getLive(org._id)).to.equal(null);
      expect(await orgs.softDelete(org._id)).to.equal(null);
      expect(await orgs.getAccountType(org._id)).to.equal(null);
      expect(await orgs.setOnboardingStatus(org._id, 'skipped')).to.equal(null);
    });

    it('stores, replaces and empties the logo', async () => {
      const { org } = await newOrg();
      expect(await orgs.getLogo(org._id)).to.equal(null);
      expect(await orgs.removeLogo(org._id)).to.equal(null);
      await orgs.setLogo(org._id, 'AAA', 'image/png');
      await orgs.setLogo(org._id, 'BBB', 'image/jpeg');
      const logo = await orgs.getLogo(org._id);
      expect(logo).to.include({ logo: 'BBB', mimeType: 'image/jpeg' });
      const emptied = await orgs.removeLogo(org._id);
      expect(emptied?.logo).to.equal(null);
      expect((await orgs.getLogo(org._id))?.logo).to.equal(null);
    });
  });
}

export function describeRemainingContract(
  fx: OrgFixture,
  r: { projects: ProjectRepository; connectors: ConnectorsConfigRepository; slack: SlackThreadRepository; delegation: DelegationRepository; users: UserRepository; groups: GroupRepository; aclVersions: boolean; installOrg?: () => Promise<string | null>; whileSaving?: RestFixture['whileSaving'] },
): void {
  const { projects, connectors, slack, delegation } = r;

  describe('project', () => {
    const base = { tools: [] as string[] };
    it('creates with defaults and string ids', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const p = await projects.create(org, owner, { ...base, name: 'Alpha', instructions: 'be nice' });
      expect(p).to.include({ orgId: org, userId: owner, name: 'Alpha', visibility: 'private', chatSharing: 'private', isPinned: false, isArchived: false, isDeleted: false });
      expect(p.members).to.deep.equal([]);
      expect(p.linkedKnowledgeBaseId).to.equal(null);
      expect(await projects.getLive(p._id)).to.deep.include({ _id: p._id, name: 'Alpha' });
      expect(await projects.getDeleted(p._id)).to.equal(null);
    });

    it('keeps the note that access is to be checked: set only over the one it was, listed, and in no read of the project', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const made = [];
      for (const name of ['One', 'Two', 'Three']) made.push(await projects.create(org, owner, { ...base, name }));
      made.sort((a, b) => (a._id < b._id ? -1 : 1));
      const [one, two, three] = made.map((p) => p._id) as [string, string, string];
      const list = async (never: boolean, limit = 10, after?: string) =>
        (await projects.listAccessToCheck(org, never, limit, after)).map((p) => [p.projectId, p.mark]);

      expect(await list(true), 'nothing to check without a collection').to.deep.equal([]);
      for (const p of made) await projects.claimLinkedKb(p._id, null, `kb-${p._id}`, p);
      expect(await list(true)).to.deep.equal([[one, null], [two, null], [three, null]]);
      expect(await list(true, 1, one)).to.deep.equal([[two, null]]);
      expect(await list(false)).to.deep.equal([]);

      const before = await projects.getLive(one);
      expect(await projects.accessMark(one)).to.equal(null);
      expect(await projects.moveAccessMark(one, '', '1:a'), 'never checked is not checked').to.equal(false);
      expect(await projects.moveAccessMark(one, null, '1:a')).to.equal(true);
      expect(await projects.moveAccessMark(one, null, '2:b'), 'another one came first').to.equal(false);
      expect(await projects.moveAccessMark(two, null, '1:c')).to.equal(true);
      expect(await projects.moveAccessMark(two, '1:c', '')).to.equal(true);
      expect(await projects.accessMark(one)).to.equal('1:a');
      expect(await projects.accessMark(two)).to.equal('');
      expect(await list(false)).to.deep.equal([[one, '1:a']]);
      expect(await list(true)).to.deep.equal([[three, null]]);
      // One that waits is listed once its time has come.
      expect(await projects.moveAccessMark(one, '1:a', `wait:${Date.now() + 60_000}:1:0:`)).to.equal(true);
      expect(await list(false)).to.deep.equal([]);
      expect(await list(true)).to.deep.equal([[three, null]]);
      const over = `wait:${Date.now() - 1}:1:0:`;
      expect(await projects.moveAccessMark(one, (await projects.accessMark(one))!, over)).to.equal(true);
      expect(await list(false)).to.deep.equal([[one, over]]);
      expect(await projects.moveAccessMark(one, over, '1:a')).to.equal(true);
      const together = await Promise.all(['3:x', '3:y'].map((m) => projects.moveAccessMark(one, '1:a', m)));
      expect(together.filter(Boolean), 'one of two at once').to.have.length(1);

      // Nothing else of the project changes, its version and time included, and no read or write gives it out.
      expect(await projects.getLive(one)).to.deep.equal(before);
      const listed = await projects.list(org, owner, { scope: 'mine', includeArchived: true, teamIds: [], skip: 0, limit: 10 });
      const saved = await projects.update(one, { name: 'Renamed' });
      const shared = await projects.upsertMembers(one, [{ principalId: fx.newId(), principalType: 'user', role: 'viewer' }], owner);
      for (const p of [...listed.rows, saved, shared]) expect(JSON.stringify(p)).to.not.match(/access_?mark|3:[xy]/i);

      await projects.markDeleted(three, owner);
      expect(await projects.accessMark(three)).to.equal(undefined);
      expect(await projects.moveAccessMark(three, null, '1:d')).to.equal(false);
      expect(await list(true)).to.deep.equal([]);
    });

    it('lists by scope, pinned first, filters archived, escapes search, pages', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const other = fx.newId();
      const team = fx.newId();
      const mine = await projects.create(org, me, { ...base, name: 'Mine (v1)' });
      const shared = await projects.create(org, other, { ...base, name: 'Shared' });
      const viaTeam = await projects.create(org, other, { ...base, name: 'ViaTeam' });
      const open = await projects.create(org, other, { ...base, name: 'Open' });
      await projects.create(org, other, { ...base, name: 'Hidden' });
      await projects.upsertMembers(shared._id, [{ principalId: me, principalType: 'user', role: 'viewer' }], other);
      await projects.upsertMembers(viaTeam._id, [{ principalId: team, principalType: 'team', role: 'viewer' }], other);
      await projects.update(open._id, { visibility: 'org' });
      await projects.setPinned(mine._id, me, true, false);
      const q = { includeArchived: false, teamIds: [team, 'not-an-id'], skip: 0, limit: 50 };
      const names = async (scope: 'mine' | 'shared' | 'all', extra: Record<string, unknown> = {}) =>
        (await projects.list(org, me, { ...q, scope, ...extra })).rows.map((r) => r.name);
      expect(await names('mine')).to.deep.equal(['Mine (v1)']);
      expect(await names('shared')).to.have.members(['Shared', 'ViaTeam']);
      const all = await names('all');
      expect(all[0]).to.equal('Mine (v1)');
      expect(all).to.have.members(['Mine (v1)', 'Shared', 'ViaTeam', 'Open']);
      expect(await names('all', { search: '(v1)' })).to.deep.equal(['Mine (v1)']);
      const page = await projects.list(org, me, { ...q, scope: 'all', skip: 1, limit: 2 });
      expect(page.rows).to.have.length(2);
      expect(page.total).to.equal(4);
      await projects.update(shared._id, { isArchived: true, archivedBy: me });
      expect(await names('shared')).to.deep.equal(['ViaTeam']);
      expect(await names('shared', { includeArchived: true })).to.have.members(['Shared', 'ViaTeam']);
      expect(await names('shared', { isArchived: true })).to.deep.equal(['Shared']);
      const none = await projects.list(fx.newId(), me, { ...q, scope: 'all' });
      expect(none.total).to.equal(0);
    });

    it('upsertMembers with ownerUserId writes nothing once the project is someone else\'s', async () => {
      const [org, owner, next, u] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
      const p = await projects.create(org, owner, { ...base, name: 'Passed on' });
      const add = () => projects.upsertMembers(p._id, [{ principalId: u, principalType: 'user', role: 'editor' }], owner, { ownerUserId: owner });
      await projects.transferOwner(org, owner, next, [p._id]);
      expect(await add()).to.equal(null);
      expect((await projects.getLive(p._id))?.members).to.deep.equal([]);
      await projects.transferOwner(org, next, owner, [p._id]);
      expect((await add())?.members.map((m) => m.principalId)).to.deep.equal([u]);
    });

    it('upsertMembers with onlyNew adds who is missing and leaves the role of who is there', async () => {
      const [org, owner, there, missing] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
      const p = await projects.create(org, owner, { ...base, name: 'Onlynew' });
      const row = (principalId: string, role: 'viewer' | 'editor') => ({ principalId, principalType: 'user' as const, role });
      await projects.upsertMembers(p._id, [row(there, 'editor')], owner);
      const after = await projects.upsertMembers(p._id, [row(there, 'viewer'), row(missing, 'viewer')], owner, { onlyNew: true });
      expect(after!.members.map((m) => [m.principalId, m.role])).to.deep.equal([[there, 'editor'], [missing, 'viewer']]);
    });

    it('updates only the given fields; a key set to undefined clears the stored value', async () => {
      const owner = fx.newId();
      const p = await projects.create(fx.newId(), owner, { ...base, name: 'U', description: 'd' });
      const a = await projects.update(p._id, { isArchived: true, archivedBy: owner, tools: ['t'] });
      expect(a).to.include({ isArchived: true, archivedBy: owner, description: 'd' });
      expect(a?.tools).to.deep.equal(['t']);
      const b = await projects.update(p._id, { isArchived: false, archivedBy: undefined });
      expect(b?.isArchived).to.equal(false);
      expect(b).to.not.have.property('archivedBy');
      expect(await projects.update(fx.newId(), { name: 'x' })).to.equal(null);
    });

    it('writes only while the fields it was read with still stand', async () => {
      const owner = fx.newId();
      const node = { id: 'kb-1', name: 'One', nodeType: 'app', connector: 'KB' };
      const p = await projects.create(fx.newId(), owner, {
        ...base, name: 'C', knowledgeScope: { kb: ['kb-1'] }, appliedFilters: { kb: [node] },
      });
      const read = (await projects.getLive(p._id))!;
      const expected = { knowledgeScope: read.knowledgeScope, appliedFilters: read.appliedFilters };
      const add = (id: string) =>
        projects.update(p._id, { knowledgeScope: { kb: ['kb-1', id] }, appliedFilters: { kb: [node, { ...node, id }] } }, expected);
      // A change to another field is no conflict.
      await projects.update(p._id, { name: 'C2' });
      const results = await Promise.allSettled([add('kb-2'), add('kb-3')]);
      expect(results.map((r) => r.status).sort()).to.deep.equal(['fulfilled', 'rejected']);
      const lost = results.find((r) => r.status === 'rejected') as PromiseRejectedResult;
      expect(lost.reason).to.have.property('statusCode', 409);
      const won = results[0]!.status === 'fulfilled' ? 'kb-2' : 'kb-3';
      expect((await projects.getLive(p._id))?.knowledgeScope?.kb).to.deep.equal(['kb-1', won]);
      const later = await add('kb-4').catch((e: unknown) => e);
      expect(later).to.have.property('statusCode', 409);
      expect(await projects.update(fx.newId(), { tools: [] }, { tools: [] })).to.equal(null);
    });

    it('saves of different lists at the same moment are all kept', async () => {
      const owner = fx.newId();
      const p = await projects.create(fx.newId(), owner, { ...base, name: 'E' });
      const read = (await projects.getLive(p._id))!;
      await Promise.all([
        projects.update(p._id, { knowledgeScope: { kb: ['kb-1'] } }, { knowledgeScope: read.knowledgeScope }),
        projects.update(p._id, { tools: ['jira.search'] }, { tools: read.tools }),
      ]);
      const after = await projects.getLive(p._id);
      expect(after?.knowledgeScope?.kb).to.deep.equal(['kb-1']);
      expect(after?.tools).to.deep.equal(['jira.search']);
    });

    it('deletes softly and then is only found as deleted', async () => {
      const owner = fx.newId();
      const p = await projects.create(fx.newId(), owner, { ...base, name: 'D' });
      const gone = await projects.markDeleted(p._id, owner);
      expect(gone).to.include({ isDeleted: true, deletedBy: owner });
      expect(await projects.getLive(p._id)).to.equal(null);
      expect((await projects.getDeleted(p._id))?._id).to.equal(p._id);
      expect(await projects.markDeleted(p._id, owner)).to.equal(null);
      expect(await projects.update(p._id, { name: 'again' })).to.equal(null);
    });

    it('purges a deleted project of its org once due, and never a live one', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const live = await projects.create(org, owner, { ...base, name: 'Live' });
      const gone = await projects.create(org, owner, { ...base, name: 'Gone' });
      await projects.markDeleted(gone._id, owner);
      // a delete already dated keeps its date, so its grace window does not restart
      expect(await projects.dateUndatedDeletes(org, new Date(Date.now() + 3_600_000))).to.equal(0);
      const later = new Date(Date.now() + 60_000);
      expect(await projects.listPurgeable(org, later, null, 10)).to.deep.equal([gone._id]);
      expect(await projects.listPurgeable(org, new Date(Date.now() - 60_000), null, 10)).to.deep.equal([]);
      expect(await projects.listPurgeable(org, later, later, 10)).to.deep.equal([]);
      expect(await projects.listPurgeable(fx.newId(), later, null, 10)).to.deep.equal([]);
      expect(await projects.purge(org, live._id)).to.equal(false);
      expect(await projects.purge(org, gone._id)).to.equal(true);
      expect(await projects.purge(org, gone._id)).to.equal(false);
      expect(await projects.getDeleted(gone._id)).to.equal(null);
      expect((await projects.getLive(live._id))?._id).to.equal(live._id);
    });

    it('pins per person: a pin moves the project only in the list of whoever pinned it', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const other = fx.newId();
      const a = await projects.create(org, me, { ...base, name: 'A' });
      const b = await projects.create(org, me, { ...base, name: 'B' });
      const c = await projects.create(org, me, { ...base, name: 'C' });
      await projects.touchActivity(a._id);
      await projects.touchActivity(b._id);
      await projects.touchActivity(c._id); // most recent activity first: C, B, A
      for (const p of [a, b, c]) await projects.upsertMembers(p._id, [{ principalId: other, principalType: 'user', role: 'viewer' }], me);
      const q = { scope: 'all' as const, includeArchived: false, teamIds: [], skip: 0, limit: 50 };
      const order = async (who: string) => (await projects.list(org, who, q)).rows.map((r) => r.name);
      expect(await order(me)).to.deep.equal(['C', 'B', 'A']);

      const pinned = await projects.setPinned(a._id, other, true, false);
      expect(pinned?.pinnedBy).to.deep.equal([other]);
      expect(await order(other)).to.deep.equal(['A', 'C', 'B']);
      expect(await order(me)).to.deep.equal(['C', 'B', 'A']);

      await projects.setPinned(a._id, other, true, false); // pinning twice stores one pin
      expect((await projects.getLive(a._id))?.pinnedBy).to.deep.equal([other]);
      await projects.setPinned(a._id, me, true, false);
      expect((await projects.getLive(a._id))?.pinnedBy).to.have.members([me, other]);

      const unpinned = await projects.setPinned(a._id, other, false, false);
      expect(unpinned?.pinnedBy).to.deep.equal([me]);
      expect(await order(other)).to.deep.equal(['C', 'B', 'A']);
      expect(await projects.setPinned(fx.newId(), me, true, false)).to.equal(null);
      await projects.markDeleted(b._id, me);
      expect(await projects.setPinned(b._id, me, true, false)).to.equal(null);
    });

    it('matches a team member by its graph id string, as stored', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const person = fx.newId();
      const teamId = '5d2a9c4e-1c0b-4a77-9d3e-0b1f6a2c7e11'; // a graph id is not an ObjectId
      const allOrg = `all_${org}`;
      const viaTeam = await projects.create(org, owner, { ...base, name: 'ViaTeam' });
      const viaAll = await projects.create(org, owner, { ...base, name: 'ViaAllOrg' });
      const unrelated = await projects.create(org, owner, { ...base, name: 'Unrelated' });
      await projects.upsertMembers(viaTeam._id, [{ principalId: teamId, principalType: 'team', role: 'editor' }], owner);
      await projects.upsertMembers(viaAll._id, [{ principalId: allOrg, principalType: 'team', role: 'viewer' }], owner);
      expect((await projects.getLive(viaTeam._id))?.members.map((m) => [m.principalType, m.principalId])).to.deep.equal([['team', teamId]]);

      const q = { scope: 'shared' as const, includeArchived: false, skip: 0, limit: 50 };
      const names = async (teamIds: string[]) => (await projects.list(org, person, { ...q, teamIds })).rows.map((r) => r.name);
      expect(await names([])).to.deep.equal([]);
      expect(await names([teamId])).to.deep.equal(['ViaTeam']);
      expect(await names([teamId, allOrg])).to.have.members(['ViaTeam', 'ViaAllOrg']);

      expect(await projects.listAccessibleIds(org, person, [])).to.deep.equal([]);
      expect((await projects.listAccessibleIds(org, person, [teamId, allOrg])).sort()).to.deep.equal([viaTeam._id, viaAll._id].sort());
      expect(unrelated._id).to.be.a('string');

      const removed = await projects.removeMember(viaTeam._id, teamId, 'team');
      expect(removed?.members).to.deep.equal([]);
    });

    it('tells whether an organisation has a team among its project members, and whether a project has none', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const withTeam = await projects.create(org, owner, { ...base, name: 'WithTeam' });
      const plain = await projects.create(org, owner, { ...base, name: 'Plain' });
      expect(await projects.orgHasTeamMembers(org)).to.equal(false);
      expect(await projects.isLiveWithoutTeamMembers(plain._id)).to.equal(true);
      await projects.upsertMembers(plain._id, [{ principalId: fx.newId(), principalType: 'user', role: 'viewer' }], owner);
      expect(await projects.isLiveWithoutTeamMembers(plain._id)).to.equal(true);

      await projects.upsertMembers(withTeam._id, [{ principalId: 'team-graph-id', principalType: 'team', role: 'viewer' }], owner);
      expect(await projects.orgHasTeamMembers(org)).to.equal(true);
      expect(await projects.isLiveWithoutTeamMembers(withTeam._id)).to.equal(false);

      await projects.markDeleted(withTeam._id, owner);
      expect(await projects.orgHasTeamMembers(org)).to.equal(false);
      expect(await projects.isLiveWithoutTeamMembers(withTeam._id)).to.equal(false);
      expect(await projects.isLiveWithoutTeamMembers(fx.newId())).to.equal(false);
    });

    it('adds members, changes roles, never stores the owner, and removes by type', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const u = fx.newId();
      const t = fx.newId();
      const p = await projects.create(org, owner, { ...base, name: 'M' });
      const a = await projects.upsertMembers(
        p._id,
        [
          { principalId: owner, principalType: 'user', role: 'editor' },
          { principalId: u, principalType: 'user', role: 'viewer' },
          { principalId: t, principalType: 'team', role: 'viewer' },
        ],
        owner,
      );
      expect(a?.members.map((m) => `${m.principalType}:${m.principalId}`)).to.have.members([`user:${u}`, `team:${t}`]);
      expect(a?.members[0]!.addedBy).to.equal(owner);
      const b = await projects.upsertMembers(p._id, [{ principalId: u, principalType: 'user', role: 'editor' }], owner);
      expect(b?.members.find((m) => m.principalId === u)?.role).to.equal('editor');
      expect(b?.members).to.have.length(2);
      const c = await projects.removeMember(p._id, u, 'team'); // wrong type: nothing removed
      expect(c?.members).to.have.length(2);
      const d = await projects.removeMember(p._id, u, 'user');
      expect(d?.members).to.have.length(1);
      expect(await projects.upsertMembers(fx.newId(), [], owner)).to.equal(null);
      expect(await projects.removeMember(fx.newId(), u, 'user')).to.equal(null);
    });

    it('two people taken off at once: a removal is stored or refused as a conflict, and never undoes the other', async () => {
      const [org, owner, u, v] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
      const p = await projects.create(org, owner, { ...base, name: 'Two at once' });
      const viewer = (principalId: string) => ({ principalId, principalType: 'user' as const, role: 'viewer' as const });
      for (let round = 0; round < 5; round++) {
        await projects.upsertMembers(p._id, [viewer(u), viewer(v)], owner);
        const results = await Promise.allSettled([u, v].map((id) => projects.removeMember(p._id, id, 'user')));
        const stay = [u, v].filter((_, i) => results[i]!.status === 'rejected');
        for (const r of results) if (r.status === 'rejected') expect(r.reason).to.be.instanceOf(VersionConflictError);
        expect((await projects.getLive(p._id))?.members.map((m) => m.principalId)).to.deep.equal(stay);
        for (const id of stay) expect((await projects.removeMember(p._id, id, 'user'))?.members).to.deep.equal([]);
      }
    });

    it('finds projects with a linked collection for a member, pulls a person out, lists accessible ids', async () => {
      const org = fx.newId();
      const owner = fx.newId();
      const u = fx.newId();
      const linked = await projects.create(org, owner, { ...base, name: 'L' });
      const plain = await projects.create(org, owner, { ...base, name: 'P' });
      await projects.upsertMembers(linked._id, [{ principalId: u, principalType: 'user', role: 'viewer' }], owner);
      await projects.upsertMembers(plain._id, [{ principalId: u, principalType: 'user', role: 'viewer' }], owner);
      await projects.claimLinkedKb(linked._id, null, 'kb-1');
      const found = await projects.listWithLinkedKbForMember(org, u);
      expect(found.map((p) => p._id)).to.deep.equal([linked._id]);
      const gone = await projects.create(org, owner, { ...base, name: 'G' });
      await projects.claimLinkedKb(gone._id, null, 'kb-2');
      const ids = async (o: string, only?: string[]) => (await projects.listWithLinkedKb(o, only)).map((p) => p._id);
      expect(await ids(org)).to.deep.equal([linked._id, gone._id].sort());
      expect(await ids(org, [gone._id, plain._id])).to.deep.equal([gone._id]);
      expect(await ids(org, [])).to.deep.equal([]);
      await projects.markDeleted(gone._id, owner);
      const [only] = await projects.listWithLinkedKb(org);
      expect([only?._id, only?.userId, only?.linkedKnowledgeBaseId]).to.deep.equal([linked._id, owner, 'kb-1']);
      expect(only?.members.map((m) => [m.principalId, m.role])).to.deep.equal([[u, 'viewer']]);
      // Another organisation finds none of them, by listing or by id.
      const other = fx.newId();
      expect(await ids(other)).to.deep.equal([]);
      expect(await ids(other, [linked._id])).to.deep.equal([]);
      expect((await projects.listAccessibleIds(org, u, [])).sort()).to.deep.equal([linked._id, plain._id].sort());
      expect(await projects.listAccessibleIds(org, fx.newId(), [])).to.deep.equal([]);
      expect((await projects.removeUserFromAll(org, u)).sort()).to.deep.equal([linked._id, plain._id].sort());
      expect((await projects.getLive(linked._id))?.members).to.deep.equal([]);
      expect(await projects.removeUserFromAll(org, u)).to.deep.equal([]);
      expect(await projects.listAccessibleIds(org, u, [])).to.deep.equal([]);
    });

    it('bumpAclVersion moves the access version of the named projects of the org, or is refused', async () => {
      const org = fx.newId();
      const p = await projects.create(org, fx.newId(), { tools: [], name: 'V' });
      const bump = projects.bumpAclVersion(org, [p._id]);
      if (!r.aclVersions) {
        await bump.then(() => expect.fail('expected a refusal'), (e: Error) => expect(e.message).to.match(/not kept/));
        return;
      }
      await bump;
      await projects.bumpAclVersion(org, [p._id]);
      await projects.bumpAclVersion(fx.newId(), [p._id]);
      await projects.bumpAclVersion(org, []);
      expect((await projects.getLive(p._id) as { aclVersion?: number } | null)?.aclVersion).to.equal(2);
    });

    it('update moves the access version in the write that changes the project, only when asked to', async () => {
      if (!r.aclVersions) return;
      const org = fx.newId();
      const p = await projects.create(org, fx.newId(), { tools: [], name: 'V' });
      const version = async () => (await projects.getLive(p._id) as { aclVersion?: number } | null)?.aclVersion ?? 0;
      await projects.update(p._id, { visibility: 'org' }, undefined, true);
      expect(await version()).to.equal(1);
      await projects.update(p._id, { visibility: 'private' }, { tools: [] }, true);
      expect(await version()).to.equal(2);
      await projects.update(p._id, { name: 'W' });
      expect(await version()).to.equal(2);
    });

    it('saves that meet each other each move the access version once, and leave the note of an access change', async () => {
      if (!r.aclVersions) return;
      const p = await projects.create(fx.newId(), fx.newId(), { tools: [], name: 'V' });
      expect(await projects.moveAccessMark(p._id, null, '1:a')).to.equal(true);
      // Same list read by all, so each may stand: the ones that lose the race read the project again.
      await Promise.all([
        projects.update(p._id, { visibility: 'org' }, { tools: [] }, true),
        projects.update(p._id, { name: 'W' }, { tools: [] }),
        projects.update(p._id, { description: 'd' }, { tools: [] }),
      ]);
      const stored = await projects.getLive(p._id) as { aclVersion?: number; visibility?: string; name?: string } | null;
      expect([stored?.aclVersion, stored?.visibility, stored?.name]).to.deep.equal([1, 'org', 'W']);
      expect(await projects.accessMark(p._id)).to.equal('1:a');
    });

    it('transferOwner moves live projects to the new owner, drops their member row, and is idempotent', async () => {
      const org = fx.newId();
      const [from, to] = [fx.newId(), fx.newId()];
      const p = await projects.create(org, from, { ...base, name: 'Owned' });
      await projects.upsertMembers(p._id, [{ principalId: to, principalType: 'user', role: 'viewer' }], from);
      expect(await projects.transferOwner(org, from, to)).to.deep.equal([p._id]);
      const moved = await projects.getLive(p._id);
      expect(moved).to.include({ userId: to });
      expect(moved!.members.some((m) => m.principalId === to)).to.equal(false);
      expect(await projects.transferOwner(org, from, to)).to.deep.equal([]);
    });

    it('transferOwner starts no write once its signal has aborted', async () => {
      const org = fx.newId();
      const [from, to] = [fx.newId(), fx.newId()];
      const p = await projects.create(org, from, { ...base, name: 'Kept' });
      const stopped = new AbortController();
      stopped.abort(new Error('batch given up'));
      let failed = false;
      await projects.transferOwner(org, from, to, undefined, stopped.signal).catch(() => {
        failed = true;
      });
      expect(failed).to.equal(true);
      expect(await projects.getLive(p._id)).to.include({ userId: from });
    });

    it('links a collection for only one of several racing callers', async () => {
      const p = await projects.create(fx.newId(), fx.newId(), { ...base, name: 'R' });
      const results = await Promise.all(['k1', 'k2', 'k3', 'k4'].map((k) => projects.claimLinkedKb(p._id, null, k)));
      expect(results.filter(Boolean)).to.have.length(1);
      const winner = results.find(Boolean);
      expect((await projects.getLive(p._id))?.linkedKnowledgeBaseId).to.equal(winner?.linkedKnowledgeBaseId);
      expect(await projects.claimLinkedKb(p._id, 'wrong', 'k9')).to.equal(null);
      expect((await projects.claimLinkedKb(p._id, winner?.linkedKnowledgeBaseId ?? null, 'k9'))?.linkedKnowledgeBaseId).to.equal('k9');
    });

    it('links a collection only while the sharing is as it was read', async () => {
      const [org, owner, u, v] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
      const p = await projects.create(org, owner, { ...base, name: 'S' });
      const claim = async (kb: string, seen: Awaited<ReturnType<typeof projects.getLive>>) => {
        const before = (await projects.getLive(p._id))!.linkedKnowledgeBaseId ?? null;
        return (await projects.claimLinkedKb(p._id, before, kb, seen!))?.linkedKnowledgeBaseId ?? null;
      };
      const member = (principalId: string, role: 'viewer' | 'editor', principalType: 'user' | 'team' = 'user') =>
        projects.upsertMembers(p._id, [{ principalId, principalType, role }], owner);

      let seen = await projects.getLive(p._id);
      expect(await claim('k0', seen), 'private, no members').to.equal('k0');
      const changes: Array<[string, () => Promise<unknown>]> = [
        ['a first member', () => member(u, 'viewer')],
        ['another role', () => member(u, 'editor')],
        ['a team', () => member('team-graph-id', 'viewer', 'team')],
        ['open to the organization', () => projects.update(p._id, { visibility: 'org' })],
        ['private again', () => projects.update(p._id, { visibility: 'private' })],
        ['a member less', () => projects.removeMember(p._id, u, 'user')],
        ['a team less', () => projects.removeMember(p._id, 'team-graph-id', 'team')],
      ];
      for (const [i, [label, change]] of changes.entries()) {
        await change();
        expect(await claim('late', seen), label).to.equal(null);
        seen = await projects.getLive(p._id);
        expect(await claim(`k${String(i + 1)}`, seen), `${label}, read again`).to.equal(`k${String(i + 1)}`);
      }

      // Another member in the place of the first one, and a change that is not about sharing.
      await member(u, 'viewer');
      seen = await projects.getLive(p._id);
      await projects.removeMember(p._id, u, 'user');
      await member(v, 'viewer');
      expect(await claim('late', seen), 'another member').to.equal(null);
      seen = await projects.getLive(p._id);
      await projects.update(p._id, { name: 'renamed' });
      expect(await claim('k-renamed', seen), 'a new name').to.equal('k-renamed');

      await projects.markDeleted(p._id, owner);
      expect(await projects.claimLinkedKb(p._id, 'k-renamed', 'late', seen!), 'deleted').to.equal(null);
    });

    const whileSaving =
      r.whileSaving ??
      (async <T>(save: () => Promise<T>, meanwhile: () => Promise<unknown>) => (await Promise.all([save(), meanwhile()]))[0]);
    const undone: Array<[string, (id: string, org: string, owner: string, u: string) => Promise<unknown>, string | null]> = [
      ['a role lowered', (id, _org, owner, u) => projects.upsertMembers(id, [{ principalId: u, principalType: 'user', role: 'viewer' }], owner), 'viewer'],
      ['a deleted user taken out', (_id, org, _owner, u) => projects.removeUserFromAll(org, u), null],
      ['the project given to one of its members', (_id, org, owner, u) => projects.transferOwner(org, owner, u), null],
    ];
    for (const [label, meanwhile, roleLeft] of undone) {
      it(`removing a member at the same moment does not undo ${label}`, async () => {
        const [org, owner, u, v] = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
        const p = await projects.create(org, owner, { ...base, name: 'Older members' });
        await projects.upsertMembers(
          p._id,
          [
            { principalId: u, principalType: 'user', role: 'editor' },
            { principalId: v, principalType: 'user', role: 'viewer' },
          ],
          owner,
        );
        const remove = () => projects.removeMember(p._id, v, 'user');
        const removed = await whileSaving(
          () =>
            remove().then(
              () => true,
              (error) => {
                expect(error).to.be.instanceOf(VersionConflictError);
                return false;
              },
            ),
          () => meanwhile(p._id, org, owner, u),
        );
        const roles = async () => new Map((await projects.getLive(p._id))!.members.map((m) => [m.principalId, m.role]));
        expect((await roles()).get(u) ?? null).to.equal(roleLeft);
        expect((await roles()).has(v)).to.equal(!removed);
        await remove();
        expect([...(await roles()).keys()]).to.deep.equal(roleLeft ? [u] : []);
      });
    }

    const overlaps: Array<[string, (id: string, u: string, owner: string) => ReturnType<ProjectRepository['update']>, string | null, boolean]> = [
      ['made private', (id) => projects.update(id, { visibility: 'private' }), 'WRITER', false],
      ['a member removed', (id, u) => projects.removeMember(id, u, 'user'), null, true],
      ['an editor made a viewer', (id, u, owner) => projects.upsertMembers(id, [{ principalId: u, principalType: 'user', role: 'viewer' }], owner), 'READER', true],
    ];
    // Not in a `describe` of their own: a suite that registers some blocks by name would leave it out.
    for (const [label, save, roleLeft, orgLeft] of overlaps) {
      it(`a collection linked during a save ends with the access the project gives: ${label}`, async () => {
        const [org, owner, u] = [fx.newId(), fx.newId(), fx.newId()];
        const p = await projects.create(org, owner, { ...base, name: 'Overlap' });
        await projects.update(p._id, { visibility: 'org' });
        await projects.upsertMembers(p._id, [{ principalId: u, principalType: 'user', role: 'editor' }], owner);
        const seen = (await projects.getLive(p._id))!;

        // The collection as the first upload made it: shared the way the project was read.
        const access = new Map([[owner, 'OWNER'], [u, 'WRITER']]);
        const teams = new Set([`all_${org}`]);
        const connector = sinon.stub(connectorUtils, 'executeConnectorCommand').callsFake((async (_uri: string, method: string, _headers: unknown, body: any) => {
          for (const id of body?.userIds ?? []) {
            if (method === 'POST') access.set(id, body.role);
            else access.delete(id);
          }
          for (const id of body?.teamIds ?? []) {
            if (method === 'POST') teams.add(id);
            else teams.delete(id);
          }
          const permissions = [...[...access].map(([userId, role]) => ({ id: userId, userId, role })), ...[...teams].map((id) => ({ id }))];
          return { statusCode: 200, data: { permissions } };
        }) as never);
        setProjectRepository(projects);
        try {
          const saved = await whileSaving(
            () => save(p._id, u, owner),
            () => projects.claimLinkedKb(p._id, null, 'kb-overlap', seen),
          );
          // As in a request: only a signed-in user gives access to a project's files.
          await runWithOrgContext(makeOrgContext({ orgId: org, userId: owner, kind: 'user', source: 'jwt' }), () =>
            runWithRequestContext({ rootId: 'overlap', orgId: org, userId: owner }, () =>
              ProjectKnowledgeBaseService.syncMemberPermissions({ connectorBackend: 'http://connectors', jwtSecret: 'overlap-secret', scopedJwtSecret: 'overlap-secret' } as never, {}, saved!)));
        } finally {
          setProjectRepository();
          connector.restore();
        }

        // Not linked: the first upload removes that collection and starts again.
        if (!(await projects.getLive(p._id))!.linkedKnowledgeBaseId) return;
        expect([access.get(owner), access.get(u) ?? null, teams.size === 1]).to.deep.equal(['OWNER', roleLeft, orgLeft]);
      });
    }

    it('bumps the activity time', async () => {
      const p = await projects.create(fx.newId(), fx.newId(), { ...base, name: 'T' });
      await new Promise((r) => setTimeout(r, 5));
      await projects.touchActivity(p._id);
      expect((await projects.getLive(p._id))!.lastActivityAt).to.be.greaterThan(p.lastActivityAt);
    });

    it('a call bound to one org finds and changes nothing of another org, by id alone', async () => {
      const [orgA, orgB] = [fx.newId(), fx.newId()];
      const owner = fx.newId();
      const asOrg = <T>(org: string, fn: () => Promise<T>): Promise<T> =>
        runWithOrgContext(makeOrgContext({ orgId: org, userId: owner, kind: 'user', source: 'jwt' }), fn);
      const p = await projects.create(orgB, owner, { ...base, name: 'B' });
      const gone = await projects.create(orgB, owner, { ...base, name: 'BGone' });
      await projects.markDeleted(gone._id, owner);
      const before = await projects.getLive(p._id);
      await asOrg(orgA, async () => {
        expect(await projects.getLive(p._id), 'getLive').to.equal(null);
        expect(await projects.getDeleted(gone._id), 'getDeleted').to.equal(null);
        expect(await projects.update(p._id, { name: 'stolen' }), 'update').to.equal(null);
        expect(await projects.setPinned(p._id, owner, true, false), 'setPinned').to.equal(null);
        expect(await projects.upsertMembers(p._id, [{ principalId: fx.newId(), principalType: 'user', role: 'editor' }], owner), 'upsertMembers').to.equal(null);
        expect(await projects.removeMember(p._id, owner, 'user'), 'removeMember').to.equal(null);
        expect(await projects.isLiveWithoutTeamMembers(p._id), 'isLiveWithoutTeamMembers').to.equal(false);
        expect(await projects.claimLinkedKb(p._id, null, 'kb-stolen'), 'claimLinkedKb').to.equal(null);
        expect(await projects.accessMark(p._id), 'accessMark').to.equal(undefined);
        expect(await projects.moveAccessMark(p._id, null, '1:a'), 'moveAccessMark').to.equal(false);
        await projects.touchActivity(p._id);
        expect(await projects.markDeleted(p._id, owner), 'markDeleted').to.equal(null);
      });
      expect(await projects.getLive(p._id)).to.deep.equal(before);
      expect((await projects.getDeleted(gone._id))?._id).to.equal(gone._id);
      // the same calls bound to the project's own org still find it
      expect((await asOrg(orgB, () => projects.getLive(p._id)))?._id).to.equal(p._id);
      expect(await asOrg(orgB, () => projects.isLiveWithoutTeamMembers(p._id))).to.equal(true);
    });
  });

  describe('connectors config', () => {
    it('creates enabled, finds, and enables again', async () => {
      const org = fx.newId();
      const u1 = fx.newId();
      const u2 = fx.newId();
      expect(await connectors.find(org, 'Google Workspace')).to.equal(null);
      expect(await connectors.enable(org, 'Google Workspace', u1)).to.equal(null);
      const created = await connectors.createEnabled(org, 'Google Workspace', u1);
      expect(created).to.include({ orgId: org, name: 'Google Workspace', isEnabled: true, lastUpdatedBy: u1 });
      const again = await connectors.enable(org, 'Google Workspace', u2);
      expect(again).to.include({ isEnabled: true, lastUpdatedBy: u2, _id: created!._id });
      expect(await connectors.find(fx.newId(), 'Google Workspace')).to.equal(null);
    });
  });

  describe('slack thread', () => {
    it('upserts one link per thread, bot and person', async () => {
      const t = uniq('t');
      expect(await slack.getConversationId(t, 'b1', 'a@x.io')).to.equal(null);
      await slack.saveConversationId({ threadId: t, botId: 'b1', email: 'a@x.io', conversationId: 'c1' });
      await slack.saveConversationId({ threadId: t, botId: 'b1', email: 'a@x.io', conversationId: 'c2' });
      await slack.saveConversationId({ threadId: t, botId: 'b2', email: 'a@x.io', conversationId: 'c3' });
      expect(await slack.getConversationId(t, 'b1', 'a@x.io')).to.equal('c2');
      expect(await slack.getConversationId(t, 'b2', 'a@x.io')).to.equal('c3');
      expect(await slack.getConversationId(t, 'b1', 'other@x.io')).to.equal(null);
    });

    it('removes the links to purged conversations only', async () => {
      const t = uniq('t');
      const gone = uniq('c');
      const kept = uniq('c');
      await slack.saveConversationId({ threadId: t, botId: 'b1', email: 'a@x.io', conversationId: gone });
      await slack.saveConversationId({ threadId: t, botId: 'b2', email: 'a@x.io', conversationId: kept });
      const org = (await (r.installOrg ?? (() => getIdentityPort().oldestOrgId()))()) ?? '';
      expect(await slack.deleteByConversationIds(org, [gone])).to.equal(1);
      expect(await slack.deleteByConversationIds(org, [gone])).to.equal(0);
      expect(await slack.getConversationId(t, 'b1', 'a@x.io')).to.equal(null);
      expect(await slack.getConversationId(t, 'b2', 'a@x.io')).to.equal(kept);
    });
  });

  describe('delegation', () => {
    it('grants once, counts, lists newest first, revokes', async () => {
      const org = fx.newId();
      const sa = fx.newId();
      const s1 = fx.newId();
      const s2 = fx.newId();
      const by = fx.newId();
      expect(await delegation.isAllowed(org, sa, s1)).to.equal(false);
      const g1 = await delegation.grant({ orgId: org, serviceAccountId: sa, subjectUserId: s1, grantedBy: by, reason: 'r' });
      expect(g1.created).to.equal(true);
      expect(g1.row).to.include({ orgId: org, serviceAccountId: sa, subjectUserId: s1, grantedBy: by, reason: 'r' });
      const dup = await delegation.grant({ orgId: org, serviceAccountId: sa, subjectUserId: s1, grantedBy: fx.newId() });
      expect(dup.created).to.equal(false);
      expect(dup.row._id).to.equal(g1.row._id);
      await new Promise((r) => setTimeout(r, 5));
      await delegation.grant({ orgId: org, serviceAccountId: sa, subjectUserId: s2, grantedBy: by });
      expect(await delegation.countFor(org, sa)).to.equal(2);
      expect((await delegation.listFor(org, sa)).map((r) => r.subjectUserId)).to.deep.equal([s2, s1]);
      expect(await delegation.isAllowed(org, sa, s1)).to.equal(true);
      expect(await delegation.isAllowed(fx.newId(), sa, s1)).to.equal(false);
      expect(await delegation.revoke(org, sa, s1)).to.equal(true);
      expect(await delegation.revoke(org, sa, s1)).to.equal(false);
      expect(await delegation.revokeAllFor(org, sa)).to.equal(1);
      expect(await delegation.countFor(org, sa)).to.equal(0);
    });

    it("revokeAllForSubject removes only that subject's grants in the organisation", async () => {
      const org = fx.newId();
      const [sa1, sa2, s1, s2, by] = [fx.newId(), fx.newId(), fx.newId(), fx.newId(), fx.newId()];
      await delegation.grant({ orgId: org, serviceAccountId: sa1, subjectUserId: s1, grantedBy: by });
      await delegation.grant({ orgId: org, serviceAccountId: sa2, subjectUserId: s1, grantedBy: by });
      await delegation.grant({ orgId: org, serviceAccountId: sa1, subjectUserId: s2, grantedBy: by });
      expect(await delegation.revokeAllForSubject(org, s1)).to.equal(2);
      expect(await delegation.isAllowed(org, sa1, s1)).to.equal(false);
      expect(await delegation.isAllowed(org, sa1, s2)).to.equal(true);
    });

    it('records events and lists them newest first for an organisation or one account', async () => {
      const org = fx.newId();
      const sa1 = fx.newId();
      const sa2 = fx.newId();
      await delegation.recordEvent({ orgId: org, serviceAccountId: sa1, subjectUserId: fx.newId(), requestedSubject: 'a'.repeat(400), outcome: 'granted', scopes: ['s'] });
      await new Promise((r) => setTimeout(r, 5));
      await delegation.recordEvent({ orgId: org, serviceAccountId: sa2, requestedSubject: 'b@x.io', outcome: 'refused', refusedReason: 'not_on_allow_list' });
      const all = await delegation.listEvents(org, undefined, 10);
      expect(all.map((e) => e.outcome)).to.deep.equal(['refused', 'granted']);
      expect(all[1]!.requestedSubject).to.have.length(320);
      expect(all[1]!.scopes).to.deep.equal(['s']);
      expect(all[0]!.scopes).to.deep.equal([]);
      expect((await delegation.listEvents(org, sa1, 10)).map((e) => e.outcome)).to.deep.equal(['granted']);
      expect(await delegation.listEvents(org, undefined, 1)).to.have.length(1);
      expect(await delegation.listEvents(fx.newId(), undefined, 10)).to.deep.equal([]);
    });
  });
}

export function describeMetricsContract(fx: OrgFixture): void {
  const { orgs, metrics, users } = fx;
  const newOrg = (extra: Record<string, unknown> = {}) => createOrgLikeSignUp(fx, orgInput(extra));

  describe('org metrics job', () => {
    it('counts live accounts per organisation and lists live organisations and sign-in configs', async () => {
      const { org, adminUserId } = await newOrg();
      await users.create(org._id, { email: `${uniq('m')}@x.io`, fullName: 'M' });
      const removed = await users.create(org._id, { email: `${uniq('r')}@x.io`, fullName: 'R' });
      await users.markDeleted(org._id, removed._id);
      const counts = await metrics.countUsersByOrg();
      expect(counts.find((c) => c._id === org._id)?.count).to.equal(2);
      const live = await metrics.listLiveOrgs();
      expect(live.find((o) => o._id === org._id)).to.include({ accountType: 'business', domain: 'acme.example.com' });
      const cfgs = await metrics.listLiveAuthConfigs();
      const mine = cfgs.find((c) => c.orgId === org._id);
      expect(mine?.authSteps?.[0]!.allowedMethods?.[0]!.type).to.equal('password');
      await orgs.softDelete(org._id);
      expect((await metrics.listLiveOrgs()).some((o) => o._id === org._id)).to.equal(false);
      expect(adminUserId).to.be.a('string');
    });
  });
}

export function describeLookupContract(fx: OrgFixture): void {
  const { users, groups } = fx;
  const newOrg = (extra: Record<string, unknown> = {}) => createOrgLikeSignUp(fx, orgInput(extra));

  describe('user and group lookups added with these repositories', () => {
    it('answers field-limited reads', async () => {
      const { org, adminUserId } = await newOrg();
      const svc = await users.create(org._id, { email: `${uniq('s')}@x.io`, fullName: 'Svc', kind: 'service' });
      const human = await users.create(org._id, { email: `${uniq('h')}@x.io`, fullName: 'Hu', firstName: 'H', lastName: 'U' });
      expect(await users.getLiveFields(org._id, svc._id, ['fullName', 'isDisabled'], { serviceOnly: true })).to.include({ fullName: 'Svc' });
      expect(await users.getLiveFields(org._id, human._id, ['fullName'], { serviceOnly: true })).to.equal(null);
      expect(await users.getLiveFields(org._id, human._id, ['fullName', 'role'])).to.include({ fullName: 'Hu' });
      expect(await users.getLiveFields(fx.newId(), human._id, ['fullName'])).to.equal(null);
      expect(await users.getByIdOrEmail(org._id, { id: human._id }, ['email'])).to.include({ email: human.email });
      expect(await users.getByIdOrEmail(org._id, { email: human.email }, ['_id'])).to.include({ _id: human._id });
      expect(await users.getByIdOrEmail(fx.newId(), { email: human.email }, ['_id'])).to.equal(null);
      const listed = await users.listFieldsByIds([human._id, svc._id, fx.newId()], ['email']);
      expect(listed.map((u) => u.email)).to.have.members([human.email, svc.email]);
      expect(await users.getOldestId(org._id)).to.equal(adminUserId);
      expect(await users.getOldestId(fx.newId())).to.equal(null);
      await users.markDeleted(org._id, human._id);
      expect((await users.getAnyById(human._id))?._id).to.equal(human._id);
      expect(await users.getAnyById(fx.newId())).to.equal(null);
      expect(await users.getLiveByEmail(org._id, human.email)).to.equal(null);
      expect((await users.getLiveByEmail(org._id, svc.email))?._id).to.equal(svc._id);
      expect(await users.getContact(svc._id)).to.include({ fullName: 'Svc', email: svc.email });
      const names = await users.listNamesByIds(org._id, [human._id, svc._id, adminUserId]);
      expect(names.map((u) => u._id)).to.have.members([svc._id, adminUserId]);
    });

    it('lists member ids of the live groups of the given types', async () => {
      const { org, adminUserId } = await newOrg();
      const custom = await groups.create(org._id, { name: uniq('c'), type: 'custom' });
      const other = await users.create(org._id, { email: `${uniq('g')}@x.io`, fullName: 'G' });
      await groups.addMembers(org._id, [custom._id], [other._id]);
      expect(await groups.memberIdsOfTypes(org._id, ['everyone'])).to.deep.equal([adminUserId]);
      expect(await groups.memberIdsOfTypes(org._id, ['custom'])).to.deep.equal([other._id]);
      expect((await groups.memberIdsOfTypes(org._id, ['everyone', 'custom'])).sort()).to.deep.equal([adminUserId, other._id].sort());
      expect(await groups.memberIdsOfTypes(org._id, ['admin'])).to.deep.equal([]);
      await groups.softDelete(org._id, custom._id);
      expect(await groups.memberIdsOfTypes(org._id, ['custom'])).to.deep.equal([]);
      expect(await groups.memberIdsOfTypes(fx.newId(), ['everyone'])).to.deep.equal([]);
    });
  });
}
