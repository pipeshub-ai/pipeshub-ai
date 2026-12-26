import { expect } from 'chai';
import { Error as MongooseError, Types } from 'mongoose';
import { OAuthApp } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema';

const app = (over: Record<string, unknown> = {}) =>
  new OAuthApp({
    clientId: 'client-1',
    clientSecretEncrypted: 'enc',
    name: 'App',
    orgId: new Types.ObjectId(),
    createdBy: new Types.ObjectId(),
    allowedScopes: ['openid'],
    ...over,
  });

/** The fields that failed validation; none when it passed. */
const invalid = async (doc: ReturnType<typeof app>): Promise<string[]> => {
  try {
    await doc.validate();
    return [];
  } catch (err) {
    if (err instanceof MongooseError.ValidationError) return Object.keys(err.errors);
    throw err;
  }
};

describe('OAuth app schema validation', () => {
  it('accepts a live app with its secret', async () => {
    expect(await invalid(app())).to.deep.equal([]);
  });

  it('requires the secret of a live app', async () => {
    expect(await invalid(app({ clientSecretEncrypted: undefined }))).to.deep.equal(['clientSecretEncrypted']);
  });

  it('lets a deleted app keep no secret: the delete clears it', async () => {
    expect(await invalid(app({ clientSecretEncrypted: undefined, isDeleted: true, deletedAt: Date.now() }))).to.deep.equal([]);
  });

  it('refuses more than 10 redirect URIs and an empty scope list', async () => {
    const fields = await invalid(
      app({ redirectUris: Array.from({ length: 11 }, (_, i) => `https://a.test/${i}`), allowedScopes: [] }),
    );
    expect(fields).to.include.members(['redirectUris', 'allowedScopes']);
  });
});
