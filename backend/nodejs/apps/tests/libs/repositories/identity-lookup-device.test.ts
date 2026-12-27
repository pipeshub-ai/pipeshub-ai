import { expect } from 'chai';
import { MongoIdentityLookup } from '../../../src/libs/repositories/identity-lookup/mongo';
import { PgIdentityLookup } from '../../../src/libs/repositories/identity-lookup/pg';

// One organisation stores every device authorization, so bringing one into the approver's org is nothing to do. Neither default
// may reach a database: these run with none configured.
describe('IdentityLookup device defaults', () => {
  it('PostgreSQL: adoptDevice does nothing', async () => {
    expect(await new PgIdentityLookup().adoptDevice('ABCDEFGH')).to.equal(undefined);
  });

  it('PostgreSQL: resolveDeviceOrg refuses a key the stores never hold, without a query', async () => {
    const pg = new PgIdentityLookup();
    expect(await pg.resolveDeviceOrg('', 'cid')).to.equal(null);
    expect(await pg.resolveDeviceOrg('dc\u0000', 'cid')).to.equal(null);
    expect(await pg.resolveDeviceOrg('dc', '')).to.equal(null);
  });

  it('MongoDB: adoptDevice does nothing and a poll needs no org', async () => {
    const mongo = new MongoIdentityLookup();
    expect(await mongo.adoptDevice()).to.equal(undefined);
    expect(await mongo.resolveDeviceOrg()).to.equal(null);
  });
});
