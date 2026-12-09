import { expect } from 'chai';
import {
  StoredAuthStep,
  withHeldMethodsKept,
  withoutRemovedSignInMethods,
} from '../../../../src/modules/auth/utils/removedSignInMethods';
import { useCommunitySignInLists, useSignInLists } from '../../../helpers/sign-in-lists';

const step = (order: number, ...types: string[]): StoredAuthStep => ({
  order,
  allowedMethods: types.map((type) => ({ type })),
});

describe('withoutRemovedSignInMethods', () => {
  useCommunitySignInLists();

  it('leaves a policy without removed methods unchanged', () => {
    const stored = [step(1, 'password', 'google'), step(2, 'otp')];
    const result = withoutRemovedSignInMethods(stored);
    expect(result.changed).to.equal(false);
    expect(result.removed).to.deep.equal([]);
    expect(result.steps).to.deep.equal(stored);
  });

  it('turns a SAML-only policy into password sign-in', () => {
    const result = withoutRemovedSignInMethods([step(1, 'samlSso')]);
    expect(result.steps).to.deep.equal([step(1, 'password')]);
    expect(result.removed).to.deep.equal(['samlSso']);
    expect(result.changed).to.equal(true);
  });

  it('adds password next to the methods that remain', () => {
    const result = withoutRemovedSignInMethods([step(1, 'google', 'samlSso')]);
    expect(result.steps).to.deep.equal([step(1, 'google', 'password')]);
    expect(result.removed).to.deep.equal(['samlSso']);
  });

  it('does not add password when a later step already offers it', () => {
    const result = withoutRemovedSignInMethods([
      step(1, 'google', 'oauth'),
      step(2, 'password'),
    ]);
    expect(result.steps).to.deep.equal([step(1, 'google'), step(2, 'password')]);
    expect(result.removed).to.deep.equal(['oauth']);
  });

  it('drops a step left empty and renumbers the rest', () => {
    const result = withoutRemovedSignInMethods([
      step(1, 'password'),
      step(2, 'oauth'),
      step(3, 'otp'),
    ]);
    expect(result.steps).to.deep.equal([step(1, 'password'), step(2, 'otp')]);
    expect(result.changed).to.equal(true);
  });

  it('renames Azure AD to Microsoft without counting it as removed', () => {
    const result = withoutRemovedSignInMethods([step(1, 'password', 'azureAd')]);
    expect(result.steps).to.deep.equal([step(1, 'password', 'microsoft')]);
    expect(result.removed).to.deep.equal([]);
    expect(result.changed).to.equal(true);
  });

  it('keeps one Microsoft when the policy already had it', () => {
    const result = withoutRemovedSignInMethods([
      step(1, 'microsoft', 'azureAd', 'password'),
    ]);
    expect(result.steps).to.deep.equal([step(1, 'microsoft', 'password')]);
  });

  it('sorts steps stored out of order', () => {
    const result = withoutRemovedSignInMethods([step(2, 'otp'), step(1, 'password')]);
    expect(result.steps).to.deep.equal([step(1, 'password'), step(2, 'otp')]);
    expect(result.changed).to.equal(true);
  });

  for (const stored of [null, undefined, []]) {
    it(`gives password sign-in for ${JSON.stringify(stored) ?? 'undefined'}`, () => {
      const result = withoutRemovedSignInMethods(stored as StoredAuthStep[] | null);
      expect(result.steps).to.deep.equal([step(1, 'password')]);
      expect(result.removed).to.deep.equal([]);
      expect(result.changed).to.equal(true);
    });
  }

  it('treats a step with no method list as empty', () => {
    const result = withoutRemovedSignInMethods([
      { order: 1 } as unknown as StoredAuthStep,
      step(2, 'google'),
    ]);
    expect(result.steps).to.deep.equal([step(1, 'google')]);
  });

  it('lists removed methods once, in the order first seen', () => {
    const result = withoutRemovedSignInMethods([
      step(1, 'oauth', 'samlSso'),
      step(2, 'samlSso', 'oauth', 'otp'),
    ]);
    expect(result.removed).to.deep.equal(['oauth', 'samlSso']);
    expect(result.steps).to.deep.equal([step(1, 'otp', 'password')]);
  });
});

describe('withoutRemovedSignInMethods in an edition that removes nothing', () => {
  useSignInLists([], {});

  it('keeps SAML, OAuth and Azure AD steps as they are', () => {
    const stored = [step(1, 'samlSso', 'azureAd'), step(2, 'oauth', 'otp')];
    const result = withoutRemovedSignInMethods(stored);
    expect(result.steps).to.deep.equal(stored);
    expect(result.removed).to.deep.equal([]);
    expect(result.changed).to.equal(false);
  });
});

describe('withoutRemovedSignInMethods with a method the edition holds back', () => {
  // This build's lists: SAML is not removed, only held back while the licence does not cover it.
  useSignInLists(['oauth'], { azureAd: 'microsoft' });
  const held = ['samlSso'];

  it('adds no password next to a method that still works', () => {
    const result = withoutRemovedSignInMethods([step(1, 'samlSso', 'google')], held);
    expect(result.steps).to.deep.equal([step(1, 'google')]);
    expect(result.removed).to.deep.equal(['samlSso']);
  });

  it('offers password where the held method was the only one', () => {
    expect(withoutRemovedSignInMethods([step(1, 'samlSso')], held).steps).to.deep.equal([
      step(1, 'password'),
    ]);
  });

  it('decides each step of a two-step policy on its own', () => {
    expect(
      withoutRemovedSignInMethods([step(1, 'samlSso', 'google'), step(2, 'otp')], held).steps,
    ).to.deep.equal([step(1, 'google'), step(2, 'otp')]);
    expect(withoutRemovedSignInMethods([step(1, 'samlSso'), step(2, 'otp')], held).steps).to.deep.equal([
      step(1, 'password'),
      step(2, 'otp'),
    ]);
    // Password once per policy: a later step already offers it, so the emptied step goes.
    expect(withoutRemovedSignInMethods([step(1, 'samlSso'), step(2, 'password')], held).steps).to.deep.equal([
      step(1, 'password'),
    ]);
  });

  it('still adds password for a method removed in 1.0, as before', () => {
    expect(withoutRemovedSignInMethods([step(1, 'oauth', 'google')], held).steps).to.deep.equal([
      step(1, 'google', 'password'),
    ]);
  });

  it('reads back as a policy the save puts SAML back into unchanged', () => {
    const stored = [step(1, 'samlSso', 'google')];
    const shown = withoutRemovedSignInMethods(stored, held).steps;
    expect(withHeldMethodsKept(shown, stored, held)).to.deep.equal(stored);
  });
});

describe('withHeldMethodsKept', () => {
  const held = ['samlSso'];

  it('puts a held method back in its step, at its place', () => {
    expect(
      withHeldMethodsKept([step(1, 'password', 'otp')], [step(1, 'otp', 'samlSso')], held),
    ).to.deep.equal([step(1, 'password', 'samlSso', 'otp')]);
    expect(
      withHeldMethodsKept([step(1, 'otp')], [step(1, 'samlSso', 'otp')], held),
    ).to.deep.equal([step(1, 'samlSso', 'otp')]);
  });

  it('leaves the saved policy as sent when it names no held method, or nothing is held', () => {
    expect(withHeldMethodsKept([step(1, 'otp')], [step(1, 'password')], held)).to.deep.equal([step(1, 'otp')]);
    expect(withHeldMethodsKept([step(1, 'otp')], [step(1, 'samlSso')], [])).to.deep.equal([step(1, 'otp')]);
    expect(withHeldMethodsKept([step(1, 'otp')], null, held)).to.deep.equal([step(1, 'otp')]);
  });

  it('cannot keep SAML in a policy of more than one step', () => {
    expect(
      withHeldMethodsKept([step(1, 'password'), step(2, 'otp')], [step(1, 'samlSso')], held),
    ).to.equal(null);
  });

  it('refuses to fold a held method from a later stored step into the one step saved', () => {
    // The settings page shows a stored password-then-SAML policy as one step; saving that view must not
    // turn SAML from a second factor into an alternative to password.
    expect(withHeldMethodsKept([step(1, 'password')], [step(1, 'password'), step(2, 'samlSso')], held)).to.equal(null);
    expect(withHeldMethodsKept([step(1, 'otp')], [step(1, 'samlSso'), step(2, 'otp')], held)).to.equal(null);
  });
});
