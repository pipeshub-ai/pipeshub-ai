/**
 * The PostgreSQL user repository refuses an admin role for a service account with the caller's 400
 * (`BadRequestError`), not a plain Error the error middleware answers as a 500. Run against a stubbed unit of work
 * that finds the account is a service account; the real-database behaviour is in the identity contract.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PgUserRepository } from '../../../../src/libs/repositories/user/pg';
import { PgTx } from '../../../../src/libs/repositories/pg';
import { BadRequestError } from '../../../../src/libs/errors/http.errors';
import { SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE } from '../../../../src/modules/user_management/constants/service-account.constants';

describe('PgUserRepository: a service account made an administrator is the caller\'s 400', () => {
  const orgId = 'a'.repeat(24);
  const accountId = 'b'.repeat(24);

  /** A unit whose every query answers `rows`, recording the statements it was given. */
  const unit = (rows: Record<string, unknown>[]) => {
    const statements: string[] = [];
    const tx = new PgTx({
      orgId,
      query: async (sql: string) => {
        statements.push(sql);
        return { rows, rowCount: rows.length };
      },
    } as never);
    return { tx, statements };
  };

  const rejection = async (run: () => Promise<unknown>): Promise<unknown> => {
    try {
      await run();
    } catch (error) {
      return error;
    }
    return expect.fail('expected a rejection');
  };

  it('promoteToAdmin refuses a batch that reaches a service account, before any update', async () => {
    const { tx, statements } = unit([{ '?column?': 1 }]);

    const error = await rejection(() => new PgUserRepository().promoteToAdmin(orgId, [accountId], tx));

    expect(error).to.be.instanceOf(BadRequestError);
    expect((error as Error).message).to.equal(SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE);
    expect(statements.some((sql) => sql.includes('identity.user_promote */'))).to.equal(false);
  });

  it('updateProfile refuses an admin role on a stored service account', async () => {
    const { tx, statements } = unit([
      { id: accountId, org_id: orgId, kind: 'service', role: 'member', email: 'bot@example.test' },
    ]);

    const error = await rejection(() =>
      new PgUserRepository().updateProfile(orgId, accountId, { role: 'admin' }, tx),
    );

    expect(error).to.be.instanceOf(BadRequestError);
    expect((error as Error).message).to.equal(SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE);
    expect(statements.some((sql) => sql.includes('identity.user_update */'))).to.equal(false);
  });
});
