import { expect } from 'chai';
import { spawnSync } from 'child_process';
import { join } from 'path';
import type { CreateSite } from './support/conversation-create-analysis';
import { EDITION_CONVERSATION_SEAM } from '../../support/edition-conversation-seam';

/**
 * A copy of a conversation takes the settings that follow its content from its source (today the memory switch: a
 * copy of a conversation kept out of memory stays out of it). The rule lives in one place, the repository's
 * `createSession({ copyOf })`. This test makes every function that creates a conversation through the repository
 * say whether it copies one, and a copying function name its source on every create. It finds the creates with the
 * TypeScript type checker, by the repository's symbol, as the write-seam test finds writes: an alias, `repo['createSession']`,
 * `openSession`, and a bound or passed method are all seen. What each copy path then stores is pinned on every store by
 * `stores/contract/conversation-changes.contract.ts` ("every path that copies a conversation…") and, for the harness
 * fork, `modules/agent-harness/support/session-fork-contract.ts`. Conversations a listed writer creates by model (the
 * MongoDB durable session at admission) are the write-seam test's to list.
 */

const APPS = join(__dirname, '..', '..', '..');
const SRC = join(APPS, 'src');
const FIX = join(SRC, '__copy_fixtures__');

/** Functions that create a conversation as a copy of another: each create names its source (`copyOf`). */
const COPIES: Readonly<Record<string, string>> = {
  'modules/enterprise_search/utils/fork-conversation.ts::copySessionUpToMessage':
    'the classic fork',
  'modules/enterprise_search/utils/fork-conversation.ts::createCompareBranch':
    'the Compare branch',
  'libs/repositories/agent-harness/session-forks/mongo.ts::commit':
    "the harness's private fork (continue privately), MongoDB",
  'libs/repositories/agent-harness/session-forks/pg.ts::commit':
    "the harness's private fork (continue privately), PostgreSQL",
};

/** Functions that create a new conversation, a copy of nothing: none of their creates names a source. */
const NEW_CONVERSATIONS: Readonly<Record<string, string>> = {
  'modules/enterprise_search/utils/non-streaming-chat.ts::openConversation':
    "a chat's first turn",
  'libs/repositories/agent-harness/chat-session-repository/pg.ts::createDurableSession':
    "a durable chat's session at admission",
  // A build's own places that start a conversation (edition-conversation-seam.ts).
  ...EDITION_CONVERSATION_SEAM.newConversations,
};

/** What the lists must say about the sites found: every function listed, copies naming their source, nothing stale. */
export const copyPathProblems = (
  found: ReadonlyMap<string, readonly CreateSite[]>,
  copies: Readonly<Record<string, string>>,
  fresh: Readonly<Record<string, string>>,
): { problems: string[]; stale: string[] } => {
  const problems: string[] = [];
  const seen = new Set<string>();
  for (const [path, sites] of found) {
    for (const site of sites) {
      const key = `${path}::${site.fn}`;
      seen.add(key);
      const where = `${key}:${String(site.line)} ${site.method}`;
      if (site.use === 'untyped') {
        problems.push(
          `${where} is called on a value typed \`any\`: type it, so the check can see whether it copies`,
        );
      } else if (site.use === 'reference') {
        problems.push(
          `${where} is used without being called (bound, passed or stored): no one can tell whether it copies`,
        );
      } else if (copies[key] !== undefined) {
        if (site.use !== 'named')
          problems.push(
            `${where} copies a conversation but its copyOf is ${site.use}`,
          );
      } else if (fresh[key] !== undefined) {
        // A new conversation must be shown to name no source: a value that may carry one is no proof.
        if (site.use !== 'absent')
          problems.push(
            `${where} starts a conversation but its copyOf is ${site.use}: list it as a copy, or pass no source`,
          );
      } else {
        problems.push(
          `${where} creates a conversation and is not listed: does it copy one (then pass copyOf) or start one?`,
        );
      }
    }
  }
  const stale = [...Object.keys(copies), ...Object.keys(fresh)].filter(
    (key) => !seen.has(key),
  );
  return { problems, stale };
};

/** The bypasses QA found in a regex-based check, and more: each must be a problem. */
const FIXTURES: Record<string, string> = {
  b1_bound: `import { getConversationRepository } from '../libs/repositories/conversation';
export const make = () => { const repo = getConversationRepository(); const create = repo.createSession.bind(repo); return create; };`,
  b2_element_access: `import { getConversationRepository } from '../libs/repositories/conversation';
export const make = (orgId: string) => getConversationRepository()['createSession']({ orgId } as never);`,
  b3_open_session: `import { getConversationRepository } from '../libs/repositories/conversation';
export const copier = (orgId: string) => getConversationRepository().openSession({ orgId } as never, {} as never);`,
  b4_copy_of_undefined: `import { getConversationRepository } from '../libs/repositories/conversation';
export const copier = (orgId: string) => getConversationRepository().createSession({ orgId, copyOf: undefined } as never);`,
  b5_copy_in_new_module: `import { getConversationRepository } from '../libs/repositories/conversation';
export const starter = (orgId: string) => getConversationRepository().createSession({ orgId } as never);
export const sneakyCopy = (orgId: string, src: string) => getConversationRepository().createSession({ orgId, copyOf: src } as never);`,
  b6_alias: `import { getConversationRepository, type ConversationRepository } from '../libs/repositories/conversation';
const r: ConversationRepository = getConversationRepository();
export const viaAlias = (orgId: string) => { const s = r; return s.createSession({ orgId } as never); };`,
  b7_destructured: `import { getConversationRepository } from '../libs/repositories/conversation';
export const make = (orgId: string) => { const repo = getConversationRepository(); const { createSession } = repo; return createSession.call(repo, { orgId } as never); };`,
  b8_any_receiver: `import { getConversationRepository } from '../libs/repositories/conversation';
export const make = (orgId: string) => { const repo: any = getConversationRepository(); return repo.createSession({ orgId, copyOf: 'x' }); };`,
  b9_fresh_maybe_source: `import { getConversationRepository } from '../libs/repositories/conversation';
export const starter = (orgId: string, src?: string) => getConversationRepository().createSession({ orgId, copyOf: src ? src : undefined } as never);`,
  b10_fresh_passes_fields: `import { getConversationRepository, type NewSession } from '../libs/repositories/conversation';
export const starter = (fields: NewSession) => getConversationRepository().createSession(fields);`,
  b11_fresh_union_fields: `import { getConversationRepository, type NewSession } from '../libs/repositories/conversation';
export const starter = (fields: Omit<NewSession, 'copyOf'> | NewSession) => getConversationRepository().createSession({ ...fields });`,
  b12_fresh_index_signature: `import { getConversationRepository, type NewSession } from '../libs/repositories/conversation';
export const starter = (fields: Omit<NewSession, 'copyOf'> & Record<string, unknown>) => getConversationRepository().createSession(fields as NewSession & typeof fields);`,
  b13_optional_receiver: `import { type ConversationRepository } from '../libs/repositories/conversation';
export const make = (repo: ConversationRepository | undefined, orgId: string) => repo?.createSession({ orgId } as never);`,
  b14_optional_element_access: `import { type ConversationRepository } from '../libs/repositories/conversation';
export const make = (repo: ConversationRepository | undefined, orgId: string) => repo?.['createSession']({ orgId } as never);`,
  b15_constant_key: `import { getConversationRepository } from '../libs/repositories/conversation';
const method = 'createSession' as const;
export const make = (orgId: string) => getConversationRepository()[method]({ orgId } as never);`,
  b16_computed_destructure: `import { getConversationRepository } from '../libs/repositories/conversation';
const method = 'createSession' as const;
export const make = (orgId: string) => { const repo = getConversationRepository(); const { [method]: create } = repo; return create.call(repo, { orgId } as never); };`,
  b17_redeclared_in_subtype: `import { type ConversationRepository } from '../libs/repositories/conversation';
interface SubRepo extends ConversationRepository { createSession: ConversationRepository['createSession'] }
export const make = (sub: SubRepo, orgId: string) => sub.createSession({ orgId } as never);`,
  b18_class_implements: `import { type ConversationRepository } from '../libs/repositories/conversation';
// @ts-ignore: a fixture names only the method it calls (a real repository class has them all)
declare class MyRepo implements ConversationRepository { createSession: ConversationRepository['createSession'] }
export const make = (repo: MyRepo, orgId: string) => repo.createSession({ orgId } as never);`,
  b19_generic_source_maybe_undefined: `import { getConversationRepository, type NewSession } from '../libs/repositories/conversation';
export const copier = <T extends string | undefined>(fields: Omit<NewSession, 'copyOf'>, source: () => T) => getConversationRepository().createSession({ ...fields, copyOf: source() });`,
  b20_generic_source_in_union: `import { getConversationRepository, type NewSession } from '../libs/repositories/conversation';
export const copier = <T extends string | undefined>(fields: Omit<NewSession, 'copyOf'>, cond: boolean, id: string, source: () => T) => getConversationRepository().createSession({ ...fields, copyOf: cond ? source() : id });`,
  ok_generic_string_source: `import { getConversationRepository, type NewSession } from '../libs/repositories/conversation';
export const copier = <T extends string>(fields: Omit<NewSession, 'copyOf'>, source: () => T) => getConversationRepository().createSession({ ...fields, copyOf: source() });`,
  ok_string_key: `import { getConversationRepository } from '../libs/repositories/conversation';
export const copier = (orgId: string, src: string) => getConversationRepository().createSession({ orgId, 'copyOf': src } as never);`,
  ok_copy: `import { getConversationRepository } from '../libs/repositories/conversation';
export const copier = (orgId: string, src: string) => getConversationRepository().createSession({ orgId, copyOf: src } as never);`,
};
/** Why each fixture must be caught. */
const EXPECTED: Record<string, RegExp> = {
  b1_bound: /used without being called/,
  b2_element_access: /is not listed/,
  b3_open_session: /openSession copies a conversation but its copyOf is absent/,
  b4_copy_of_undefined: /copyOf is absent/,
  b9_fresh_maybe_source:
    /starter.*starts a conversation but its copyOf is maybe-undefined/,
  b10_fresh_passes_fields:
    /starter.*starts a conversation but its copyOf is unknown/,
  b11_fresh_union_fields:
    /starter.*starts a conversation but its copyOf is unknown/,
  b13_optional_receiver: /make.*is not listed/,
  b15_constant_key: /make.*is not listed/,
  b16_computed_destructure: /used without being called/,
  b17_redeclared_in_subtype: /make.*is not listed/,
  b18_class_implements: /make.*is not listed/,
  b19_generic_source_maybe_undefined: /copier.*copies a conversation but its copyOf is maybe-undefined/,
  b20_generic_source_in_union: /copier.*copies a conversation but its copyOf is maybe-undefined/,
  b14_optional_element_access: /make.*is not listed/,
  b12_fresh_index_signature:
    /starter.*starts a conversation but its copyOf is unknown/,
  b5_copy_in_new_module: /sneakyCopy.*is not listed/,
  b6_alias: /viaAlias.*is not listed/,
  b7_destructured: /used without being called/,
  b8_any_receiver: /typed `any`/,
};
const fixturePath = (name: string): string => `__copy_fixtures__/${name}.ts`;
/** The fixtures' own lists: a copier and a starter, as a real module would be listed. */
const FIXTURE_COPIES = Object.fromEntries(
  ['b3_open_session', 'b4_copy_of_undefined', 'b19_generic_source_maybe_undefined', 'b20_generic_source_in_union', 'ok_copy', 'ok_string_key', 'ok_generic_string_source'].map(
    (name) => [`${fixturePath(name)}::copier`, 'fixture'],
  ),
);
const FIXTURE_NEW = Object.fromEntries(
  [
    'b5_copy_in_new_module',
    'b9_fresh_maybe_source',
    'b10_fresh_passes_fields',
    'b11_fresh_union_fields',
    'b12_fresh_index_signature',
  ].map((name) => [`${fixturePath(name)}::starter`, 'fixture']),
);

describe('every path that copies a conversation names its source', function () {
  // One type-checked program of the source tree, in a process of its own (as the write-seam test runs it).
  this.timeout(180_000);
  let found = new Map<string, CreateSite[]>();
  let fixtures = new Map<string, CreateSite[]>();

  before(() => {
    const run = spawnSync(
      process.execPath,
      [
        '-r',
        'ts-node/register',
        join(__dirname, 'support', 'conversation-write-analysis.cli.ts'),
      ],
      {
        cwd: APPS,
        input: JSON.stringify({
          src: SRC,
          tsconfig: join(APPS, 'tsconfig.json'),
          mode: 'creates',
          extra: Object.fromEntries(
            Object.entries(FIXTURES).map(([name, text]) => [
              join(FIX, `${name}.ts`),
              `${text}\nexport {};\n`,
            ]),
          ),
        }),
        env: {
          ...process.env,
          TS_NODE_PROJECT: join(APPS, 'tsconfig.test.json'),
          TS_NODE_TRANSPILE_ONLY: 'true',
        },
        maxBuffer: 64 * 1024 * 1024,
        encoding: 'utf8',
      },
    );
    if (run.status !== 0)
      throw new Error(
        `the create analysis failed (${String(run.status)}): ${run.stderr.slice(0, 2000)}`,
      );
    const out = JSON.parse(run.stdout) as {
      all: Array<[string, CreateSite[]]>;
    };
    found = new Map(
      out.all.filter(([path]) => !path.startsWith('__copy_fixtures__/')),
    );
    fixtures = new Map(
      out.all.filter(([path]) => path.startsWith('__copy_fixtures__/')),
    );
  });

  it('every function that creates a conversation is listed as a copy naming its source, or as a new conversation', () => {
    const { problems } = copyPathProblems(found, COPIES, NEW_CONVERSATIONS);
    expect(
      problems,
      'list each in conversation-copy-paths.test.ts',
    ).to.deep.equal([]);
  });

  it('the lists hold only functions that still create conversations', () => {
    expect(
      copyPathProblems(found, COPIES, NEW_CONVERSATIONS).stale,
    ).to.deep.equal([]);
  });

  describe('the check itself (fixtures)', () => {
    const only = (name: string) =>
      new Map([[fixturePath(name), fixtures.get(fixturePath(name)) ?? []]]);
    const problemsOf = (name: string) =>
      copyPathProblems(only(name), FIXTURE_COPIES, FIXTURE_NEW).problems;

    for (const name of [
      'b1_bound',
      'b2_element_access',
      'b3_open_session',
      'b4_copy_of_undefined',
      'b5_copy_in_new_module',
      'b6_alias',
      'b7_destructured',
      'b8_any_receiver',
      'b9_fresh_maybe_source',
      'b10_fresh_passes_fields',
      'b11_fresh_union_fields',
      'b12_fresh_index_signature',
      'b13_optional_receiver',
      'b14_optional_element_access',
      'b15_constant_key',
      'b16_computed_destructure',
      'b17_redeclared_in_subtype',
      'b18_class_implements',
      'b19_generic_source_maybe_undefined',
      'b20_generic_source_in_union',
    ]) {
      it(`catches ${name}`, () => {
        expect(fixtures.get(fixturePath(name)), `${name} found no create`).to
          .not.be.empty;
        expect(problemsOf(name), FIXTURES[name]).to.not.be.empty;
        // Caught for its own reason, not because the analysis could not read it.
        expect(problemsOf(name).join('; '), name).to.match(EXPECTED[name]!);
      });
    }

    it('a copier that names its source passes, by any spelling of the key', () => {
      expect(problemsOf('ok_copy')).to.deep.equal([]);
      expect(problemsOf('ok_string_key')).to.deep.equal([]);
      expect(problemsOf('ok_generic_string_source'), 'a source typed by a string constraint').to.deep.equal([]);
    });
  });
});
