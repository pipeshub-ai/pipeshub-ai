import { AsyncLocalStorage } from 'async_hooks';
import * as http from 'http';
import * as https from 'https';
import { createHash, createPrivateKey } from 'crypto';
import { Readable, Writable } from 'stream';
import { pipeline } from 'stream/promises';
import { CreateWriteStreamOptions, File, Storage } from '@google-cloud/storage';
import { gcpMetadata, GoogleAuth, JWT } from 'google-auth-library';
import { isTemporaryStatus, vendorFailure } from '../providers/vendor-failure';
import { PAID_RESULT_CALL_DEADLINE_MS, withDeadline } from './call-deadline';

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
  try {
    // A damaged key, or one that cannot sign RS256, would fail only when first used and look like an outage.
    if (createPrivateKey(secret).asymmetricKeyType !== 'rsa') return null;
  } catch {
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

/*
 * The library retries a failed resumable upload itself, but keeps only the last piece it was handed, so it ends the
 * retry with this instead of the failure. A new session, sent from the start, is the retry that works.
 */
const CANNOT_RESUME = 'offset is lower than the number of bytes written';

/** What Google's retry strategy lists: 408, 429, 5xx and a connection that failed; and an upload it cannot resume. */
const isTransient = (error: unknown): boolean => {
  const status = gcsStatusOf(error);
  if (status !== undefined) {
    return isTemporaryStatus(status);
  }
  const { code, message } = (error ?? {}) as {
    code?: string;
    message?: string;
  };
  return (
    message?.includes(CANNOT_RESUME) === true ||
    /ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|ENOTFOUND|EAI_AGAIN|socket hang up/i.test(
      `${code ?? ''} ${message ?? ''}`,
    )
  );
};

/**
 * The library turns a failed signature into a `SigningError` that keeps only the message, so a temporary failure
 * (IAM or the metadata server unavailable, a lost connection) is written into the message to be told apart from a
 * refusal.
 */
const markIfTemporary = (error: unknown): never => {
  const { status: http, response } = (error ?? {}) as {
    status?: unknown;
    response?: { status?: unknown };
  };
  const answered = http ?? response?.status;
  const status = typeof answered === 'number' ? answered : gcsStatusOf(error);
  const temporary =
    status !== undefined ? isTemporaryStatus(status) : isTransient(error);
  if (!temporary) throw error;
  throw new Error(
    `${TEMPORARY_SIGNING} (${status ?? 0}): ${(error as Error).message}`,
    { cause: error },
  );
};

/** Signing asks who the identity is and then for a signature; either can find Google busy. */
const keepSigningStatus = (client: Storage): Storage => {
  // The signer is given the transport's client; the library has no public name for it.
  const auth = (
    client as unknown as { storageTransport: { authClient: GoogleAuth } }
  ).storageTransport.authClient;
  const sign = auth.sign.bind(auth);
  auth.sign = (data: string, endpoint?: string): Promise<string> =>
    sign(data, endpoint).catch(markIfTemporary);
  const getCredentials = auth.getCredentials.bind(auth);
  auth.getCredentials = () => getCredentials().catch(markIfTemporary);
  return client;
};

export const gcsRequestDeadline = { ms: PAID_RESULT_CALL_DEADLINE_MS };

const callEnds = new AsyncLocalStorage<number>();

/** Runs `work` so that the requests it sends are aborted at `endsAt` (epoch ms), if that is before their own limit. */
export const endingBy = <T>(endsAt: number, work: () => T): T =>
  callEnds.run(endsAt, work);

const timeLeftMs = (): number => {
  const endsAt = callEnds.getStore();
  return endsAt === undefined
    ? gcsRequestDeadline.ms
    : Math.max(0, Math.min(gcsRequestDeadline.ms, endsAt - Date.now()));
};

interface TransportRetry {
  maxRetries?: number;
  totalTimeout?: number;
  maxRetryDelay?: number;
  retryableErrorFn: (error: GaxiosLikeError) => boolean;
}

interface GaxiosLikeError {
  config?: {
    signal?: AbortSignal;
    retryConfig?: { currentRetryAttempt?: number };
  };
}

/*
 * The library hands gaxios its own test of what to retry, which drops gaxios's limit on attempts and calls an aborted
 * request temporary, and its limits in seconds where gaxios reads milliseconds, which leaves no wait between attempts.
 * A request that failed would be sent again for as long as the process lives.
 */
const endRetries = (retry: TransportRetry): void => {
  const temporary = retry.retryableErrorFn;
  retry.retryableErrorFn = (error) =>
    error.config?.signal?.aborted !== true &&
    (error.config?.retryConfig?.currentRetryAttempt ?? 0) <
      (retry.maxRetries ?? 3) &&
    temporary(error);
  if (retry.totalTimeout !== undefined) retry.totalTimeout *= 1000;
  if (retry.maxRetryDelay !== undefined) retry.maxRetryDelay *= 1000;
};

/**
 * Gives every request that moves no file content a signal that aborts it at the deadline, its retries included, so a
 * call we stopped waiting for does not run on. Uploads and downloads are ended when their bytes stop instead. Every
 * request is also limited to the library's own number of retries.
 */
export const endRequestsAtDeadline = (client: Storage): Storage => {
  // The library takes no signal per call; its transport passes one on to the request.
  const transport = (
    client as unknown as {
      storageTransport: {
        retryOptions: TransportRetry;
        makeRequest: (
          request: {
            responseType?: unknown;
            multipart?: unknown;
            signal?: AbortSignal;
          },
          callback?: unknown,
        ) => unknown;
      };
    }
  ).storageTransport;
  endRetries(transport.retryOptions);
  const make = transport.makeRequest.bind(transport);
  transport.makeRequest = (request, callback) =>
    make(
      request.responseType === 'stream' || request.multipart !== undefined
        ? request
        : { ...request, signal: AbortSignal.timeout(timeLeftMs()) },
      callback,
    );
  return client;
};

export const gcsUploadRetry = { attempts: 4, baseDelayMs: 200 };

/*
 * Google's client waits for an answer for ever, and its `timeout` option bounds a whole request, which would cut off a
 * large transfer that is still moving. So a request for metadata has a deadline, and a transfer is ended only after
 * that long with no bytes moving. A one-request upload is buffered before it is sent, so only small files use one.
 */
const UPLOAD_PIECE_BYTES = 256 * 1024;
/*
 * Once the last piece is handed over, nothing more says whether bytes are moving: a one-request upload is sent only
 * then, and the buffers on the way can take a whole small file, resumable or not. So the answer is also allowed the
 * time a link this slow needs to send the file, up to `LONGEST_DRAIN_MS`: the buffers hold no more of a large one.
 */
const SLOWEST_UPLOAD_BYTES_PER_S = 16 * 1024;
const LONGEST_DRAIN_MS = 128_000;

const stalled = (what: string, ms: number): Error =>
  Object.assign(new Error(`${what} did not progress in ${ms} ms`), {
    name: 'TimeoutError',
  });

/** A signal that aborts after `ms` without a `moved()`. */
const idleWatch = (
  what: string,
  ms: number,
): {
  signal: AbortSignal;
  moved: (allowedMs?: number) => void;
  stop: () => void;
} => {
  const controller = new AbortController();
  let timer: NodeJS.Timeout | undefined;
  const stop = (): void => clearTimeout(timer);
  const moved = (allowedMs: number = ms): void => {
    stop();
    timer = setTimeout(
      () => controller.abort(stalled(what, allowedMs)),
      allowedMs,
    );
  };
  moved();
  return { signal: controller.signal, moved, stop };
};

/** A whole object, however long it takes, as long as its bytes keep coming. */
export async function readGcsObject(
  file: File,
  idleMs: number = PAID_RESULT_CALL_DEADLINE_MS,
): Promise<Buffer> {
  const chunks: Buffer[] = [];
  const watch = idleWatch('Google Cloud Storage download', idleMs);
  try {
    await pipeline(
      file.createReadStream(),
      new Writable({
        write: (chunk: Buffer, _encoding, done) => {
          watch.moved();
          chunks.push(chunk);
          done();
        },
      }),
      { signal: watch.signal },
    );
  } catch (error) {
    throw watch.signal.aborted ? (watch.signal.reason as Error) : error;
  } finally {
    watch.stop();
  }
  return Buffer.concat(chunks);
}

const upload = async (
  file: File,
  data: Buffer,
  options: CreateWriteStreamOptions,
  idleMs: number,
): Promise<void> => {
  const watch = idleWatch('Google Cloud Storage upload', idleMs);
  const drainMs = Math.min(
    Math.ceil((data.length / SLOWEST_UPLOAD_BYTES_PER_S) * 1000),
    LONGEST_DRAIN_MS,
  );
  // Handed over piece by piece, each one taken only as the last is sent on: that is the progress watched.
  const pieces = function* (): Generator<Buffer> {
    for (let at = 0; at < data.length; at += UPLOAD_PIECE_BYTES) {
      watch.moved();
      yield data.subarray(at, at + UPLOAD_PIECE_BYTES);
    }
    watch.moved(idleMs + drainMs);
  };
  try {
    await pipeline(
      Readable.from(pieces(), { objectMode: false }),
      file.createWriteStream(options),
      { signal: watch.signal },
    );
  } catch (error) {
    throw watch.signal.aborted ? (watch.signal.reason as Error) : error;
  } finally {
    watch.stop();
  }
};

/** The object's generation now; 0 (Google's "does not exist yet") when there is none. */
const generationOf = async (
  file: File,
  deadlineMs: number,
): Promise<string | number> => {
  try {
    const [metadata] = await withDeadline(
      file.getMetadata(),
      deadlineMs,
      'Google Cloud Storage metadata read',
    );
    return metadata.generation ?? 0;
  } catch (error) {
    if (isNoSuchObject(error)) return 0;
    throw error;
  }
};

const holds = async (
  file: File,
  data: Buffer,
  deadlineMs: number,
): Promise<boolean> => {
  try {
    const [metadata] = await withDeadline(
      file.getMetadata(),
      deadlineMs,
      'Google Cloud Storage metadata read',
    );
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
  idleMs: number = PAID_RESULT_CALL_DEADLINE_MS,
): Promise<void> {
  let generation = await generationOf(file, idleMs);
  let mayHaveLanded = false;
  for (let attempt = 1; ; attempt += 1) {
    try {
      await upload(
        file,
        data,
        { ...options, preconditionOpts: { ifGenerationMatch: generation } },
        idleMs,
      );
      return;
    } catch (error) {
      const lastAttempt = attempt >= gcsUploadRetry.attempts;
      if (gcsStatusOf(error) === 412) {
        // These bytes may be there already: our own, after a lost answer, or another writer's copy of them.
        if (await holds(file, data, idleMs)) return;
        if (mayHaveLanded || lastAttempt) throw error;
        // Another writer got in before any attempt of ours could have: write over it, as an unconditional write does.
        generation = await generationOf(file, idleMs);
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

const METADATA_PROBE_TIMEOUT_MS = 2000;

export const GCS_METADATA_UNANSWERED_MESSAGE =
  'The Google Cloud metadata server did not answer. The settings may be fine: try again. If this keeps happening, check that the server has a Google Cloud identity and that metadata.google.internal and 169.254.169.254 bypass the proxy (NO_PROXY).';

/** A connection that was made and then lost, unlike one that was never made. */
const isLostConnection = (error: unknown): boolean =>
  (error as { code?: unknown }).code === 'ECONNRESET';

/**
 * Whether a metadata server may be there, asked directly. Google's libraries read one that is busy (429, 503) or
 * slow like none at all. Nothing is there when its name does not resolve, nothing listens, or what answers is not a
 * metadata server, as outside Google Cloud.
 */
async function metadataServerMayBeThere(): Promise<boolean> {
  // Set to nothing is not set, as for Google's library.
  const set = (value: string | undefined): string | undefined =>
    value === '' ? undefined : value;
  const host =
    set(process.env.GCE_METADATA_IP) ??
    set(process.env.GCE_METADATA_HOST) ??
    'metadata.google.internal.';
  const base = /^https?:\/\//.test(host) ? host : `http://${host}`;
  try {
    const url = new URL(`${base}/computeMetadata/v1/instance`);
    // Node would send a user and password in the address to a host not yet known to be a metadata server.
    if (url.username !== '' || url.password !== '') return false;
    const transport = url.protocol === 'https:' ? https : http;
    return await new Promise<boolean>((resolve) => {
      transport
        .request(
          url,
          {
            // An agent of its own: the shared one, and fetch, can be set to go through a proxy, and no proxy may
            // answer for this host.
            agent: new transport.Agent(),
            headers: { 'Metadata-Flavor': 'Google' },
            signal: AbortSignal.timeout(METADATA_PROBE_TIMEOUT_MS),
          },
          (answer) => {
            answer.on('error', () => undefined).resume();
            resolve(
              isTemporaryStatus(answer.statusCode ?? 0) ||
                answer.headers['metadata-flavor'] === 'Google',
            );
          },
        )
        .on('error', (error) => {
          resolve(error.name === 'AbortError' || isLostConnection(error));
        })
        .end();
    });
  } catch {
    return false;
  }
}

let probing: Promise<boolean> | undefined;

/** One probe for every caller that failed together. */
const probeMetadataServer = (): Promise<boolean> => {
  probing ??= metadataServerMayBeThere().finally(() => {
    probing = undefined;
  });
  return probing;
};

/** What the libraries say when they found no identity, whatever the reason. */
const NO_IDENTITY_FOUND =
  /could not load the default credentials|unable to detect a project id/i;

/**
 * Google's libraries remember that a lookup of the server's identity found nothing, for the life of the client and of
 * the process: a metadata service that was busy or not yet reachable would need a restart. So a client that could not
 * sign in is dropped, and the next one looks again. When a metadata server may be there, the failure is reported as
 * a 503, so that it is not read as a server without an identity.
 */
const forgetWhenSignInFails = (client: Storage): Storage => {
  const auth = (
    client as unknown as {
      storageTransport: {
        authClient: {
          getClient: () => Promise<unknown>;
          getProjectId: () => Promise<string>;
        };
      };
    }
  ).storageTransport.authClient;
  const forget = async (error: unknown): Promise<never> => {
    if (clients.get(GCS_APPLICATION_DEFAULT) === client) {
      clients.delete(GCS_APPLICATION_DEFAULT);
      gcpMetadata.resetIsAvailableCache();
    }
    const { message } = (error ?? {}) as { message?: string };
    if (
      NO_IDENTITY_FOUND.test(message ?? '') &&
      (await probeMetadataServer())
    ) {
      throw Object.assign(
        new Error(GCS_METADATA_UNANSWERED_MESSAGE, { cause: error }),
        { code: 503 },
      );
    }
    throw error;
  };
  const getClient = auth.getClient.bind(auth);
  auth.getClient = () => getClient().catch(forget);
  const getProjectId = auth.getProjectId.bind(auth);
  auth.getProjectId = () => getProjectId().catch(forget);
  return client;
};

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
      client = forgetWhenSignInFails(
        endRequestsAtDeadline(keepSigningStatus(new Storage())),
      );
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
    client = endRequestsAtDeadline(
      keepSigningStatus(
        new Storage({ projectId: key.projectId, authClient: auth }),
      ),
    );
    clients.set(id, client);
  }
  return client;
}
