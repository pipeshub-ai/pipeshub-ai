/// <reference types="mocha" />
import 'reflect-metadata';
import '../../../../src/config';
import { expect } from 'chai';
import { orgDetailsDiffer } from '../../../../src/modules/notification/registry/org-events';

describe('organization details notice follows only a real change', () => {
  const org = {
    registeredName: 'Acme',
    contactEmail: 'a@x.test',
    permanentAddress: { city: 'Pune', country: 'IN' },
  };

  it('stays quiet when the form is saved unchanged', () => {
    expect(
      orgDetailsDiffer(org, {
        registeredName: 'Acme',
        contactEmail: 'a@x.test',
      }),
    ).to.equal(false);
    expect(
      orgDetailsDiffer(org, {
        permanentAddress: { city: 'Pune', country: 'IN' },
      }),
    ).to.equal(false);
    expect(orgDetailsDiffer(org, {})).to.equal(false);
  });

  it('speaks when a field, or one part of the address, changed', () => {
    expect(orgDetailsDiffer(org, { registeredName: 'Acme 2' })).to.equal(true);
    expect(orgDetailsDiffer(org, { shortName: 'ac' })).to.equal(true);
    expect(
      orgDetailsDiffer(org, {
        permanentAddress: { city: 'Delhi', country: 'IN' },
      }),
    ).to.equal(true);
  });

  it('reads a document that only exposes toObject', () => {
    expect(
      orgDetailsDiffer({ toObject: () => org }, { registeredName: 'Acme' }),
    ).to.equal(false);
  });
});
