/// <reference types="mocha" />
import { expect } from 'chai';
import mongoose from 'mongoose';
import {
  buildNotificationDocForUser,
  getLegacyAssignedToUserIds,
  objectInText,
  toBrokerMessage,
} from '../../../src/modules/notification/utils/notification-payload.resolver';

describe('notification/notification-payload.resolver', () => {
  const orgId = new mongoose.Types.ObjectId().toString();

  describe('toBrokerMessage', () => {
    it('rejects null and non-object inputs', () => {
      expect(toBrokerMessage(null)).to.be.null;
      expect(toBrokerMessage(undefined)).to.be.null;
      expect(toBrokerMessage('string')).to.be.null;
      expect(toBrokerMessage(42)).to.be.null;
    });

    it('rejects invalid orgId', () => {
      expect(toBrokerMessage({ orgId: 'bad', type: 'CONNECTOR_ERROR' })).to.be.null;
    });

    it('rejects missing or empty type', () => {
      expect(toBrokerMessage({ orgId, type: '' })).to.be.null;
      expect(toBrokerMessage({ orgId })).to.be.null;
    });

    it('returns the message for a valid input', () => {
      const result = toBrokerMessage({ orgId, type: 'CONNECTOR_ERROR', title: 'T' });
      expect(result).to.not.be.null;
      expect(result!.type).to.equal('CONNECTOR_ERROR');
      expect(result!.orgId).to.equal(orgId);
    });
  });

  describe('buildNotificationDocForUser', () => {
    it('strips broker-only fields and sets defaults', () => {
      const userOid = new mongoose.Types.ObjectId();
      const event = toBrokerMessage({
        orgId,
        type: 'CONNECTOR_ERROR',
        title: 'T',
        recipientUserIds: [userOid.toString()],
        recipientRoles: ['admin'],
      });
      expect(event).to.not.be.null;
      const doc = buildNotificationDocForUser(event!, userOid.toString());
      expect(doc).to.not.have.keys('recipientUserIds', 'recipientRoles');
      expect(doc.assignedTo).to.equal(userOid.toString());
      expect(doc.title).to.equal('T');
      expect(doc.status).to.equal('unread');
      expect(doc.isDeleted).to.equal(false);
    });

    it('preserves an explicit status from the event', () => {
      const userOid = new mongoose.Types.ObjectId();
      const event = toBrokerMessage({ orgId, type: 'CONNECTOR_ERROR', status: 'read' });
      const doc = buildNotificationDocForUser(event!, userOid.toString());
      expect(doc.status).to.equal('read');
    });

    it('keeps the orgId as a string id on the doc', () => {
      const userOid = new mongoose.Types.ObjectId();
      const event = toBrokerMessage({ orgId, type: 'CONNECTOR_ERROR' });
      const doc = buildNotificationDocForUser(event!, userOid.toString());
      expect(doc.orgId).to.equal(orgId);
    });
  });

  describe('getLegacyAssignedToUserIds', () => {
    it('returns empty array when assignedTo is absent', () => {
      const event = toBrokerMessage({ orgId, type: 'CONNECTOR_ERROR' });
      expect(getLegacyAssignedToUserIds(event!)).to.deep.equal([]);
    });

    it('reads single assignedTo string', () => {
      const legacyUser = new mongoose.Types.ObjectId().toString();
      const event = toBrokerMessage({ orgId, type: 'CONNECTOR_ERROR', assignedTo: legacyUser });
      const ids = getLegacyAssignedToUserIds(event!);
      expect(ids).to.have.length(1);
      expect(ids[0]).to.equal(legacyUser);
    });

    it('reads an array of assignedTo ids and filters invalid entries', () => {
      const user1 = new mongoose.Types.ObjectId().toString();
      const user2 = new mongoose.Types.ObjectId().toString();
      const event = toBrokerMessage({
        orgId,
        type: 'CONNECTOR_ERROR',
        assignedTo: [user1, 'bad-id', user2],
      });
      const ids = getLegacyAssignedToUserIds(event!);
      expect(ids.map((id) => id)).to.have.members([user1, user2]);
    });
  });
  describe('outbox events', () => {
    const user = new mongoose.Types.ObjectId();
    const outboxEvent = {
      orgId,
      type: 'chat.activity',
      recipientUserIds: [user.toString()],
      dedupeKey: 'chat.activity:s1:u1',
      emailIntent: { template: 'chatShared', actorName: 'Ada', orgName: 'Acme', accessLevel: 'read' },
      payload: { sessionId: 's1' },
    };

    it('reads a JSON string only as the object it holds: the consumer opens that through the envelope check first', () => {
      expect(objectInText(JSON.stringify(outboxEvent))).to.deep.equal(outboxEvent);
      expect(toBrokerMessage(objectInText(JSON.stringify(outboxEvent)))).to.deep.equal(outboxEvent);
      // text is never a message by itself, so nothing reads it before its signature is checked
      expect(toBrokerMessage(JSON.stringify(outboxEvent))).to.be.null;
    });

    it('finds no object in a string that is not a JSON object, nor in a value that is not text', () => {
      expect(objectInText('{broken')).to.be.undefined;
      expect(objectInText('"text"')).to.be.undefined;
      expect(objectInText('[1,2]')).to.be.undefined;
      expect(objectInText('null')).to.be.undefined;
      expect(objectInText(outboxEvent)).to.be.undefined;
    });

    it('rejects a JSON string with an invalid org or type', () => {
      expect(toBrokerMessage(objectInText(JSON.stringify({ orgId: 'bad', type: 'x' })))).to.be.null;
      expect(toBrokerMessage(objectInText(JSON.stringify({ orgId })))).to.be.null;
    });

    it('keeps dedupeKey on the stored doc but drops emailIntent', () => {
      const event = toBrokerMessage(objectInText(JSON.stringify(outboxEvent)));
      const doc = buildNotificationDocForUser(event!, String(user));
      expect(doc).to.include({ dedupeKey: 'chat.activity:s1:u1' });
      expect(doc).to.not.have.any.keys('emailIntent', 'recipientUserIds', 'recipientRoles');
    });
  });
});
