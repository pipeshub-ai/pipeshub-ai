import http from 'http';
import https from 'https';
import { envProxyAgentOptions } from '../../../libs/http/proxy-agent';
import {
  CompleteMultipartUploadCommand,
  CopyObjectCommand,
  CreateMultipartUploadCommand,
  DeleteObjectCommand,
  DeleteObjectsCommand,
  GetObjectCommand,
  HeadObjectCommand,
  ListObjectsV2Command,
  PutObjectCommand,
  S3Client,
  UploadPartCommand,
  type GetObjectCommandOutput,
} from '@aws-sdk/client-s3';
import { Upload } from '@aws-sdk/lib-storage';
import { getSignedUrl } from '@aws-sdk/s3-request-presigner';
import type { Readable } from 'stream';
import { Logger } from '../../../libs/services/logger.service';
import { signedLinkLifetimeSeconds } from '../utils/signed-link-lifetime';

/**
 * v2-shaped S3 client implemented with AWS SDK v3.
 * Call sites and unit tests keep using `.promise()` and `getSignedUrlPromise`.
 * v3 signs with Signature Version 4, which SSE-KMS buckets require.
 */
export interface S3Service {
  upload(params: {
    Bucket: string;
    Key: string;
    Body: Buffer;
    ContentType?: string;
  }): { promise: () => Promise<{ Key?: string }> };
  headObject(params: { Bucket: string; Key: string }): {
    promise: () => Promise<{
      ContentLength?: number;
      ETag?: string;
      LastModified?: Date;
    }>;
  };
  deleteObject(params: { Bucket: string; Key: string }): {
    promise: () => Promise<unknown>;
  };
  getObject(params: { Bucket: string; Key: string; Range?: string }): {
    promise: () => Promise<{ Body?: Buffer }>;
  };
  getObjectStream(params: { Bucket: string; Key: string }): Promise<Readable>;
  createMultipartUpload(params: {
    Bucket: string;
    Key: string;
    ContentType?: string;
  }): { promise: () => Promise<{ UploadId?: string }> };
  completeMultipartUpload(params: {
    Bucket: string;
    Key: string;
    UploadId: string;
    MultipartUpload: { Parts: Array<{ ETag: string; PartNumber: number }> };
  }): { promise: () => Promise<{ Key?: string }> };
  deleteObjects(params: {
    Bucket: string;
    Delete: { Objects: Array<{ Key: string; ETag?: string }>; Quiet?: boolean };
  }): {
    promise: () => Promise<{
      Errors?: Array<{ Key?: string; Code?: string; Message?: string }>;
    }>;
  };
  listObjectsV2(params: {
    Bucket: string;
    Prefix: string;
    ContinuationToken?: string;
    MaxKeys?: number;
  }): {
    promise: () => Promise<{
      Contents?: Array<{
        Key?: string;
        Size?: number;
        LastModified?: Date;
        ETag?: string;
      }>;
      IsTruncated?: boolean;
      NextContinuationToken?: string;
    }>;
  };
  copyObject(params: {
    Bucket: string;
    CopySource: string;
    Key: string;
    MetadataDirective?: 'COPY' | 'REPLACE';
    ContentType?: string;
  }): {
    promise: () => Promise<unknown>;
  };
  getSignedUrlPromise(
    operation: string,
    params: Record<string, unknown>,
  ): Promise<string>;
}

export interface S3ServiceConfig {
  region: string;
  accessKeyId?: string;
  secretAccessKey?: string;
  forcePathStyle?: boolean;
  /** Instead of the storage endpoint: only to sign links a client will use. */
  endpoint?: string;
}

function annotateError(error: unknown): never {
  if (typeof error === 'object' && error !== null) {
    const record = error as {
      name?: string;
      code?: string;
      $metadata?: { httpStatusCode?: number };
    };
    if (record.code === undefined || record.code === '') {
      // A 404 is not always a missing object: `NoSuchBucket` read as
      // `NotFound` would let callers delete a document whose object is fine.
      if (record.name !== undefined && record.name !== '') {
        record.code = record.name;
      } else if (record.$metadata?.httpStatusCode === 404) {
        record.code = 'NotFound';
      }
    }
  }
  throw error;
}

async function send<T>(client: S3Client, command: object): Promise<T> {
  try {
    // S3Client.send overloads don't share a command parameter type.
    return (await client.send(command as never)) as T;
  } catch (error) {
    annotateError(error);
  }
}

function promised<T>(fn: () => Promise<T>): { promise: () => Promise<T> } {
  return {
    promise: async () => {
      try {
        return await fn();
      } catch (error) {
        annotateError(error);
      }
    },
  };
}

function nonEmpty(value: string | undefined): string | undefined {
  if (value === undefined || value === '') {
    return undefined;
  }
  return value;
}

/** The storage service's own endpoint for an S3-compatible store (MinIO, SeaweedFS, ...). */
export const STORAGE_S3_ENDPOINT_ENV = 'PIPESHUB_STORAGE_S3_ENDPOINT';
/** `true` addresses the bucket in the path, as most S3-compatible stores need. */
export const STORAGE_S3_FORCE_PATH_STYLE_ENV =
  'PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE';
const LEGACY_ENDPOINT_ENV = 'AWS_ENDPOINT_URL_S3';
/** The SDK-wide endpoint every AWS SDK in the process reads for every service. */
const GLOBAL_ENDPOINT_ENV = 'AWS_ENDPOINT_URL';
const LEGACY_FORCE_PATH_STYLE_ENV = 'AWS_S3_FORCE_PATH_STYLE';

let endpointWarned = false;

/** Test hook: lets a test see the one-time warning again. */
export function resetLegacyEndpointWarning(): void {
  endpointWarned = false;
}

function stripTrailingSlashes(value: string): string {
  return value.replace(/\/+$/, '');
}

function envValue(name: string): string | undefined {
  return nonEmpty(process.env[name]?.trim());
}

function warnOnce(message: string, variable: string): void {
  if (endpointWarned) {
    return;
  }
  endpointWarned = true;
  // A fixed message; the variable's name goes in a field and its value nowhere.
  Logger.getInstance({ service: 'S3Client' }).warn(message, {
    variable,
    storage_variable: STORAGE_S3_ENDPOINT_ENV,
  });
}

/** The fixed text of the one-time endpoint warning. */
export const LEGACY_ENDPOINT_WARNINGS = {
  /** An old variable next to the new one, while other AWS SDKs still read it. */
  besideOwn:
    'An old S3 endpoint variable is set next to the storage endpoint variable. Storage uses its own variable, but other AWS SDKs in the same container, including boto3 in the Python services and so the S3 connector, read the old one and send their requests to it. Unset it unless another component needs it.',
  /** Storage falls back to an old variable that other AWS SDKs also read. */
  fallback:
    'Storage uses an old S3 endpoint variable. Set the storage endpoint variable instead (for AWS S3 itself, to the regional S3 endpoint), and unset the old one unless another component needs it: other AWS SDKs in the same container, including boto3 in the Python services and so the S3 connector, also read it and send their requests to the storage endpoint.',
  /** Storage falls back to AWS_ENDPOINT_URL_S3 while AWS_IGNORE_CONFIGURED_ENDPOINT_URLS keeps other SDKs off it. */
  fallbackOnlyReader:
    'Storage uses an old S3 endpoint variable. Set the storage endpoint variable instead. Storage is its only reader here: AWS_IGNORE_CONFIGURED_ENDPOINT_URLS is true, so other AWS SDKs in the container ignore it.',
} as const;

/**
 * The endpoint the storage service talks to, or undefined for AWS itself.
 * Storage never follows an endpoint it did not choose, so the answer is the
 * first of `PIPESHUB_STORAGE_S3_ENDPOINT`, `AWS_ENDPOINT_URL_S3`, then
 * `AWS_ENDPOINT_URL` (the last two for installs that set them for storage,
 * with a warning). Unless `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS` is `true`,
 * every AWS SDK in the container (boto3 in the Python services, so the S3
 * connector) also reads those two and would send its requests to the storage
 * endpoint; with the flag, storage is their only reader, which the fallback
 * warning says, and an old variable next to the new one is not warned
 * about. The client is built with
 * `ignoreConfiguredEndpointUrls`, so the SDK picks up no endpoint from the
 * environment or the shared AWS config file (a `endpoint_url` there no longer
 * moves storage, and this is not warned about). At
 * most one warning per process; it never prints a value.
 */
export function resolveStorageS3Endpoint(): string | undefined {
  const own = envValue(STORAGE_S3_ENDPOINT_ENV);
  // AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true means "no endpoint from the
  // environment or shared config", so the SDK-wide AWS_ENDPOINT_URL is skipped.
  // AWS_ENDPOINT_URL_S3 stays: storage read it explicitly before this change.
  const ignoreGlobal =
    envValue('AWS_IGNORE_CONFIGURED_ENDPOINT_URLS')?.toLowerCase() === 'true';
  const legacyName = [
    LEGACY_ENDPOINT_ENV,
    ...(ignoreGlobal ? [] : [GLOBAL_ENDPOINT_ENV]),
  ].find((name) => envValue(name) !== undefined);
  if (own !== undefined) {
    // Under the flag no other SDK reads the old variable, so it misleads nothing.
    if (legacyName !== undefined && !ignoreGlobal) {
      warnOnce(LEGACY_ENDPOINT_WARNINGS.besideOwn, legacyName);
    }
    return stripTrailingSlashes(own);
  }
  if (legacyName === undefined) {
    return undefined;
  }
  warnOnce(
    ignoreGlobal
      ? LEGACY_ENDPOINT_WARNINGS.fallbackOnlyReader
      : LEGACY_ENDPOINT_WARNINGS.fallback,
    legacyName,
  );
  return stripTrailingSlashes(envValue(legacyName) as string);
}

/** `PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE` (`true` or `1`, any case), else the older `AWS_S3_FORCE_PATH_STYLE`. */
export function resolveStorageS3ForcePathStyle(): boolean {
  const raw =
    nonEmpty(process.env[STORAGE_S3_FORCE_PATH_STYLE_ENV]?.trim()) ??
    nonEmpty(process.env[LEGACY_FORCE_PATH_STYLE_ENV]?.trim());
  const value = raw?.toLowerCase();
  return value === 'true' || value === '1';
}

/** The address clients reach the store at, when it differs from the one PipesHub uses. */
export const STORAGE_S3_PUBLIC_ENDPOINT_ENV =
  'PIPESHUB_STORAGE_S3_PUBLIC_ENDPOINT';

const warnedUploadAddress = new Set<string>();

/** Test hook: lets a test see the upload address warnings again. */
export function resetUploadAddressWarnings(): void {
  warnedUploadAddress.clear();
}

function warnUploadAddress(message: string): void {
  if (warnedUploadAddress.has(message)) return;
  warnedUploadAddress.add(message);
  Logger.getInstance({ service: 'S3Client' }).warn(message, {
    variable: STORAGE_S3_PUBLIC_ENDPOINT_ENV,
  });
}

/** A loopback address or a one-word host name: reachable only from where PipesHub runs. */
function looksInternal(endpoint: string): boolean {
  try {
    const { hostname } = new URL(endpoint);
    return (
      hostname === 'localhost' ||
      hostname === '[::1]' ||
      hostname.startsWith('127.') ||
      !/[.:]/.test(hostname)
    );
  } catch {
    return false;
  }
}

/**
 * The endpoint upload links are signed for: undefined to use the storage
 * endpoint, null when the setting is not an address, so that no link is signed.
 */
export function resolveStorageS3PublicEndpoint(): string | null | undefined {
  const value = envValue(STORAGE_S3_PUBLIC_ENDPOINT_ENV);
  if (value === undefined) {
    const own = resolveStorageS3Endpoint();
    if (own !== undefined && looksInternal(own)) {
      warnUploadAddress(
        'Upload links use the storage endpoint, which looks internal; clients outside may not reach it. Set the public storage endpoint variable.',
      );
    }
    return undefined;
  }
  const protocol = URL.canParse(value) ? new URL(value).protocol : '';
  if (protocol === 'https:') return stripTrailingSlashes(value);
  if (protocol === 'http:') {
    warnUploadAddress(
      'The public storage endpoint uses plain http, so uploaded files are not encrypted on the way.',
    );
    return stripTrailingSlashes(value);
  }
  warnUploadAddress(
    'The public storage endpoint is not an http or https address, so upload links cannot be signed.',
  );
  return null;
}

/**
 * Where the client sends requests: the storage endpoint (`resolveStorageS3Endpoint`,
 * unset on AWS) and whether the bucket goes in the path instead of the host name.
 * The storage adapter builds and parses object URLs from the same values, so a
 * URL it saves names the object the client reads.
 */
export function s3Addressing(forcePathStyle?: boolean): {
  endpoint: string | undefined;
  forcePathStyle: boolean;
} {
  return {
    // Without its trailing slash (resolveStorageS3Endpoint strips it): the SDK
    // would put `<base>//<key>` in a virtual-hosted URL, a key the adapter's
    // own URLs do not name.
    endpoint: resolveStorageS3Endpoint(),
    forcePathStyle: forcePathStyle === true || resolveStorageS3ForcePathStyle(),
  };
}

export function createS3Service(config: S3ServiceConfig): S3Service {
  const addressing = s3Addressing(config.forcePathStyle);
  const { forcePathStyle } = addressing;
  const endpoint = config.endpoint ?? addressing.endpoint;
  const accessKeyId = nonEmpty(config.accessKeyId);
  const secretAccessKey = nonEmpty(config.secretAccessKey);
  const proxy = envProxyAgentOptions();
  const client = new S3Client({
    // The SDK builds its own agents, which would ignore the deployment's proxy.
    ...(proxy.proxyEnv && {
      requestHandler: {
        httpAgent: new http.Agent({
          keepAlive: true,
          maxSockets: 50,
          ...proxy,
        }),
        httpsAgent: new https.Agent({
          keepAlive: true,
          maxSockets: 50,
          ...proxy,
        }),
      },
    }),
    region: config.region,
    endpoint,
    // Storage uses only what resolveStorageS3Endpoint chose; the SDK must not
    // pick up AWS_ENDPOINT_URL(_S3) or a shared-config endpoint_url itself.
    ignoreConfiguredEndpointUrls: true,
    forcePathStyle,
    maxAttempts: 9,
    // The WHEN_SUPPORTED default signs a CRC32 of the empty presign body into
    // put/part URLs, so S3 rejects the real upload; GET URLs gain
    // x-amz-checksum-mode, which S3-compatible stores refuse.
    requestChecksumCalculation: 'WHEN_REQUIRED',
    responseChecksumValidation: 'WHEN_REQUIRED',
    credentials:
      accessKeyId !== undefined && secretAccessKey !== undefined
        ? { accessKeyId, secretAccessKey }
        : undefined,
  });

  return {
    upload(params) {
      return promised(async () => {
        const result = await new Upload({ client, params }).done();
        return { Key: result.Key };
      });
    },
    headObject(params) {
      return promised(() => send(client, new HeadObjectCommand(params)));
    },
    deleteObject(params) {
      return promised(() => send(client, new DeleteObjectCommand(params)));
    },
    getObject(params) {
      return promised(async () => {
        const response = await send<GetObjectCommandOutput>(
          client,
          new GetObjectCommand(params),
        );
        const body = response.Body;
        if (body && typeof body.transformToByteArray === 'function') {
          return { Body: Buffer.from(await body.transformToByteArray()) };
        }
        return { Body: undefined };
      });
    },
    async getObjectStream(params) {
      const response = await send<GetObjectCommandOutput>(
        client,
        new GetObjectCommand(params),
      );
      return response.Body as Readable;
    },
    createMultipartUpload(params) {
      return promised(() =>
        send(client, new CreateMultipartUploadCommand(params)),
      );
    },
    completeMultipartUpload(params) {
      return promised(() =>
        send(client, new CompleteMultipartUploadCommand(params)),
      );
    },
    deleteObjects(params) {
      return promised(() => send(client, new DeleteObjectsCommand(params)));
    },
    listObjectsV2(params) {
      return promised(() => send(client, new ListObjectsV2Command(params)));
    },
    copyObject(params) {
      return promised(() => send(client, new CopyObjectCommand(params)));
    },
    async getSignedUrlPromise(operation, params) {
      const expiresIn = signedLinkLifetimeSeconds(params.Expires);
      const { Expires: _expires, ...rest } = params;
      const input = rest as {
        Bucket: string;
        Key: string;
        PartNumber?: number;
        UploadId?: string;
        ResponseContentDisposition?: string;
        ContentType?: string;
        IfNoneMatch?: string;
        IfMatch?: string;
      };
      let command: GetObjectCommand | PutObjectCommand | UploadPartCommand;
      if (operation === 'getObject') {
        command = new GetObjectCommand(input);
      } else if (operation === 'putObject') {
        command = new PutObjectCommand(input);
      } else if (operation === 'uploadPart') {
        if (
          typeof input.PartNumber !== 'number' ||
          input.UploadId === undefined ||
          input.UploadId === ''
        ) {
          throw new Error(
            'uploadPart presign requires PartNumber and UploadId',
          );
        }
        command = new UploadPartCommand({
          Bucket: input.Bucket,
          Key: input.Key,
          PartNumber: input.PartNumber,
          UploadId: input.UploadId,
        });
      } else {
        throw new Error(`Unsupported presign operation: ${operation}`);
      }
      try {
        return await getSignedUrl(client, command as never, {
          expiresIn,
          // A checksum moved to the query string is not checked against the body.
          ...('ChecksumSHA256' in input && {
            unhoistableHeaders: new Set(['x-amz-checksum-sha256']),
          }),
        });
      } catch (error) {
        annotateError(error);
      }
    },
  };
}
