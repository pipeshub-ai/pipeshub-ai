import { expect } from 'chai';
import { BaseError } from '../../../src/libs/errors/base.error';
import { BadRequestError } from '../../../src/libs/errors/http.errors';
import {
  SIGN_IN_CHECK_LIMIT,
  judgingFailsClosed,
} from '../../../src/modules/auth/utils/signInMethodsThatWork';

describe('how long a sign-in change is judged', () => {
  const limit = SIGN_IN_CHECK_LIMIT.ms;
  beforeEach(() => {
    SIGN_IN_CHECK_LIMIT.ms = 50;
  });
  afterEach(() => {
    SIGN_IN_CHECK_LIMIT.ms = limit;
  });

  const failure = <T>(p: Promise<T>): Promise<BaseError | undefined> =>
    p.then(
      () => undefined,
      (e: unknown) => e as BaseError,
    );
  const after = (ms: number) =>
    new Promise<void>((resolve) => setTimeout(resolve, ms));

  it('ends at its limit as a retryable 503, however many reads each within theirs', async () => {
    let tooLate = false;
    const failed = await failure(
      judgingFailsClosed(async (late) => {
        for (let read = 0; read < 10 && !late(); read += 1) await after(20);
        tooLate = late();
      }),
    );
    expect(failed?.statusCode).to.equal(503);
    await after(40);
    expect(tooLate, 'the check is told to stop reading').to.equal(true);
  });

  it('answers what a check in time says', async () => {
    expect(await judgingFailsClosed(async () => 'yes')).to.equal('yes');
    const refused = new BadRequestError('no');
    expect(
      await failure(
        judgingFailsClosed(async () => {
          throw refused;
        }),
      ),
    ).to.equal(refused);
  });
});
