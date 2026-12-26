import { expect } from 'chai';
import { MongoIdentityLookup } from '../../../src/libs/repositories/identity-lookup/mongo';
import { PgIdentityLookup } from '../../../src/libs/repositories/identity-lookup/pg';

// One organisation stores every agent registration and every OAuth app, so bringing a registration into the approver's org is
// nothing to do. Neither default may reach a database: these run with none configured.
describe('IdentityLookup agent and client defaults', () => {
  it('PostgreSQL: adoptAgentClaim does nothing', async () => {
    expect(await new PgIdentityLookup().adoptAgentClaim('attempt', 'ada@example.com')).to.equal(undefined);
  });

  it('PostgreSQL: resolveAgentClaimOrg and resolveClient refuse a key the stores never hold, without a query', async () => {
    const pg = new PgIdentityLookup();
    expect(await pg.resolveAgentClaimOrg('')).to.equal(null);
    expect(await pg.resolveAgentClaimOrg('clm_\u0000')).to.equal(null);
    expect(await pg.resolveClient('')).to.equal(null);
    expect(await pg.resolveClient('c'.repeat(201))).to.equal(null);
  });

  it('MongoDB: adoptAgentClaim does nothing and a claim needs no org', async () => {
    const mongo = new MongoIdentityLookup();
    expect(await mongo.adoptAgentClaim()).to.equal(undefined);
    expect(await mongo.resolveAgentClaimOrg()).to.equal(null);
  });
});
