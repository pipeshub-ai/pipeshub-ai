/** ADR-MEM-03 D1: recall ranks by the request, with a small standing layer of preferences. */
import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import {
  MAX_RECALL_CANDIDATES,
  MAX_RECALLED_MEMORIES,
  MemoryEntry,
  MemoryPolicy,
  newestFirst,
  recallCandidates,
} from '../../../src/modules/agent-harness/domain/memory';
import {
  MAX_STANDING_MEMORIES,
  memoryTerms,
  rankForRequest,
  relevanceScores,
} from '../../../src/modules/agent-harness/domain/memory-ranking';
import { memoryFixture } from './support/memory-store-contract';

const USER_AUTO: MemoryPolicy = { mode: 'user', review: 'auto' };
const SUBJECT = { actorId: 'alice', agentKey: null, sessionId: 'ses-1' };

const fact = (
  content: string,
  createdAt: number,
  memoryId?: string,
): MemoryEntry =>
  memoryFixture({
    kind: 'fact',
    content,
    createdAt,
    ...(memoryId !== undefined ? { memoryId } : {}),
  });
const ids = (entries: readonly MemoryEntry[]): string[] =>
  entries.map((entry) => entry.memoryId);
const ranked = (entries: MemoryEntry[], query: string): MemoryEntry[] =>
  rankForRequest([...entries].sort(newestFirst), query);

interface GoldenCase {
  name: string;
  request: string;
  needed: string[];
  paraphrase: boolean;
  memories: Array<{
    id: string;
    kind: 'fact' | 'preference';
    content: string;
    age: number;
  }>;
}
const GOLDEN = JSON.parse(
  readFileSync(
    join(__dirname, 'fixtures', 'memory-recall-golden.json'),
    'utf8',
  ),
) as { pinned: number; cases: GoldenCase[] };

describe('ADR-MEM-03 D1: recall what the request needs', () => {
  describe('terms', () => {
    it('keeps the symbols of a name and drops sentence punctuation and stop words', () => {
      expect(
        memoryTerms('The user writes C++, C# and Node.js. Really!'),
      ).to.deep.equal(['write', 'c++', 'c#', 'node.js', 'really']);
    });

    it("a possessive and a plural name the same thing; a full stemmer's reach is not taken", () => {
      expect(
        memoryTerms("Meera's RFCs policies business bus status"),
      ).to.deep.equal(['meera', 'rfc', 'policy', 'business', 'bus', 'status']);
    });

    it('folds case and width, and reads letters of any script', () => {
      expect(memoryTerms('ＰｏｓｔｇｒｅＳＱＬ München 東京')).to.deep.equal([
        'postgresql',
        'münchen',
        '東京',
      ]);
    });
  });

  describe('scores', () => {
    it('a rarer shared word counts for more than a common one', () => {
      const entries = [
        fact('The user deploys with Helm.', 3, 'helm'),
        fact('The user deploys on Fridays.', 2, 'fri'),
        fact('The user deploys from CI.', 1, 'ci'),
      ];
      const scores = relevanceScores(entries, 'helm deploys');
      expect(scores.get('helm')).to.be.greaterThan(scores.get('fri')!);
      expect(scores.get('fri')).to.equal(scores.get('ci'));
    });

    it('no shared word, an empty request or no memories score nothing', () => {
      const entries = [fact('The user lives in Pune.', 1)];
      expect(relevanceScores(entries, 'Kafka lag').size).to.equal(0);
      expect(relevanceScores(entries, '  the a of ').size).to.equal(0);
      expect(relevanceScores([], 'Pune').size).to.equal(0);
    });
  });

  describe('order', () => {
    it('standing preferences first, then what the request matches, then the rest newest first', () => {
      const entries = [
        fact('The user is CTO of PipesHub.', 1, 'cto'),
        memoryFixture({
          memoryId: 'pref',
          kind: 'preference',
          content: 'Answer in British English.',
          createdAt: 2,
        }),
        fact('The user lives in Pune.', 3, 'pune'),
        fact('The user drinks black coffee.', 4, 'coffee'),
      ];
      expect(ids(ranked(entries, 'As CTO what should I do?'))).to.deep.equal([
        'pref',
        'cto',
        'coffee',
        'pune',
      ]);
    });

    it('with nothing matched it is the recency order, preferences first', () => {
      const entries = [
        fact('a fact', 1, 'old'),
        fact('another fact', 3, 'new'),
      ];
      expect(ids(ranked(entries, 'unrelated words entirely'))).to.deep.equal([
        'new',
        'old',
      ]);
      expect(ids(ranked(entries, ''))).to.deep.equal(['new', 'old']);
    });

    it('a tie in score goes to the newer memory', () => {
      const entries = [
        fact('Uses Kafka.', 1, 'older'),
        fact('Uses Kafka.', 2, 'newer'),
      ];
      expect(ids(ranked(entries, 'kafka'))).to.deep.equal(['newer', 'older']);
    });

    it('only the newest preferences stand; older ones are ranked like facts', () => {
      const prefs = Array.from({ length: MAX_STANDING_MEMORIES + 2 }, (_, i) =>
        memoryFixture({
          memoryId: `p${i}`,
          kind: 'preference',
          content: `preference number ${i}`,
          createdAt: 100 + i,
        }),
      );
      const order = ids(
        ranked([...prefs, fact('Uses Kafka.', 1, 'kafka')], 'kafka'),
      );
      expect(order.slice(0, MAX_STANDING_MEMORIES)).to.deep.equal(
        Array.from(
          { length: MAX_STANDING_MEMORIES },
          (_, i) => `p${MAX_STANDING_MEMORIES + 1 - i}`,
        ),
      );
      expect(order[MAX_STANDING_MEMORIES]).to.equal('kafka');
      expect(order).to.have.length(prefs.length + 1);
    });
  });

  describe('candidates', () => {
    it('a matching memory older than the candidate bound is still a candidate', () => {
      const newer = Array.from({ length: MAX_RECALL_CANDIDATES + 30 }, (_, i) =>
        fact(`filler note ${i}`, 10 + i),
      );
      const old = fact('The user is CTO of PipesHub.', 1, 'cto');
      const picked = recallCandidates(
        [...newer, old],
        SUBJECT,
        USER_AUTO,
        'As CTO, what next?',
      );
      expect(picked).to.have.length(MAX_RECALL_CANDIDATES);
      expect(picked[0]?.memoryId).to.equal('cto');
    });

    it('with 20 or fewer eligible memories a run is given the same set as by recency', () => {
      const few = Array.from({ length: MAX_RECALLED_MEMORIES }, (_, i) =>
        fact(`note ${i} about kafka ${i % 3}`, i),
      );
      const byRequest = recallCandidates(
        few,
        SUBJECT,
        USER_AUTO,
        'kafka 2',
      ).slice(0, MAX_RECALLED_MEMORIES);
      const byRecency = recallCandidates(few, SUBJECT, USER_AUTO).slice(
        0,
        MAX_RECALLED_MEMORIES,
      );
      expect(new Set(ids(byRequest))).to.deep.equal(new Set(ids(byRecency)));
    });

    it('ranking never brings back what the rules exclude', () => {
      const entries = [
        fact('The user is CTO.', 1, 'mine'),
        memoryFixture({
          memoryId: 'theirs',
          kind: 'fact',
          content: 'The user is CTO.',
          ownerId: 'bob',
          createdAt: 2,
        }),
        memoryFixture({
          memoryId: 'gone',
          kind: 'fact',
          content: 'The user is CTO.',
          supersededBy: 'mine',
          createdAt: 3,
        }),
        memoryFixture({
          memoryId: 'waiting',
          kind: 'fact',
          content: 'The user is CTO.',
          status: 'proposed',
          createdAt: 4,
        }),
      ];
      expect(
        ids(recallCandidates(entries, SUBJECT, USER_AUTO, 'CTO')),
      ).to.deep.equal(['mine']);
    });
  });

  describe('the pre-registered suite', () => {
    const outcome = (
      order: (entries: MemoryEntry[], request: string) => MemoryEntry[],
    ) => {
      const results = GOLDEN.cases.map((c) => {
        const entries = c.memories.map((m) =>
          memoryFixture({
            memoryId: m.id,
            kind: m.kind,
            content: m.content,
            createdAt: 10_000 - m.age,
          }),
        );
        const pinned = new Set(
          ids(order(entries, c.request).slice(0, GOLDEN.pinned)),
        );
        return { c, passed: c.needed.every((id) => pinned.has(id)) };
      });
      const share = (paraphrase: boolean) => {
        const of = results.filter((r) => r.c.paraphrase === paraphrase);
        return { passed: of.filter((r) => r.passed).length, of: of.length };
      };
      return { lexical: share(false), paraphrase: share(true) };
    };

    it('has the cases the ADR pre-registered', () => {
      expect(GOLDEN.cases.length).to.be.at.least(40);
      for (const c of GOLDEN.cases) {
        expect(c.memories.length, c.name).to.be.within(25, 200);
        expect(c.memories.length, c.name).to.be.greaterThan(GOLDEN.pinned);
      }
    });

    it('relevance pins what at least 95% of requests need, where recency does not', () => {
      const relevance = outcome((entries, request) =>
        recallCandidates(entries, SUBJECT, USER_AUTO, request),
      );
      const recency = outcome((entries) =>
        recallCandidates(entries, SUBJECT, USER_AUTO),
      );
      expect(relevance.lexical.passed / relevance.lexical.of).to.be.at.least(
        0.95,
      );
      expect(recency.lexical.passed).to.be.lessThan(relevance.lexical.passed);
      // Paraphrase with no shared word is the known limit of a lexical ranker: counted, never asserted away.
      expect(relevance.paraphrase.of).to.be.at.least(5);
      if (process.env.MEMORY_RECALL_REPORT === '1') {
        process.stdout.write(`${JSON.stringify({ relevance, recency })}\n`);
      }
    });
  });
});
