import test from 'node:test';
import * as assert from 'node:assert/strict';
import { mayGrant } from '../permissions';

const page = { requestingUrl: 'app://./chat/', isMainFrame: true };
const may = (permission: string, over: object = {}) => mayGrant({ permission, ...page, ...over }, 'app');

test('the app gets what it uses', () => {
  assert.equal(may('media', { media: ['audio'] }), true);
  for (const permission of ['clipboard-sanitized-write', 'notifications', 'fullscreen', 'local-network-access', 'loopback-network']) {
    assert.equal(may(permission), true, permission);
  }
});

test('nothing else is granted, to the app either', () => {
  for (const permission of ['geolocation', 'clipboard-read', 'display-capture', 'usb', 'serial', 'hid', 'midi', 'openExternal', 'unknown']) {
    assert.equal(may(permission), false, permission);
  }
  assert.equal(may('media', { media: ['video'] }), false);
  assert.equal(may('media', { media: ['audio', 'video'] }), false);
  assert.equal(may('media', { media: [] }), false);
  assert.equal(may('media'), false);
});

test('another page or a frame gets nothing but the full screen', () => {
  for (const over of [
    { requestingUrl: 'https://pipeshub.example.com/' }, { requestingUrl: 'file:///tmp/x.html' }, { requestingUrl: 'null' },
    { requestingUrl: undefined }, { isMainFrame: false },
  ]) {
    assert.equal(may('media', { media: ['audio'], ...over }), false, JSON.stringify(over));
    assert.equal(may('clipboard-sanitized-write', over), false, JSON.stringify(over));
    assert.equal(may('fullscreen', over), true, JSON.stringify(over));
  }
});
