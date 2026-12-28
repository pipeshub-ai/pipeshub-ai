import 'reflect-metadata';
import { expect } from 'chai';
import {
  hashUsedAddress,
} from '../../../../src/libs/repositories/used-address/types';
import {
  holdAfterAddressChange,
  holdAfterDirectoryReturn,
  holdAfterDirectorySuspension,
  isOnHold,
} from '../../../../src/libs/repositories/user/push-hold';

describe('push hold', () => {
  it('an empty hold and a directory hold with its address do not count as held; every other does', () => {
    expect([undefined, null, '', 'directory:scim:1'].map(isOnHold)).to.deep.equal([false, false, false, false]);
    expect(['unchecked', 'full', 'something-new'].map(isOnHold)).to.deep.equal([true, true, true]);
  });

  it('push_to_a_renamed_suspended_account_waits', () => {
    const suspended = holdAfterDirectorySuspension(null, 'scim', 'ext-1');
    expect(isOnHold(suspended)).to.equal(false);
    expect(isOnHold(holdAfterAddressChange(suspended))).to.equal(true);
  });

  it('address_change_keeps_full', () => {
    expect(holdAfterAddressChange('full')).to.equal('full');
    expect(holdAfterAddressChange('unchecked')).to.equal('unchecked');
    expect(holdAfterAddressChange(null)).to.equal('unchecked');
  });

  it('only an account without a hold and with a directory id keeps its life through a suspension', () => {
    expect(holdAfterDirectorySuspension(null, 'scim', 'a:b')).to.equal('directory:scim:a:b');
    expect(holdAfterDirectorySuspension(null, 'scim', '')).to.equal('full');
    expect(holdAfterDirectorySuspension(null, 'scim', undefined)).to.equal('full');
    expect(holdAfterDirectorySuspension('unchecked', 'scim', 'x')).to.equal('full');
    expect(holdAfterDirectorySuspension('full', 'scim', 'x')).to.equal('full');
  });

  it('directory_return_after_rename_is_looked_up', () => {
    const moved = holdAfterAddressChange('directory:scim:ext-1');
    expect(holdAfterDirectoryReturn(moved, 'scim', 'ext-1')).to.equal('unchecked');
    expect(holdAfterDirectoryReturn('directory:scim:ext-1', 'scim', 'ext-1')).to.equal(null);
  });

  it('a return under another id, from another directory or of a full hold is no return of the directory itself', () => {
    for (const [hold, source, id] of [
      ['directory:scim:ext-1', 'scim', 'ext-2'],
      ['directory:scim:ext-1', 'ldap', 'ext-1'],
      ['directory-moved:scim:ext-1', 'scim', 'ext-2'],
      ['directory:scim:ext-1', 'scim', ''],
      ['directory:scim:', 'scim', ''],
      ['full', 'scim', 'ext-1'],
      [null, 'scim', 'ext-1'],
    ] as const)
      expect(holdAfterDirectoryReturn(hold, source, id)).to.equal('full');
  });

  it('an address is hashed with its organisation, whatever its case, and never stored readable', () => {
    const h = hashUsedAddress('org-1', 'Dana@Example.com ');
    expect(h).to.equal(hashUsedAddress('org-1', 'dana@example.com'));
    expect(h).to.match(/^[0-9a-f]{64}$/);
    expect(h).to.not.equal(hashUsedAddress('org-2', 'dana@example.com'));
  });
});
