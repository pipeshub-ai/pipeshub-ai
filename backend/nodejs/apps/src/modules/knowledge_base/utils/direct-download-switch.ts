export const KB_DIRECT_DOWNLOAD_ENV = 'KB_DIRECT_DOWNLOAD_ENABLED';

/**
 * On only when the operator turned it on (KB_DIRECT_DOWNLOAD_ENABLED): a collection file on S3 or Azure storage is
 * then downloaded by the browser from a short-lived signed link to the bucket. Only the operator knows that browsers
 * can reach the bucket (a store at an internal address cannot be), so off keeps the download going through PipesHub.
 * Read per request: on only for 1/true/yes/on (any case), anything else off, so a mistyped value never fails a
 * download.
 */
export function kbDirectDownloadEnabled(
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean {
  return ['1', 'true', 'yes', 'on'].includes(
    (env[KB_DIRECT_DOWNLOAD_ENV] ?? '').trim().toLowerCase(),
  );
}
