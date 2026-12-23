/**
 * The start-up move-out's page read on PostgreSQL (`listAgentSessionsInProjects`): with many chats in projects and many
 * agent chats, it reads only the live agent chats in a project, through their partial index, and none once they are
 * moved out. The plan is that of the statement the repository sent, run as the repository runs it (the jobs role,
 * across organisations).
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… [AGENT_PAGE_CHATS=300000]
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { withJobsUow } from '../../src/libs/db';
import { system } from '../../src/libs/context/orgContext';
import { PgConversationRepository } from '../../src/libs/repositories/conversation/pg';
import { AgentChatsOutOfProjectsMigration } from '../../src/modules/configuration_manager/services/migrations/agent_chats_out_of_projects.migration';
import { PG_BINS, PgStack, haveStack, startPgStack } from './pg-store-harness';

const CHATS = Number(process.env.AGENT_PAGE_CHATS ?? 30000);
const TAG = 'conversation.agent_sessions_in_projects_page';

interface PlanNode {
  'Node Type': string;
  'Index Name'?: string;
  'Relation Name'?: string;
  'Actual Rows'?: number;
  Plans?: PlanNode[];
}
const nodesOf = (n: PlanNode): PlanNode[] => [n, ...(n.Plans ?? []).flatMap(nodesOf)];

for (const bin of PG_BINS.length ? PG_BINS : ['none']) {
  (haveStack ? describe : describe.skip)(`agent chats in projects: the page read on PostgreSQL (${bin})`, function () {
    this.timeout(600_000);
    let stack: PgStack;
    const repo = new PgConversationRepository();
    before(async () => {
      stack = await startPgStack(bin, 'agent_in_project', { jobs: true });
      await stack.admin(async (c) => {
        // 20% plain chats in a project, 30% agent chats in none, 1% deleted agent chats in a project; three live agent
        // chats in a project.
        await c.query(
          `INSERT INTO conversation.chat_sessions (org_id, id, session_type, user_id, initiator, agent_key, project_id, project_visibility, is_deleted, created_at, updated_at, last_activity_at)
           SELECT lpad(to_hex(g % 400 + 1), 24, '0'), lpad(to_hex(g + 268435456), 24, '0'),
                  CASE WHEN g % 100 < 31 OR g <= 3 THEN 'agent' ELSE 'chat' END,
                  lpad(to_hex(g % 5000 + 1), 24, '0'), lpad(to_hex(g % 5000 + 1), 24, '0'),
                  CASE WHEN g % 100 < 31 OR g <= 3 THEN 'agent-x' END,
                  CASE WHEN g % 100 >= 80 OR g % 100 = 30 OR g <= 3 THEN lpad(to_hex(g % 900 + 1), 24, 'a') END,
                  CASE WHEN g % 100 >= 80 OR g % 100 = 30 OR g <= 3 THEN 'private' END,
                  g > 3 AND g % 100 = 30,
                  now(), now(), now()
             FROM generate_series(1, $1::int) g`,
          [CHATS],
        );
        await c.query('ANALYZE conversation.chat_sessions');
      });
    });
    after(async () => {
      await stack?.stop();
    });

    /** The plan of the page read the repository last sent, run as it runs it, and how long it took. */
    const planOfPage = async (): Promise<{ nodes: PlanNode[]; ms: number }> => {
      const sent = stack.catalog.toJSON().statements.find((s) => s.tag === TAG);
      expect(sent, 'the repository sent the page read').to.not.equal(undefined);
      const [row] = await system('explain the move-out page', () =>
        withJobsUow({ write: false }, async (k) =>
          (await k.query<{ 'QUERY PLAN': Array<{ Plan: PlanNode; 'Execution Time': number }> }>(
            `/* pipeshub:test.explain_agent_page */ EXPLAIN (ANALYZE, FORMAT JSON) ${sent!.sql}`,
            sent!.args,
          )).rows,
        ),
      );
      const [plan] = row!['QUERY PLAN'];
      return { nodes: nodesOf(plan!.Plan), ms: plan!['Execution Time'] };
    };
    const expectOwnIndex = (nodes: PlanNode[]) => {
      const scans = nodes.filter((n) => /Scan/.test(n['Node Type']));
      expect(scans.map((n) => `${n['Node Type']} ${n['Index Name'] ?? n['Relation Name']}`)).to.deep.equal([
        `${scans[0]!['Node Type']} chat_sessions_agent_in_project`,
      ]);
      expect(scans[0]!['Node Type']).to.match(/^Index (Only )?Scan$/);
    };

    it('reads only the live agent chats in a project, through their index, and none once they are moved out', async () => {
      const page = await repo.listAgentSessionsInProjects(null, 200);
      expect(page.map((s) => s.id)).to.deep.equal([1, 2, 3].map((g) => (g + 268435456).toString(16).padStart(24, '0')));

      const withThree = await planOfPage();
      expectOwnIndex(withThree.nodes);
      expect(Math.max(...withThree.nodes.map((n) => n['Actual Rows'] ?? 0))).to.equal(3);
      console.log(`page read with 3 to move, ${CHATS} chats: ${withThree.ms} ms`);

      const quiet = { info: () => undefined, warn: () => undefined, error: () => undefined, debug: () => undefined };
      expect(await new AgentChatsOutOfProjectsMigration(quiet as never, repo).run()).to.include({ found: 3, moved: 3 });

      expect(await repo.listAgentSessionsInProjects(null, 200)).to.deep.equal([]);
      const none = await planOfPage();
      expectOwnIndex(none.nodes);
      expect(Math.max(...none.nodes.map((n) => n['Actual Rows'] ?? 0))).to.equal(0);
      console.log(`page read with nothing to move, ${CHATS} chats: ${none.ms} ms`);
    });
  });
}
