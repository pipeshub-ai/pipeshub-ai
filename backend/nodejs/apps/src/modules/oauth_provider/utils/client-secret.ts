import crypto from 'crypto';

const CLIENT_SECRET_LENGTH = 32;

export const generateClientSecret = (): string =>
  crypto.randomBytes(CLIENT_SECRET_LENGTH).toString('hex');
