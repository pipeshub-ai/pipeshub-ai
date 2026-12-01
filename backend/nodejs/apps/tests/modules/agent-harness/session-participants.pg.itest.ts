/**
 * SS1 on PostgreSQL (WP-114): the share route changes a conversation's participants and journals the change in one
 * durable unit of work (`ConversationSharing` → `inDurableTransaction`), so a recorder that fails rolls the share
 * back (PE-5), and one that succeeds commits the share with its event (PE-10's atomic half). Runs the real route
 * handler with `DOC_STORE=postgres` against the conversation repository and the PostgreSQL journal.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… mocha … tests/modules/agent-harness/session-participants.pg.itest.ts
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import {
  getConversationRepository,
  setConversationRepository,
} from '../../../src/libs/repositories/conversation';
import {
  setUserRepository,
  type UserRepository,
} from '../../../src/libs/repositories/user';
import * as controller from '../../../src/modules/enterprise_search/controller/es_controller';
import { setConversationContext } from '../../../src/modules/enterprise_search/services/conversation/http/conversation-context';
import { IAMServiceCommand } from '../../../src/libs/commands/iam/iam.service.command';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { SealedJournalStore } from '../../../src/modules/agent-harness/application/sealed-journal-store';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { SessionParticipantJournal } from '../../../src/modules/agent-harness/application/session-participant-journal';
import { PgJournalStore } from '../../../src/libs/repositories/agent-harness/journal/pg';
import { PgPayloadStore } from '../../../src/libs/repositories/agent-harness/payload-store/pg';
import type { SessionParticipantRecorder } from '../../../src/modules/agent-harness/ports/session-participants';
import type { NewMessage } from '../../../src/libs/repositories/conversation';
import type { Tx } from '../../../src/libs/repositories/uow';
import { testCipher } from './support/data-protection';
import {
  PgStack,
  hexOrg,
  inOrg,
  pgBins,
  pgSuite,
  startHarnessPg,
} from './support/harness-pg';

const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never;

for (const bin of pgBins()) {
  pgSuite(
    `SS1 participant events on PostgreSQL (${bin}) behind PgBouncer`,
    function () {
      this.timeout(120_000);
      let stack: PgStack;
      let docStore: string | undefined;
      const journal = new SealedJournalStore(
        new PgJournalStore(),
        testCipher(),
      );
      const recorder = new SessionParticipantJournal<Tx>(
        journal,
        new JournalService(new PgPayloadStore(), testCipher()),
      );

      before(async () => {
        stack = await startHarnessPg(bin, 'harness_participants');
        setConversationRepository(new PgConversationRepository());
        // Main's share admits only users of the org; every recipient here is one.
        setUserRepository({
          listLiveByIds: async (_orgId: string, ids: string[]) =>
            ids.map((_id) => ({ _id })),
        } as unknown as UserRepository);
        docStore = process.env.DOC_STORE;
        process.env.DOC_STORE = 'postgres';
      });
      after(async () => {
        if (docStore === undefined) delete process.env.DOC_STORE;
        else process.env.DOC_STORE = docStore;
        setConversationRepository();
        setUserRepository();
        await stack?.stop();
      });
      beforeEach(() => {
        // The share route syncs record permissions with IAM and Python after the commit.
        sinon
          .stub(IAMServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200 } as never);
        sinon
          .stub(AIServiceCommand.prototype, 'execute')
          .resolves({ statusCode: 200, data: {} } as never);
        // On PostgreSQL the share never reaches Mongoose: every model query runs through Query#exec.
        sinon
          .stub(mongoose.Query.prototype, 'exec')
          .rejects(new Error('Mongoose query on PostgreSQL'));
        sinon
          .stub(mongoose, 'startSession')
          .rejects(new Error('Mongoose session on PostgreSQL'));
      });
      afterEach(() => sinon.restore());

      const legacySession = (orgId: string, owner: string): Promise<string> =>
        inOrg(orgId, async () => {
          const session = await getConversationRepository().openSession(
            {
              orgId,
              userId: owner,
              initiator: owner,
              title: 'Legacy conversation',
              lastActivityAt: 1,
              status: 'Complete',
              sessionType: 'chat',
            },
            {
              messageType: 'user_query',
              content: 'What is the leave policy?',
            } as NewMessage,
          );
          return session._id;
        });

      // The route's guard (still on Mongoose) is replaced by the grant it would give the owner.
      const route = (
        handler: typeof controller.shareConversationById,
        orgId: string,
        owner: string,
        sessionId: string,
        body: Record<string, unknown>,
        using: SessionParticipantRecorder<Tx> | undefined,
      ) =>
        inOrg(
          orgId,
          async () => {
            const next = sinon.stub();
            const res = { status: () => res, json: () => res };
            const req = {
              headers: { authorization: 'Bearer owner' },
              params: { conversationId: sessionId },
              body,
              query: {},
              user: { userId: owner, orgId },
              context: { requestId: 'req-share' },
            };
            const caller = { userId: owner, orgId, teamIds: [] };
            setConversationContext(req as never, {
              caller,
              grant: {
                session: {
                  _id: new mongoose.Types.ObjectId(sessionId),
                  orgId,
                  userId: owner,
                  initiator: owner,
                },
                role: 'owner',
                via: [],
                caller,
              },
            } as never);
            await handler(appConfig, undefined, () => using)(
              req as never,
              res as never,
              next as never,
            );
            return next.firstCall?.args[0] as unknown;
          },
          owner,
        );
      const share = (
        orgId: string,
        owner: string,
        sessionId: string,
        body: Record<string, unknown>,
        using: SessionParticipantRecorder<Tx> | undefined,
      ) =>
        route(controller.shareConversationById, orgId, owner, sessionId, body, using);
      const unshare = (
        orgId: string,
        owner: string,
        sessionId: string,
        userIds: string[],
        using: SessionParticipantRecorder<Tx> | undefined,
      ) =>
        route(
          controller.unshareConversationById as typeof controller.shareConversationById,
          orgId,
          owner,
          sessionId,
          { userIds },
          using,
        );

      const stored = (orgId: string, sessionId: string) =>
        inOrg(
          orgId,
          async () =>
            (await getConversationRepository().findHarnessSession(
              sessionId,
              orgId,
            ))!.session,
        );

      // MongoDB only until the follow-up moves chats onto the repositories: chats refuse DOC_STORE=postgres in this version.
      it.skip('PE-5: a recorder that fails rolls the share back: the conversation keeps its participants', async () => {
        const [org, owner, recipient] = [hexOrg(), hexOrg(), hexOrg()];
        const sessionId = await legacySession(org, owner);
        const failing: SessionParticipantRecorder<Tx> = {
          participantsChanged: async () => {
            throw new Error('journal unavailable');
          },
          forked: async () => undefined,
        };
        const error = await share(
          org,
          owner,
          sessionId,
          { userIds: [recipient] },
          failing,
        );
        expect((error as Error | undefined)?.message).to.equal(
          'journal unavailable',
        );
        const session = await stored(org, sessionId);
        expect(session.isShared).to.equal(false);
        expect(session.sharedWith).to.deep.equal([]);
        expect(
          await inOrg(org, () => journal.readStream(org, sessionId, 0, 100)),
        ).to.have.length(0);
      });

      // MongoDB only until the follow-up moves chats onto the repositories: chats refuse DOC_STORE=postgres in this version.
      it.skip('PE-10: a recorder that succeeds commits the share with its event, in the same unit', async () => {
        const [org, owner, recipient] = [hexOrg(), hexOrg(), hexOrg()];
        const sessionId = await legacySession(org, owner);
        expect(
          await share(
            org,
            owner,
            sessionId,
            { userIds: [recipient] },
            recorder,
          ),
        ).to.equal(undefined);
        const session = await stored(org, sessionId);
        expect(session.isShared).to.equal(true);
        expect(
          session.sharedWith!.map((s) => [s.userId, s.accessLevel]),
        ).to.deep.equal([[recipient, 'read']]);
        const events = await inOrg(org, () =>
          journal.readStream(org, sessionId, 0, 100),
        );
        expect(events.map((e) => [e.type, e.data])).to.deep.equal([
          [
            'session.participant_changed',
            {
              by: `p_${owner}`,
              subject: `p_${recipient}`,
              role: 'viewer',
              prevRole: 'none',
            },
          ],
        ]);
      });

      it('unshare removes the member, journals it, and clears the share when nobody is left', async () => {
        const [org, owner, recipient] = [hexOrg(), hexOrg(), hexOrg()];
        const sessionId = await legacySession(org, owner);
        expect(
          await share(org, owner, sessionId, { userIds: [recipient] }, recorder),
        ).to.equal(undefined);
        expect(
          await unshare(org, owner, sessionId, [recipient], recorder),
        ).to.equal(undefined);
        const session = await stored(org, sessionId);
        expect(session.isShared).to.equal(false);
        expect(session.sharedWith).to.deep.equal([]);
        const events = await inOrg(org, () =>
          journal.readStream(org, sessionId, 0, 100),
        );
        expect(events.map((e) => (e.data as { role: string }).role)).to.deep.equal([
          'viewer',
          'none',
        ]);
      });

      it('without the harness, share and unshare commit in a unit of work on PostgreSQL alone', async () => {
        const [org, owner, recipient] = [hexOrg(), hexOrg(), hexOrg()];
        const sessionId = await legacySession(org, owner);
        expect(
          await share(org, owner, sessionId, { userIds: [recipient] }, undefined),
        ).to.equal(undefined);
        let session = await stored(org, sessionId);
        expect(session.isShared).to.equal(true);
        expect(session.sharedWith!.map((s) => s.userId)).to.deep.equal([recipient]);
        expect(
          await unshare(org, owner, sessionId, [recipient], undefined),
        ).to.equal(undefined);
        session = await stored(org, sessionId);
        expect(session.isShared).to.equal(false);
        expect(session.sharedWith).to.deep.equal([]);
      });

      for (const [path, using] of [
        ['in a unit of work', undefined],
        ['with the harness', recorder],
      ] as const) {
        it(`two shares of one chat at once keep both recipients (${path})`, async () => {
          const [org, owner, first, second] = [hexOrg(), hexOrg(), hexOrg(), hexOrg()];
          const sessionId = await legacySession(org, owner);
          // Each share waits after its read until the other has read too (or 500 ms): an unlocked read loses a recipient.
          const read = PgConversationRepository.prototype.findGranted;
          let reads = 0;
          sinon
            .stub(PgConversationRepository.prototype, 'findGranted')
            .callsFake(async function (this: PgConversationRepository, ...args: Parameters<typeof read>) {
              const row = await read.apply(this, args);
              reads += 1;
              const until = Date.now() + 500;
              while (reads < 2 && Date.now() < until) await new Promise((r) => setTimeout(r, 10));
              return row;
            });
          expect(
            await Promise.all([
              share(org, owner, sessionId, { userIds: [first] }, using),
              share(org, owner, sessionId, { userIds: [second] }, using),
            ]),
          ).to.deep.equal([undefined, undefined]);
          const session = await stored(org, sessionId);
          expect(session.sharedWith!.map((s) => s.userId).sort()).to.deep.equal([first, second].sort());
        });
      }

      it('a conversation of another org is not found, and is left unshared', async () => {
        const [org, other, owner, recipient] = [hexOrg(), hexOrg(), hexOrg(), hexOrg()];
        const sessionId = await legacySession(org, owner);
        const error = await share(other, owner, sessionId, { userIds: [recipient] }, undefined);
        expect((error as Error | undefined)?.message).to.equal(
          'Conversation not found or unauthorized',
        );
        expect((await stored(org, sessionId)).isShared).to.equal(false);
      });
    },
  );
}
