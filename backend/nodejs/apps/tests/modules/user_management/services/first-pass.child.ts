// One API process of first-pass-across-processes.test.ts: an organization has a change the pass cannot settle. As in
// index.ts, every process starts the pass and only the first one runs it to its end.
import http from 'http';
import { setActivityRepository } from '../../../../src/libs/repositories/activity';
import {
  answerOtherProcesses,
  isFirstApiProcess,
} from '../../../../src/libs/services/api-processes';
import {
  endFirstPass,
  requireChangesLooked,
  startFirstPass,
} from '../../../../src/modules/user_management/services/older-changes.service';

const say = (line: string): void => {
  process.stdout.write(`${line}\n`);
};

void (async () => {
  const started = await answerOtherProcesses(() => undefined);
  setActivityRepository({
    openChanges: async () => [{ id: 'a change that stays open' }],
  } as never);
  startFirstPass();
  started();
  http.createServer().listen(0, '127.0.0.1');
  if (isFirstApiProcess()) {
    // The pass is over before the second process is started, which the parent does once this one listens.
    if (process.env.TEST_PASS_ENDS_FIRST) {
      endFirstPass();
      setInterval(endFirstPass, 1_000);
      return;
    }
    // Each later look of the pass ends it again, as `OlderReleaseRepair.changes` does every minute.
    setTimeout(() => setInterval(endFirstPass, 200), 2_000);
    return;
  }
  let refused = false;
  const look = (): void => {
    void requireChangesLooked('a'.repeat(24)).then(
      () => say(refused ? 'opened after it was refused' : 'open at once'),
      () => {
        refused = true;
        setTimeout(look, 100);
      },
    );
  };
  look();
})();
