import type { ConversationHistory } from '../../../../modules/agent-harness/domain/session-import';
import {
  projectHistoryTurns,
  withoutSandboxCommands,
} from '../../../../modules/agent-harness/domain/session-audience';
import { answersOnlyTurns } from '../../../../modules/enterprise_search/utils/earlier-turns';

/**
 * The history turns a run reads, from the conversation as the history source read it: no sandbox command, every turn
 * another person sent stubbed when the session has an audience (`senderRef` sends, `ownerRef` owns), and in a chat
 * others read the earlier answers' text only (the worker gives the journal's turns the same way).
 */
export const runHistoryTurns = (
  history: ConversationHistory,
  audience: { senderRef: string; ownerRef: string } | null,
  readByOthers: boolean,
): Array<Record<string, unknown>> => {
  const turns = withoutSandboxCommands(
    history.messages.flatMap((m) => m.turns),
  );
  const own =
    audience === null
      ? turns
      : projectHistoryTurns(turns, audience.senderRef, audience.ownerRef);
  return readByOthers ? answersOnlyTurns(own) : own;
};
