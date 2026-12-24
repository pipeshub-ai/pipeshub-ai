/**
 * MEM-V2-CIT-3b: Node asks the query service's verifier with a service token scoped exactly `citation:verify` for the
 * citations' org, in bounded batches; an answer that is not a 200 or not the result shape is an error, never a result.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import {
  CITATIONS_PER_REQUEST,
  QueryCitationVerifier,
} from '../../../../src/modules/enterprise_search/adapters/query-citation-verifier';

const config = { aiBackend: 'http://query:8000', jwtSecret: 'user-secret', scopedJwtSecret: 'scoped-secret' };
const result = (citationId: string, status = 'verified') => ({
  citationId,
  status,
  verifiedRevision: null,
  checks: [{ step: 'exists', passed: true }],
  policy: { mode: 'on_event', maxAgeMs: null },
  basis: { version: 3, status: 'verified', verifiedRevision: 'etag-1', lastVerifiedAt: '2026-12-01T00:00:00.000Z' },
});

describe('MEM-V2-CIT-3b QueryCitationVerifier', () => {
  afterEach(() => sinon.restore());

  const capture = (answer: (body: { citations: Array<{ citationId: string }> }) => { statusCode: number; data: unknown }) => {
    const calls: Array<{ uri: string; method: string; body: string; headers: Record<string, string> }> = [];
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: AIServiceCommand<unknown>) {
      const call = this as unknown as { uri: string; method: string; body: string; headers: Record<string, string> };
      calls.push(call);
      return Promise.resolve(answer(JSON.parse(call.body)) as never);
    });
    return calls;
  };

  it('posts to the internal route with an org-scoped citation:verify token and returns the results', async () => {
    const calls = capture((body) => ({ statusCode: 200, data: { results: body.citations.map((c) => result(c.citationId)) } }));
    const results = await new QueryCitationVerifier(() => config).verify('org-1', [{ citationId: 'c1', recordId: 'r1' }]);
    expect(results).to.deep.equal([result('c1')]);
    expect(calls[0]!.uri).to.equal('http://query:8000/api/v1/citations/internal/verify');
    expect(calls[0]!.method).to.equal('POST');
    const authorization = Object.entries(calls[0]!.headers).find(([name]) => name.toLowerCase() === 'authorization')![1];
    const claims = jwt.verify(authorization.replace('Bearer ', ''), 'scoped-secret') as Record<string, unknown>;
    expect(claims['orgId']).to.equal('org-1');
    expect(claims['scopes']).to.deep.equal(['citation:verify']);
    expect(claims).to.not.have.property('userId');
  });

  it('QA-CIT3b3-4: the caller\'s signal reaches the request in flight, and an aborted caller sends nothing more', async () => {
    const calls = capture((body) => ({ statusCode: 200, data: { results: body.citations.map((c) => result(c.citationId)) } }));
    const abort = new AbortController();
    await new QueryCitationVerifier(() => config).verify('org-1', [{ citationId: 'c1' }], abort.signal);
    expect((calls[0] as unknown as { signal?: AbortSignal }).signal).to.equal(abort.signal);
    abort.abort(new Error('deadline'));
    let failed: unknown;
    try {
      await new QueryCitationVerifier(() => config).verify('org-1', [{ citationId: 'c2' }], abort.signal);
    } catch (error) {
      failed = error;
    }
    expect(failed).to.be.instanceOf(Error);
    expect(calls).to.have.length(1);
  });

  it('asks nothing for no citations, and in batches of the route bound', async () => {
    const calls = capture((body) => ({ statusCode: 200, data: { results: body.citations.map((c) => result(c.citationId)) } }));
    expect(await new QueryCitationVerifier(() => config).verify('org-1', [])).to.deep.equal([]);
    expect(calls).to.have.length(0);
    const many = Array.from({ length: CITATIONS_PER_REQUEST + 1 }, (_, i) => ({ citationId: `c${i}` }));
    expect(await new QueryCitationVerifier(() => config).verify('org-1', many)).to.have.length(CITATIONS_PER_REQUEST + 1);
    expect(calls.map((c) => (JSON.parse(c.body) as { citations: unknown[] }).citations.length)).to.deep.equal([CITATIONS_PER_REQUEST, 1]);
  });

  for (const [what, answer] of [
    ['a 503', { statusCode: 503, data: { detail: 'down' } }],
    ['a 503 whose body reads as results', { statusCode: 503, data: { results: [result('c1')] } }],
    ['a body that is not results', { statusCode: 200, data: { names: {} } }],
    ['an unverified status, which is never a result', { statusCode: 200, data: { results: [result('c1', 'unverified')] } }],
    ['a result without the row it was checked against', { statusCode: 200, data: { results: [{ ...result('c1'), basis: undefined }] } }],
    ['an unknown check step', { statusCode: 200, data: { results: [{ ...result('c1'), checks: [{ step: 'guess', passed: true }] }] } }],
  ] as const) {
    it(`${what} is an error, never a result`, async () => {
      capture(() => answer as { statusCode: number; data: unknown });
      let failed: unknown;
      try {
        await new QueryCitationVerifier(() => config).verify('org-1', [{ citationId: 'c1' }]);
      } catch (error) {
        failed = error;
      }
      expect(failed).to.be.instanceOf(Error);
    });
  }

  it('MEM-V2-CIT-5: locateBlocks posts to its own route with the same token, in bounded batches, and keeps only the declared fields', async () => {
    const calls = capture((body) => ({
      statusCode: 200,
      data: { found: body.citations.map((c) => ({ citationId: c.citationId, blockId: `b-${c.citationId}`, blockHash: 'sha256-x', extra: 1 })) },
    }));
    const citations = Array.from({ length: CITATIONS_PER_REQUEST + 1 }, (_, i) => ({ citationId: `c${String(i)}` }));
    const found = await new QueryCitationVerifier(() => config).locateBlocks('org-1', citations);
    expect(calls.map((c) => c.uri)).to.deep.equal(Array(2).fill('http://query:8000/api/v1/citations/internal/locate-blocks'));
    expect(found).to.have.length(CITATIONS_PER_REQUEST + 1);
    expect(found[0]).to.deep.equal({ citationId: 'c0', blockId: 'b-c0', blockHash: 'sha256-x' });
    const authorization = Object.entries(calls[0]!.headers).find(([name]) => name.toLowerCase() === 'authorization')![1];
    const claims = jwt.verify(authorization.replace('Bearer ', ''), 'scoped-secret') as Record<string, unknown>;
    expect([claims['orgId'], claims['scopes']]).to.deep.equal(['org-1', ['citation:verify']]);
  });

  it('MEM-V2-CIT-5: locateBlocks throws on a non-200 or a malformed answer, and sends nothing for no citations', async () => {
    for (const answer of [{ statusCode: 503, data: {} }, { statusCode: 200, data: { found: [{ citationId: 'c1' }] } }]) {
      sinon.restore();
      capture(() => answer);
      let failed = false;
      try {
        await new QueryCitationVerifier(() => config).locateBlocks('org-1', [{ citationId: 'c1' }]);
      } catch {
        failed = true;
      }
      expect(failed, JSON.stringify(answer)).to.equal(true);
    }
    sinon.restore();
    const calls = capture(() => ({ statusCode: 200, data: { found: [] } }));
    expect(await new QueryCitationVerifier(() => config).locateBlocks('org-1', [])).to.deep.equal([]);
    expect(calls).to.deep.equal([]);
  });
});
