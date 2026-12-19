import bcrypt from 'bcryptjs';
import { BadRequestError } from '../../../libs/errors/http.errors';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { passwordValidator } from '../../auth/utils/passwordValidator';
import { SALT_ROUNDS } from '../../auth/controller/userAccount.controller';
import { userRefusal } from '../utils/user-audit';
import {
  DEMO_ACCOUNT_DOMAIN,
  isDemoAccountEmail,
} from './demo-accounts.service';

/** A create request's body split into the account's fields and the hashed starting password, when one was sent. */
export interface StartingPasswordPlan<T extends { email?: string }> {
  userFields: T;
  hashedPassword: string | undefined;
}

/**
 * The one way a create request's `password` is judged and hashed, for every edition's create route.
 *
 * A starting password creates a sign-in-ready account without SMTP. It is allowed only for the bundled demo
 * personas: connector permissions attach to an email address, so an admin who could set a password for a real
 * colleague's address would inherit everything that colleague is allowed to see. The demo domain is IANA-reserved
 * and can never belong to a real person.
 *
 * Hashed before anything is written: a hash that fails here costs nothing, whereas one that failed after the user
 * was saved would leave an account with no way to sign in and no way to retry creating it.
 */
export async function prepareStartingPassword<T extends { email?: string }>(
  body: T & { password?: unknown },
): Promise<StartingPasswordPlan<T>> {
  const { password, ...userFields } = body;
  if (password === undefined) {
    return {
      userFields: userFields as unknown as T,
      hashedPassword: undefined,
    };
  }
  if (!isDemoAccountEmail(userFields.email)) {
    throw userRefusal(
      new BadRequestError(
        `A starting password can only be set for demo accounts (@${DEMO_ACCOUNT_DOMAIN}); invite real users so they choose their own`,
      ),
      'password_not_allowed',
    );
  }
  if (typeof password !== 'string' || !passwordValidator(password)) {
    throw new BadRequestError(
      'Password must be at least 8 characters with an uppercase letter, a lowercase letter, a number and a special character, and no longer than 72 bytes',
    );
  }
  return {
    userFields: userFields as unknown as T,
    hashedPassword: await bcrypt.hash(password, SALT_ROUNDS),
  };
}

/**
 * Stores the credential `prepareStartingPassword` hashed, for the account just saved. `'existing'`: the person
 * already had a credential, so nothing was written and the stored one stands; the caller must not roll it back.
 */
export async function saveStartingCredential(
  user: { _id: string; orgId: string },
  hashedPassword: string,
  ipAddress: string | undefined,
): Promise<'created' | 'existing'> {
  return getCredentialRepository().createWithPassword({
    userId: user._id,
    orgId: user.orgId,
    hashedPassword,
    ipAddress,
  });
}
