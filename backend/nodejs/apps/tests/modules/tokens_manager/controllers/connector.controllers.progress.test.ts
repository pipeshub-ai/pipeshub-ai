import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils';
import { getConnectorProgress } from '../../../../src/modules/tokens_manager/controllers/connector.controllers';

/** GET /connectors/:connectorId/progress: a thin proxy, so what matters is who may call it and what it asks for. */
describe('tokens_manager/controllers connector progress', () => {
  const appConfig: any = { connectorBackend: 'http://connector-backend:8088' };
  let req: any;
  let res: any;
  let next: sinon.SinonStub;

  beforeEach(() => {
    req = { user: { userId: 'u-1', orgId: 'o-1' }, params: { connectorId: 'c 1/&x' }, query: {}, body: {}, headers: {} };
    res = { status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis(), send: sinon.stub().returnsThis() };
    next = sinon.stub();
  });

  afterEach(() => {
    sinon.restore();
  });

  const upstream = (data: unknown = { success: true, data: { connectorId: 'c-1' } }) =>
    sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 200, data } as any);

  it('asks for the summary unless the full answer is asked for, with the id escaped', async () => {
    const exec = upstream();
    await getConnectorProgress(appConfig)(req, res, next);
    req.query = { detail: 'full' };
    await getConnectorProgress(appConfig)(req, res, next);
    req.query = { detail: 'everything' };
    await getConnectorProgress(appConfig)(req, res, next);

    expect(exec.getCalls().map((call) => call.args[0])).to.deep.equal([
      'http://connector-backend:8088/api/v1/progress?connector_id=c+1%2F%26x&detail=summary',
      'http://connector-backend:8088/api/v1/progress?connector_id=c+1%2F%26x&detail=full',
      'http://connector-backend:8088/api/v1/progress?connector_id=c+1%2F%26x&detail=summary',
    ]);
    expect(next.called).to.be.false;
    expect(res.json.firstCall.args[0]).to.deep.equal({ success: true, data: { connectorId: 'c-1' } });
  });

  it('refuses a caller with no user or no organisation before calling the connector service', async () => {
    const exec = upstream();
    for (const user of [undefined, { userId: 'u-1' }, { orgId: 'o-1' }]) {
      req.user = user;
      await getConnectorProgress(appConfig)(req, res, next);
    }
    expect(exec.called).to.be.false;
    expect(next.callCount).to.equal(3);
    expect(res.json.called).to.be.false;
  });

  it('passes a failed call on as an error, not as an answer', async () => {
    sinon.stub(connectorUtils, 'executeConnectorCommand').rejects(new Error('connect ECONNREFUSED'));
    await getConnectorProgress(appConfig)(req, res, next);
    expect(next.calledOnce).to.be.true;
    expect(next.firstCall.args[0]).to.be.instanceOf(Error);
    expect(res.json.called).to.be.false;
  });
});
