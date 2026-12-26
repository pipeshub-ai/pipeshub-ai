import { AsyncLocalStorage } from 'async_hooks';
import { DefaultAzureCredential } from '@azure/identity';
import { BlobServiceClient, StoragePipelineOptions } from '@azure/storage-blob';
import type { TokenCredential } from '@azure/core-auth';
import type { PipelinePolicy } from '@azure/core-rest-pipeline';
import { isTemporaryStatus } from '../providers/vendor-failure';

/**
 * Keyless (Microsoft Entra ID) access to Azure Blob Storage. Used only when the saved settings say `authMethod:
 * 'identity'`: never as a fallback for a key that is missing or refused.
 */

/** The value of the stored `authMethod` that selects workload or managed identity. */
export const AZURE_IDENTITY_AUTH = 'identity';

/**
 * The only hosts a token for this server's identity is sent to. The endpoint comes from the settings, so anything
 * else would hand the token to whoever the settings name.
 */
export const AZURE_IDENTITY_ENDPOINT_SUFFIXES: readonly string[] = [
  'core.windows.net',
  'core.usgovcloudapi.net',
  'core.chinacloudapi.cn',
];

const ACCOUNT_NAME = /^[a-z0-9]{3,24}$/;

export const AZURE_IDENTITY_ENDPOINT_MESSAGE =
  'Signing in with a managed identity needs a storage account name (3-24 lowercase letters and digits), https, and an Azure endpoint suffix (core.windows.net, core.usgovcloudapi.net or core.chinacloudapi.cn).';

export function isAzureIdentityEndpoint(settings: {
  accountName?: string;
  endpointProtocol?: string;
  endpointSuffix?: string;
}): boolean {
  return (
    ACCOUNT_NAME.test(settings.accountName ?? '') &&
    (settings.endpointProtocol ?? 'https') === 'https' &&
    AZURE_IDENTITY_ENDPOINT_SUFFIXES.includes(
      settings.endpointSuffix ?? 'core.windows.net',
    )
  );
}

/** What Node calls a certificate it does not accept, as from a private CA it was not told about. */
const UNTRUSTED_CERTIFICATE =
  /^(DEPTH_ZERO_SELF_SIGNED_CERT|SELF_SIGNED_CERT_IN_CHAIN|UNABLE_TO_VERIFY_LEAF_SIGNATURE|UNABLE_TO_GET_ISSUER_CERT(_LOCALLY)?|CERT_[A-Z_]+|ERR_TLS_CERT_ALTNAME_INVALID)$/;

/** What one caller's own token requests met. */
export interface SignInNotes {
  blocked: boolean;
}

export const signInNotes = new AsyncLocalStorage<SignInNotes>();

/**
 * The token library reports a certificate it does not trust like a lost connection, and a proxy that wants a password
 * like a missing identity, so both are noted on the wire. Only https: a managed identity endpoint is plain http.
 */
export const noteBlockedSignIn: PipelinePolicy = {
  name: 'noteBlockedSignIn',
  async sendRequest(request, next) {
    const notes = request.url.startsWith('https://')
      ? signInNotes.getStore()
      : undefined;
    try {
      const response = await next(request);
      if (notes) notes.blocked = response.status === 407;
      return response;
    } catch (error) {
      if (notes) {
        const { code } = error as { code?: unknown };
        notes.blocked = UNTRUSTED_CERTIFICATE.test(String(code));
      }
      throw error;
    }
  },
};

let credential: TokenCredential | undefined;

/** One credential per process, so its token cache outlives the per-request adapters. */
export function azureCredential(): TokenCredential {
  credential ??= new DefaultAzureCredential({
    additionalPolicies: [{ policy: noteBlockedSignIn, position: 'perRetry' }],
  });
  return credential;
}

export function createIdentityBlobServiceClient(
  url: string,
  token: TokenCredential = azureCredential(),
  options?: StoragePipelineOptions,
): BlobServiceClient {
  return new BlobServiceClient(url, token, options);
}

/** A failure to get a token at all, as opposed to the storage service refusing one. */
export function isAzureCredentialUnavailable(error: unknown): boolean {
  const name = (error as { name?: unknown } | null)?.name;
  return (
    name === 'CredentialUnavailableError' ||
    name === 'AuthenticationError' ||
    name === 'AggregateAuthenticationError'
  );
}

const NETWORK_CODES =
  /^(network_error|ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENETUNREACH|EHOSTUNREACH|EAI_AGAIN|ENOTFOUND|REQUEST_SEND_ERROR)$/;

/**
 * Whether a token could not be had for a reason that passes: the identity endpoint did not answer, or said to try
 * again. The SDK reports these as "credential unavailable" too, with the real failure as a cause or a member.
 */
export function isTemporaryIdentityFailure(error: unknown, depth = 0): boolean {
  if (!error || typeof error !== 'object' || depth > 5) return false;
  const { status, statusCode, code, errorCode, cause, errors } = error as {
    status?: unknown;
    statusCode?: unknown;
    code?: unknown;
    errorCode?: unknown;
    cause?: unknown;
    errors?: unknown;
  };
  if (
    [status, statusCode].some(
      (value) => typeof value === 'number' && isTemporaryStatus(value),
    ) ||
    [code, errorCode].some(
      (value) => typeof value === 'string' && NETWORK_CODES.test(value),
    )
  ) {
    return true;
  }
  const inner = Array.isArray(errors) ? (errors as unknown[]) : [];
  return [cause, ...inner].some((each) =>
    isTemporaryIdentityFailure(each, depth + 1),
  );
}
