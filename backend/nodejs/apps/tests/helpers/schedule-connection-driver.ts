/**
 * The Node side of `backend/python/tests/integration/kv/test_schedule_connection_cross_language.py`: asks, as the
 * schedule routes do, whether the caller may use the connections named. The address is the one the routes pick from the
 * configuration they are given, so asking the wrong service shows here.
 *
 * argv: the configuration as JSON, then `[[authorization, app, instanceId], ...]` as JSON.
 */
import 'reflect-metadata';
import { registerUpstreams } from '../../src/libs/http/upstream-call';
import { scheduleConnectionAccess } from '../../src/modules/agent-harness/transport/schedule-routes';

async function main(): Promise<void> {
  const [config, asks] = process.argv.slice(2).map((arg) => JSON.parse(arg));
  // As at startup: a call goes only to a service registered here.
  registerUpstreams({ connector: [config.connectorBackend], query: [config.aiBackend] });
  const access = scheduleConnectionAccess({ get: () => config as never });
  const answers: Array<boolean | string> = [];
  for (const [authorization, app, instanceId] of asks as Array<[string, string, string]>) {
    answers.push(
      await access.usable(authorization, app, instanceId).catch((error: Error) => error.name),
    );
  }
  process.stdout.write(`ACCESS_RESULT ${JSON.stringify(answers)}\n`, () => process.exit(0));
}

void main();
