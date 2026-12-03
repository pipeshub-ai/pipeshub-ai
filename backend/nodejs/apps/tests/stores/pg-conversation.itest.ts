/**
 * The conversation and saved-search repositories on PostgreSQL (Alembic head, row-level security,
 * through PgBouncer): the same contract suites the Mongo stores meet.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { PgSemanticSearchRepository } from '../../src/libs/repositories/semantic-search/pg';
import { describeConversationContract } from './contract/conversation.contract';
import { describeSemanticSearchContract } from './contract/semantic-search.contract';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, scoped, scopedUow, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  suite(`PostgreSQL conversation stores (${bin}) behind PgBouncer`, function () {
    this.timeout(120_000);
    let stack: PgStack;
    const ledger = new OrgLedger();

    before(async () => {
      stack = await startPgStack(bin, undefined, { jobs: true }); // the jobs login reads the harness sweeps across orgs
    });
    after(async () => {
      await stack?.stop();
    });

    describe('ConversationRepository contract', () => {
      describeConversationContract({
        repo: scoped(new PgConversationRepository(), ledger, {
          findIdsByContent: 0, listArtifactMarkerContents: 1, updateUserQueryContent: 1, patchTurnSession: 1, reserveChangeRevs: 1, retireMessages: 1, findLive: 2, findDetail: 2, renameSession: 2, softDeleteGranted: 1, softDeleteAgent: 1, setArchived: 2, applyEditionUpdate: 2, countByProject: 0, listVisibleSummaries: 0, appendMessages: 1, replaceMessage: 1, deleteMessages: 1,
          appendFeedback: 1, findMessage: 1, findOpeningMessage: 1, replaceTitle: 1, countMessages: 1, findLatestQuestionBefore: 1, findAnswers: 1, getCitations: 1, deleteCitations: 1, discardSession: 1,
          listMessageLabels: 0, listMessagesOfRuns: 0, listAnswerClosures: 0, saveAnswerClosures: 0, listShareMarks: 0,
          findGranted: 2, findHarnessSession: 1, setHarnessFields: 1, listIdleSessions: 0, expireIdleSession: 0, sessionDeletionStates: 0,
          listUserSessionsAfter: 0, markAttachmentsRemoved: 0, findAttachmentCarriers: 0,
          listOwnedForHandover: 0, transferOwners: 0, markDeletedForErasure: 0, listSessionIdsAfter: 0, deleteOrgCitations: 0, bumpAclVersion: 0,
          softDeleteByAgent: 0, softDeleteByProject: 0, softDeleteByOwner: 0, citationIdsInUse: 0, markAccessRevoked: 0, markEphemeral: 0,
          listSessionAttachmentRefs: 0, listCarriedAttachments: 0, liveSessionIdsOfProject: 0,
        }),
        uow: scopedUow(),
        transactional: true,
        stripsNul: true,
        aclVersions: false,
        newId,
      });
    });

    describe('SemanticSearchRepository contract', () => {
      describeSemanticSearchContract({
        repo: scoped(new PgSemanticSearchRepository(), ledger, {
          findVisible: 0, listVisible: 0, unarchive: 0, delete: 0, deleteVisible: 0, findCitations: 0,
        }),
        uow: scopedUow(),
        newId,
        countHits: (ids) =>
          stack.admin(async (c) => Number((await c.query('SELECT count(*)::int AS n FROM conversation.citations WHERE id = ANY($1::text[])', [ids])).rows[0].n)),
        setCreatedAt: (id, at) =>
          stack.admin(async (c) => { await c.query('UPDATE conversation.semantic_searches SET created_at = $2 WHERE id = $1', [id, at]) }),
      });
    });
  });
}
