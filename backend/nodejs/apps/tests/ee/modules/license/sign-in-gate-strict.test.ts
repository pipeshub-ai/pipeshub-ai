// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import { licenceSignInGate } from '../../../../src/ee/modules/license/license-boot';

describe('the licence sign-in gate when the licence cannot be read', () => {
  const unreadable = licenceSignInGate({
    read: async () => {
      throw new Error('store is down');
    },
    write: async () => undefined,
    update: async () => undefined,
  } as never);

  it('holds the licensed methods back for sign-in', async () => {
    expect(await unreadable.unavailable()).to.deep.equal(['samlSso']);
  });

  it('raises for a check that decides on a change', async () => {
    const error = await unreadable.unavailable({ strict: true }).then(
      () => null,
      (e: Error) => e,
    );
    expect(error?.message).to.equal('store is down');
  });
});
