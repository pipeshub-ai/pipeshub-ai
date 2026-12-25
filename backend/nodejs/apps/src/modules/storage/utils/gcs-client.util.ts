import { createHash } from 'crypto';
import { Readable } from 'stream';
import { pipeline } from 'stream/promises';
import { CreateWriteStreamOptions, File, Storage } from '@google-cloud/storage';
import { GoogleAuth, JWT } from 'google-auth-library';
import { isTemporaryStatus, vendorFailure } from '../providers/vendor-failure';

/** Sign in with this server's own Google identity (application default credentials). No key is stored. */
export const GCS_APPLICATION_DEFAULT = 'applicationDefault';
const STORAGE_SCOPE = 'https://www.googleapis.com/auth/devstorage.full_control';
/** Sign in with a service account key the admin uploaded. */
export const GCS_SERVICE_ACCOUNT_KEY = 'serviceAccountKey';
export const GCS_AUTH_METHODS = [
  GCS_APPLICATION_DEFAULT,
  GCS_SERVICE_ACCOUNT_KEY,
] as const;

export const GCS_KEY_INVALID_MESSAGE =
  'The Google service account key is not a valid key file. Upload the JSON key downloaded from Google Cloud.';

export interface ServiceAccountKey {
  clientEmail: string;
  privateKey: string;
  projectId?: string;
}

/**
 * Reads only the three fields the client needs from a key file. The other Google credential file types
 * (`external_account` and its kin) name URLs and commands to run, and a key file names its own token endpoint:
 * none of that is passed on.
 */
export function parseServiceAccountKey(text: string): ServiceAccountKey | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    // The parser's message quotes the text, which is the key.
    return null;
  }
  if (!parsed || typeof parsed !== 'object') return null;
  const key = parsed as Record<string, unknown>;
  const { client_email: email, private_key: secret, project_id: project } = key;
  if (
    key.type !== 'service_account' ||
    typeof email !== 'string' ||
    email === '' ||
    typeof secret !== 'string' ||
    secret === ''
  ) {
    return null;
  }
  return {
    clientEmail: email,
    privateKey: secret,
    ...(typeof project === 'string' && { projectId: project }),
  };
}

export const gcsStatusOf = (error: unknown): number | undefined => {
  const code = (error as { code?: unknown } | null)?.code;
  return typeof code === 'number' ? code : undefined;
};

const TEMPORARY_SIGNING = 'temporary signing failure';

/** The status of a signing failure that was temporary; 0 when the connection failed, undefined for any other error. */
export const temporarySigningStatus = (error: unknown): number | undefined => {
  const { message } = (error ?? {}) as { message?: string };
  const marked = message?.startsWith(`${TEMPORARY_SIGNING} `)
    ? /\((\d+)\)/.exec(message)
    : null;
  return marked ? Number(marked[1]) : undefined;
};

/** `vendorFailure`, with the HTTP status Google's client puts in `code`, as a number. */
export const gcsFailure = (
  error: unknown,
): ReturnType<typeof vendorFailure> => {
  const status =
    gcsStatusOf(error) ?? (temporarySigningStatus(error) || undefined);
  return {
    ...vendorFailure(error),
    ...(status !== undefined && { statusCode: status }),
  };
};

/** A missing object, told apart from a missing bucket (also a 404), which is a configuration fault. */
export const isNoSuchObject = (error: unknown): boolean =>
  gcsStatusOf(error) === 404 &&
  /no such object/i.test((error as { message?: string }).message ?? '');

/** What Google's retry strategy lists: 408, 429, 5xx and a connection that failed. */
const isTransient = (error: unknown): boolean => {
  const status = gcsStatusOf(error);
  if (status !== undefined) {
    return isTemporaryStatus(status);
  }
  const { code, message } = (error ?? {}) as {
    code?: string;
    message?: string;
  };
  return /ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|ENOTFOUND|EAI_AGAIN|socket hang up/i.test(
    `${code ?? ''} ${message ?? ''}`,
  );
};

/**
 * The library turns a failed signature into a `SigningError` that keeps only the message, so a temporary failure
 * (IAM unavailable, a lost connection) is written into the message to be told apart from a refusal.
 */
const keepSigningStatus = (client: Storage): Storage => {
  // The signer is given the transport's client; the library has no public name for it.
  const auth = (
    client as unknown as { storageTransport: { authClient: GoogleAuth } }
  ).storageTransport.authClient;
  const sign = auth.sign.bind(auth);
  auth.sign = async (data: string, endpoint?: string): Promise<string> => {
    try {
      return await sign(data, endpoint);
    } catch (error) {
      const http = (error as { status?: unknown } | null)?.status;
      const status = typeof http === 'number' ? http : gcsStatusOf(error);
      const temporary =
        status !== undefined ? isTemporaryStatus(status) : isTransient(error);
      if (!temporary) throw error;
      throw new Error(
        `${TEMPORARY_SIGNING} (${status ?? 0}): ${(error as Error).message}`,
        { cause: error },
      );
    }
  };
  return client;
};

export const gcsUploadRetry = { attempts: 4, baseDelayMs: 200 };

/** The object's generation now; 0 (Google's "does not exist yet") when there is none. */
const generationOf = async (file: File): Promise<string | number> => {
  try {
    const [metadata] = await file.getMetadata();
    return metadata.generation ?? 0;
  } catch (error) {
    if (isNoSuchObject(error)) return 0;
    throw error;
  }
};

const holds = async (file: File, data: Buffer): Promise<boolean> => {
  try {
    const [metadata] = await file.getMetadata();
    return metadata.md5Hash === createHash('md5').update(data).digest('base64');
  } catch (error) {
    if (isNoSuchObject(error)) return false;
    throw error;
  }
};

/**
 * Writes a whole object, retrying temporary failures. Every attempt carries `ifGenerationMatch`, so a retry can
 * only replace what was there when the write began: never a newer object another writer put there meanwhile.
 */
export async function writeGcsObject(
  file: File,
  data: Buffer,
  options: CreateWriteStreamOptions,
): Promise<void> {
  let generation = await generationOf(file);
  let mayHaveLanded = false;
  for (let attempt = 1; ; attempt += 1) {
    try {
      await pipeline(
        Readable.from(data),
        file.createWriteStream({
          ...options,
          preconditionOpts: { ifGenerationMatch: generation },
        }),
      );
      return;
    } catch (error) {
      const lastAttempt = attempt >= gcsUploadRetry.attempts;
      if (gcsStatusOf(error) === 412) {
        // These bytes may be there already: our own, after a lost answer, or another writer's copy of them.
        if (await holds(file, data)) return;
        if (mayHaveLanded || lastAttempt) throw error;
        // Another writer got in before any attempt of ours could have: write over it, as an unconditional write does.
        generation = await generationOf(file);
        continue;
      }
      if (lastAttempt || !isTransient(error)) throw error;
      mayHaveLanded = true;
      await new Promise((resolve) =>
        setTimeout(
          resolve,
          gcsUploadRetry.baseDelayMs *
            2 ** (attempt - 1) *
            (0.5 + Math.random()),
        ),
      );
    }
  }
}

/** One client per credential and process, so its token cache outlives the per-request adapters. */
const clients = new Map<string, Storage>();

/** The client for the chosen method. A missing or unusable key is an error, never the server's own identity. */
export function gcsClient(settings: {
  authMethod: string;
  serviceAccountKey?: string;
}): Storage {
  if (settings.authMethod === GCS_APPLICATION_DEFAULT) {
    let client = clients.get(GCS_APPLICATION_DEFAULT);
    if (!client) {
      client = keepSigningStatus(new Storage());
      clients.set(GCS_APPLICATION_DEFAULT, client);
    }
    return client;
  }
  if (settings.authMethod !== GCS_SERVICE_ACCOUNT_KEY) {
    throw new Error('Unknown Google Cloud authentication method');
  }
  const key = parseServiceAccountKey(settings.serviceAccountKey ?? '');
  if (!key) throw new Error(GCS_KEY_INVALID_MESSAGE);
  const id = createHash('sha256')
    .update(settings.serviceAccountKey ?? '')
    .digest('hex');
  let client = clients.get(id);
  if (!client) {
    const auth = new GoogleAuth({
      projectId: key.projectId,
      authClient: new JWT({
        email: key.clientEmail,
        key: key.privateKey,
        scopes: [STORAGE_SCOPE],
      }),
    });
    // URLs are signed in the account's name, which GoogleAuth does not take from a client.
    auth.jsonContent = { client_email: key.clientEmail };
    client = keepSigningStatus(
      new Storage({ projectId: key.projectId, authClient: auth }),
    );
    clients.set(id, client);
  }
  return client;
}
