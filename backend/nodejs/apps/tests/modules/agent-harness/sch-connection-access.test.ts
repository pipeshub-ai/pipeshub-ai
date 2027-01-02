/** Who a schedule's named connection is checked with: the connector service, as the person, one app per connection. */
import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { HttpConnectionAccess } from '../../../src/modules/agent-harness/adapters/http-connection-access';
import { ConnectionUncheckedError } from '../../../src/modules/agent-harness/ports/connection-access';

describe('the connection check of a schedule', () => {
  const access = new HttpConnectionAccess(() => 'http://connectors:8088');
  const answers = (statusCode: number, data?: unknown) =>
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode, data } as never);

  afterEach(() => sinon.restore());

  it('is yes for a connection of the app named, whatever the type’s spelling', async () => {
    answers(200, { status: 'success', instance: { toolsetType: 'Google_Drive' } });
    expect(await access.usable('Bearer t', 'googledrive', 'inst-1')).to.equal(true);
  });

  it('is no for a connection of another app, one not found, and an id that is a path step', async () => {
    const execute = answers(200, { instance: { toolsetType: 'slack' } });
    expect(await access.usable('Bearer t', 'jira', 'inst-1')).to.equal(false);
    execute.resolves({ statusCode: 404 } as never);
    expect(await access.usable('Bearer t', 'jira', 'inst-1')).to.equal(false);
    execute.resetHistory();
    expect(await access.usable('Bearer t', 'jira', '..')).to.equal(false);
    expect(execute.called).to.equal(false);
  });

  it('rejects, never says no, when the answer is not about the connection or none comes', async () => {
    const execute = answers(503);
    const failure = () =>
      access.usable('Bearer t', 'jira', 'inst-1').then(
        () => null,
        (error: Error) => error,
      );
    for (const status of [401, 403, 500, 503]) {
      execute.resolves({ statusCode: status } as never);
      const failed = await failure();
      expect(failed).to.be.instanceOf(ConnectionUncheckedError);
      expect(failed?.message).to.contain(String(status));
    }
    execute.rejects(new TypeError('fetch failed'));
    expect(await failure()).to.be.instanceOf(ConnectionUncheckedError);
  });
});
