/// <reference types="mocha" />
import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  ACCOUNT_EVENTS,
  USER_ROLE_CHANGED,
} from '../../../../src/modules/notification/registry/account-events';
import { resetNotifier } from '../../../../src/modules/notification/registry/notifier';

describe('notices that follow only a real change', () => {
  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('keys a role change and its undoing in the same minute apart', () => {
    const def = ACCOUNT_EVENTS.find((e) => e.type === USER_ROLE_CHANGED)!;
    const up = {
      subjectId: 'u',
      bucket: 1,
      previousRole: 'member',
      role: 'admin',
    };
    expect(def.dedupeKey!(up)).to.equal(def.dedupeKey!({ ...up }));
    expect(def.dedupeKey!(up)).to.not.equal(
      def.dedupeKey!({ ...up, previousRole: 'admin', role: 'member' }),
    );
  });
});
