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
import { Logger } from '../../../libs/services/logger.service';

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
  getObject(params: { Bucket: string; Key: string }): {
    promise: () => Promise<{ Body?: Buffer }>;
  };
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
  copyObject(params: { Bucket: string; CopySource: string; Key: string }): {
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
export const STORAGE_S3_FORCE_PATH_STYLE_ENV = 'PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE';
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

function warnOnce(message: string): void {
  if (endpointWarned) {
    return;
  }
  endpointWarned = true;
  Logger.getInstance({ service: 'S3Client' }).warn(message);
}

/**
 * The endpoint the storage service talks to, or undefined for AWS itself.
 * Storage never follows an endpoint it did not choose, so the answer is the
 * first of `PIPESHUB_STORAGE_S3_ENDPOINT`, `AWS_ENDPOINT_URL_S3`, then
 * `AWS_ENDPOINT_URL` (the last two for installs that set them for storage,
 * with a warning). Every AWS SDK in the container (boto3 in the Python
 * services, so the S3 connector) also reads those two and would send its
 * requests to the storage endpoint. The client is built with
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
    if (legacyName !== undefined) {
      warnOnce(
        `${legacyName} is set next to ${STORAGE_S3_ENDPOINT_ENV}. Storage uses ${STORAGE_S3_ENDPOINT_ENV}, but AWS SDKs in the same container, including boto3 in the Python services and so the S3 connector, read ${legacyName} and send their requests to it. Unset ${legacyName} unless another component needs it.`,
      );
    }
    return stripTrailingSlashes(own);
  }
  if (legacyName === undefined) {
    return undefined;
  }
  warnOnce(
    `${legacyName} is used as the storage endpoint. Set ${STORAGE_S3_ENDPOINT_ENV} instead (for AWS S3 itself, to the regional S3 endpoint), and unset ${legacyName} unless another component needs it: AWS SDKs in the same container, including boto3 in the Python services and so the S3 connector, also read ${legacyName} and send their requests to the storage endpoint.`,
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

export function createS3Service(config: S3ServiceConfig): S3Service {
  const endpoint = resolveStorageS3Endpoint();
  const forcePathStyle =
    config.forcePathStyle === true || resolveStorageS3ForcePathStyle();
  const accessKeyId = nonEmpty(config.accessKeyId);
  const secretAccessKey = nonEmpty(config.secretAccessKey);
  const client = new S3Client({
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
      const expiresIn =
        typeof params.Expires === 'number' ? params.Expires : 3600;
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
        return await getSignedUrl(client, command as never, { expiresIn });
      } catch (error) {
        annotateError(error);
      }
    },
  };
}
