import { getClientImage } from './client_metadata_document';

/**
 * The logo an app gave us (`logo_uri`), for the consent page. The page gets it as a `data:` URI
 * rather than the app's own link: a deployment's Content-Security-Policy may allow images only from
 * a few hosts (ChatGPT's logo host is rarely one of them), and every policy that allows images at
 * all allows `data:`. It also keeps the person's browser from calling the app's host before they
 * decide. Only PNG, JPEG, GIF and WebP pass, checked by their first bytes: never SVG, which can
 * carry script.
 */

const MAX_LOGO_BYTES = 256 * 1024;
const LOGO_TTL_MS = 60 * 60 * 1000;
// A logo that failed is tried again sooner, so a host's short outage does not hide it for an hour.
const FAILED_LOGO_TTL_MS = 5 * 60 * 1000;
const MAX_CACHED_LOGOS = 200;

type ImageType = 'image/png' | 'image/jpeg' | 'image/gif' | 'image/webp';

/** The raster type the bytes start with, or `undefined` for anything else (SVG, HTML, text). */
export function sniffImageType(bytes: Buffer): ImageType | undefined {
  if (
    bytes.length >= 8 &&
    bytes.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))
  ) {
    return 'image/png';
  }
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return 'image/jpeg';
  }
  const head = bytes.subarray(0, 6).toString('latin1');
  if (head === 'GIF87a' || head === 'GIF89a') return 'image/gif';
  if (
    bytes.length >= 12 &&
    bytes.subarray(0, 4).toString('latin1') === 'RIFF' &&
    bytes.subarray(8, 12).toString('latin1') === 'WEBP'
  ) {
    return 'image/webp';
  }
  return undefined;
}

interface CachedLogo {
  dataUri: string | undefined;
  expiresAt: number;
}

const cache = new Map<string, CachedLogo>();
const inFlight = new Map<string, Promise<string | undefined>>();

async function fetchLogo(logoUrl: string): Promise<string | undefined> {
  let url: URL;
  try {
    url = new URL(logoUrl);
  } catch {
    return undefined;
  }
  // https only: the consent page is served over https, and the guarded fetch speaks nothing else.
  if (url.protocol !== 'https:') return undefined;
  try {
    const bytes = await getClientImage(url, MAX_LOGO_BYTES);
    const type = sniffImageType(bytes);
    return type ? `data:${type};base64,${bytes.toString('base64')}` : undefined;
  } catch {
    return undefined;
  }
}

/**
 * The app's logo as a `data:` URI, or `undefined` when there is none, it is not an https URL, the
 * host refuses or is not public, or it is not a small raster image. Never throws: without a logo
 * the consent page shows its generic app icon. Results are kept for an hour (a failure for five
 * minutes) so a busy consent page does not fetch the logo every time.
 */
export async function clientLogoDataUri(logoUrl: string | undefined): Promise<string | undefined> {
  if (!logoUrl) return undefined;
  const now = Date.now();
  const hit = cache.get(logoUrl);
  if (hit && hit.expiresAt > now) return hit.dataUri;
  const pending = inFlight.get(logoUrl);
  if (pending) return pending;
  const promise = fetchLogo(logoUrl)
    .then((dataUri) => {
      cache.delete(logoUrl);
      if (cache.size >= MAX_CACHED_LOGOS) {
        const oldest = cache.keys().next().value;
        if (oldest !== undefined) cache.delete(oldest);
      }
      cache.set(logoUrl, {
        dataUri,
        expiresAt: Date.now() + (dataUri ? LOGO_TTL_MS : FAILED_LOGO_TTL_MS),
      });
      return dataUri;
    })
    .finally(() => {
      inFlight.delete(logoUrl);
    });
  inFlight.set(logoUrl, promise);
  return promise;
}

/** Tests start from an empty cache. */
export function clearClientLogoCache(): void {
  cache.clear();
  inFlight.clear();
}
