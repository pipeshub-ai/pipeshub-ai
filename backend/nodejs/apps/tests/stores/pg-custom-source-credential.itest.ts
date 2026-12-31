/**
 * The push credential of a custom source over PostgreSQL.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… npm run test:pg-stores
 */
import 'reflect-metadata';
import { setUserRepository } from '../../src/libs/repositories/user';
import { PgUserRepository } from '../../src/libs/repositories/user/pg';
import { setGroupRepository } from '../../src/libs/repositories/group';
import { PgGroupRepository } from '../../src/libs/repositories/group/pg';
import { setOAuthAppRepository } from '../../src/libs/repositories/oauth-app';
import { PgOAuthAppRepository } from '../../src/libs/repositories/oauth-app/pg';
import { setOAuthTokenRepository } from '../../src/libs/repositories/oauth-token';
import { PgOAuthTokenRepository } from '../../src/libs/repositories/oauth-token/pg';
import { setIdentityLookup } from '../../src/libs/repositories/identity-lookup';
import { PgIdentityLookup } from '../../src/libs/repositories/identity-lookup/pg';
import { describeSourceCredentials } from './contract/custom-source-credential.contract';
import { PG_BINS, PgStack, haveStack, inOrg, newId, startPgStack } from './pg-store-harness';

const suite = haveStack ? describe : describe.skip;

suite('custom source credentials on PostgreSQL', function () {
  this.timeout(300_000);
  let stack: PgStack;

  before(async () => {
    stack = await startPgStack(PG_BINS[0]!, 'source_credentials', { jobs: true });
    setUserRepository(new PgUserRepository());
    setGroupRepository(new PgGroupRepository());
    setOAuthAppRepository(new PgOAuthAppRepository());
    setOAuthTokenRepository(new PgOAuthTokenRepository());
    setIdentityLookup(new PgIdentityLookup());
  });

  after(async () => {
    setUserRepository();
    setGroupRepository();
    setOAuthAppRepository();
    setOAuthTokenRepository();
    setIdentityLookup();
    await stack?.stop();
  });

  describeSourceCredentials({
    org: async () => {
      const orgId = newId();
      await stack.admin((c) =>
        c.query(
          `INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, registered_name, created_at, updated_at)
           VALUES ($1, $2, $3, 'business', 'Acme', now(), now())`,
          [orgId, `${orgId}.example`, `admin@${orgId}.example`],
        ),
      );
      return orgId;
    },
    inOrg: (orgId, fn) => inOrg(orgId, fn),
  });
});
