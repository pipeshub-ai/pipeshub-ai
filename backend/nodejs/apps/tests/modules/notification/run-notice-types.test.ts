import { expect } from 'chai';
import path from 'path';
import { RUN_NOTICE_TYPES } from '../../../src/libs/repositories/notification/types';
import { SHARED_NOTIFICATION_EVENTS } from '../../../src/modules/notification/registry/shared-events';
import { nodeNoticeTypes, pythonNoticeTypes, undecided } from '../../support/notice-types';

const SRC = path.resolve(__dirname, '../../../src');
const CONNECTOR = 'state of a connector or its sync';
const CAPACITY = 'state of the deployment, no text of anybody';
const CHAT = 'names a chat or quotes a person in it; the chat itself is open to the token';

/** What a token limited to certain knowledge is still told, with the reason: none of it is of an agent run. */
const CARRIES_NOTHING_OF_A_RUN: Record<string, string> = {
  ...Object.fromEntries(
    pythonNoticeTypes()
      .filter((type) => type.startsWith('CONNECTOR_'))
      .map((type) => [type, CONNECTOR]),
  ),
  OAUTH_APP_DELETED: 'name of a connector app',
  TOOLSET_AUTH_ERROR: 'name of a toolset that has to be signed in again',
  SANDBOX_CAPACITY_WARNING: CAPACITY,
  SANDBOX_CAPACITY_CRITICAL: CAPACITY,
  SANDBOX_CAPACITY_RESOLVED: CAPACITY,
  INDEXING_PROVIDER_ON_HOLD: CAPACITY,
  INDEXING_PROVIDER_HOLD_RELEASED: CAPACITY,
  LLM_PROVIDER_FAILING: 'name of a model provider and a count',
  chatMention: CHAT,
  chatShared: CHAT,
  projectAdded: 'name of a project',
};

describe('notices a token limited to certain knowledge is told', () => {
  it('every type named by a constant or the Python enum is left out for it, or listed here with the reason it is not', () => {
    const node = nodeNoticeTypes(SRC, [path.join(SRC, 'ee')]);
    const python = pythonNoticeTypes();
    expect(node, 'the scan of the Node sources').to.include.members(['AGENT_RUN_FINISHED', 'AGENT_SCHEDULE_FIRING_REFUSED', 'chatShared']);
    expect(python, 'the scan of the Python types').to.include.members(['ARTIFACT_SHARED', 'CONNECTOR_SYNC_ERROR']);
    expect(undecided([...node, ...python], CARRIES_NOTHING_OF_A_RUN)).to.deep.equal([]);
  });

  it('a new type is undecided until it is listed; a new AGENT_ or ARTIFACT_ type is left out at once', () => {
    expect(undecided(['WORKFLOW_ENDED', 'AGENT_JOB_DONE', 'ARTIFACT_READY'], CARRIES_NOTHING_OF_A_RUN)).to.deep.equal(['WORKFLOW_ENDED']);
  });

  it('nothing left out is listed as told', () => {
    expect(Object.keys(CARRIES_NOTHING_OF_A_RUN).filter((type) => new RegExp(RUN_NOTICE_TYPES).test(type))).to.deep.equal([]);
  });

  it('a registered event that names an agent is about the agent, not a run', () => {
    const about = SHARED_NOTIFICATION_EVENTS.map(({ type }) => type).filter((type) => /agent|run|workflow|schedule|artifact/i.test(type));
    expect(about).to.deep.equal(['agent.deleted']);
  });
});
