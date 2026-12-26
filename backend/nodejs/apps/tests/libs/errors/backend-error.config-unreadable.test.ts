import { expect } from 'chai';
import { handleBackendError } from '../../../src/libs/errors/backend-error';

/** A 503 CONFIG_UNREADABLE or a 409 CONFIG_CONFLICT from a Python service reaches the browser with its code and wording. */
describe('backend-error: stored settings that cannot be read', () => {
  const unreadable = {
    response: {
      status: 503,
      data: {
        detail: {
          code: 'CONFIG_UNREADABLE',
          message: 'Stored configuration cannot be read. Nothing was changed. Check that SECRET_KEY matches the one the data was written with.',
        },
      },
    },
  };

  it('passes a 503 CONFIG_UNREADABLE through as itself', () => {
    const mapped = handleBackendError(unreadable, 'save the setting') as any;
    expect(mapped.statusCode).to.equal(503);
    expect(mapped.code).to.equal('CONFIG_UNREADABLE');
    expect(mapped.message).to.include('SECRET_KEY');
  });

  it('passes a 409 CONFIG_CONFLICT through as itself', () => {
    const mapped = handleBackendError(
      { response: { status: 409, data: { detail: { code: 'CONFIG_CONFLICT', message: 'x' } } } },
      'save the setting',
    ) as any;
    expect(mapped.statusCode).to.equal(409);
    expect(mapped.code).to.equal('CONFIG_CONFLICT');
  });

  it('leaves an ordinary 503 and an ordinary 409 as they were', () => {
    const plain503 = handleBackendError({ response: { status: 503, data: { detail: 'busy' } } }, 'x') as any;
    expect(plain503.code).to.not.equal('CONFIG_UNREADABLE');
    const plain409 = handleBackendError({ response: { status: 409, data: { detail: 'name taken' } } }, 'x') as any;
    expect(plain409.code).to.not.equal('CONFIG_CONFLICT');
  });
});
