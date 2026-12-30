import 'reflect-metadata';
import '../../../../src/config';
import { asRequestUser } from '../../../helpers/request-org-context';
import { EventEmitter } from 'node:events';
import { expect } from 'chai';
import sinon from 'sinon';
import * as extensions from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import * as context from '../../../../src/modules/enterprise_search/services/conversation/http/conversation-context';
import { NotificationEmitter } from '../../../../src/modules/notification/registry/notification-emitter';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import {
  tellRemovedFromChat,
  tellSharedUsersOnceDeleted,
} from '../../../../src/modules/enterprise_search/services/conversation/sharing/shared-chat-notices';
import { tellSharedUsersOfArchive } from '../../../../src/modules/enterprise_search/services/conversation/sharing/shared-chat-archive-notice';

const OWNER = 'a'.repeat(24);
const READER = 'b'.repeat(24);
const chat = {
  _id: 'c1',
  userId: OWNER,
  title: 'Plan',
  sharedWith: [{ userId: READER }, { teamId: 't1' }, null],
};
const settle = () => new Promise((resolve) => setImmediate(resolve));

describe('notices to the people a chat is shared with', () => {
  let emit: sinon.SinonStub;

  beforeEach(() => {
    emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as unknown as NotificationEmitter);
  });
  afterEach(() => {
    sinon.restore();
    resetNotifier();
  });

  it('tells of an archive only when it hides the chat for everyone', async () => {
    sinon.stub(context, 'conversationContextOf').returns({} as any);
    const current = extensions.conversationExtensions();
    const decide = sinon.stub();
    sinon.stub(extensions, 'conversationExtensions').returns({
      ...current,
      archives: { ...current.archives, decide },
    } as any);
    const req = { user: { orgId: 'o1', userId: OWNER } } as any;

    for (const own of [{ patch: {} }, { update: {} }]) {
      decide.returns(own);
      asRequestUser(req.user, () =>
        tellSharedUsersOfArchive(req, chat, 'archive'),
      );
    }
    await settle();
    expect(emit.called).to.equal(false);

    decide.returns({ archived: true });
    asRequestUser(req.user, () =>
      tellSharedUsersOfArchive(req, chat, 'unarchive'),
    );
    await settle();
    expect(emit.firstCall.args[0]).to.equal('sharedChat.unarchived');
  });

  it('tells only people who had access that it was removed', async () => {
    tellRemovedFromChat(chat, { orgId: 'o1', userId: OWNER }, ['c'.repeat(24)]);
    await settle();
    expect(emit.called).to.equal(false);

    tellRemovedFromChat(chat, { orgId: 'o1', userId: OWNER }, [READER]);
    await settle();
    expect(emit.firstCall.args[0]).to.equal('sharedChat.accessRemoved');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([READER]);
  });

  it('tells of a delete only after the request succeeded', async () => {
    for (const [statusCode, told] of [
      [500, false],
      [200, true],
    ] as const) {
      emit.resetHistory();
      const res = Object.assign(new EventEmitter(), { statusCode });
      const user = { orgId: 'o1', userId: OWNER };
      asRequestUser(user, () =>
        tellSharedUsersOnceDeleted({ res, user }, chat),
      );
      expect(emit.called).to.equal(false);
      res.emit('finish');
      await settle();
      expect(emit.called).to.equal(told);
    }
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([READER]);
  });
});
