import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';

import { countLiveOrganisations } from '../../../src/libs/config/organisations';
import { appMongoConnectOptions } from '../../../src/libs/services/mongo.service';
import { MONGO_DB_NAME } from '../../../src/libs/enums/db.enum';

describe('libs/config/organisations', () => {
  afterEach(() => {
    sinon.restore();
  });

  const mongo = (answer: () => Promise<number>) => {
    const countDocuments = sinon.stub().callsFake(answer);
    const connection = {
      asPromise: sinon.stub().resolves(),
      collection: sinon.stub().returns({ countDocuments }),
      close: sinon.stub().resolves(),
    };
    const create = sinon
      .stub(mongoose, 'createConnection')
      .returns(connection as never);
    return { create, connection, countDocuments };
  };

  it('asks MongoDB as the app connects to it, writing nothing, and closes', async () => {
    const { create, connection, countDocuments } = mongo(async () => 1);
    const uri = 'mongodb://db:27017/?tls=true&tlsCAFile=/ca.crt';

    expect(await countLiveOrganisations({ MONGO_URI: uri })).to.equal(1);

    expect(create.firstCall.args).to.deep.equal([
      uri,
      {
        ...appMongoConnectOptions(MONGO_DB_NAME),
        autoCreate: false,
        autoIndex: false,
      },
    ]);
    expect(connection.collection.firstCall.args[0]).to.equal('org');
    expect(countDocuments.firstCall.args[0]).to.deep.equal({
      isDeleted: { $ne: true },
    });
    expect(connection.close.calledOnce).to.be.true;
  });

  it('closes and rejects when MongoDB cannot answer', async () => {
    const { connection } = mongo(async () => {
      throw new Error('not reachable');
    });

    const error = await countLiveOrganisations({
      MONGO_URI: 'mongodb://db',
    }).catch((e: Error) => e);

    expect((error as Error).message).to.equal('not reachable');
    expect(connection.close.calledOnce).to.be.true;
  });

  for (const [env, missing] of [
    [{}, 'MONGO_URI'],
    [{ DOC_STORE: 'postgres' }, 'PG_NODE_URL'],
  ] as const)
    it(`rejects without ${missing}, rather than answer that there is none`, async () => {
      const error = await countLiveOrganisations(env).catch((e: Error) => e);
      expect((error as Error).message).to.contain(missing);
    });
});
