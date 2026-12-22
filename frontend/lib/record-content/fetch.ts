import { AxiosError } from 'axios';
import { apiClient } from '@/lib/api/axios-instance';
import { ErrorType, processError, type ProcessedError } from '@/lib/api/api-error';
import { showErrorToast } from '@/lib/api/error-toast';
import type { FetchArgs, FetchResult } from './cache';

const STREAM_PATH = '/api/v1/knowledgeBase/stream/record';

/**
 * The cache's transport. It stays on `apiClient`, so the Electron base URL, the stale-401 guard,
 * the proactive refresh and request ids all apply. A 304 is a success status here:
 * it brings no body and no toast.
 *
 * A whole record can be 1 GB, so there is no total time cap: the load fails as a timeout only when no byte has
 * come for apiClient's timeout (90 s), which still bounds a transfer that hangs.
 */
export async function fetchRecordContent(args: FetchArgs): Promise<FetchResult> {
  const { recordId, variant, ifNoneMatch, signal, onProgress, suppressErrorToast, wantsValidator } = args;
  const stallMs = apiClient.defaults.timeout;
  const controller = new AbortController();
  const follow = () => controller.abort();
  signal.addEventListener('abort', follow, { once: true });
  if (signal.aborted) controller.abort();
  let stalled = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const arm = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      stalled = true;
      controller.abort();
    }, stallMs);
  };
  arm();
  try {
    const response = await apiClient.get<Blob>(`${STREAM_PATH}/${encodeURIComponent(recordId)}`, {
      responseType: 'blob',
      // The viewer asks for a scanned PDF's OCR text layer; the server sends the original when it keeps none.
      params: variant === 'pdf' ? { convertTo: 'application/pdf' } : { textLayer: 'true' },
      // The server computes a validator only for a request that asks for one.
      headers: {
        ...(ifNoneMatch ? { 'If-None-Match': ifNoneMatch } : {}),
        ...(wantsValidator ? { 'X-Record-Content-Open': '1' } : {}),
      },
      timeout: 0,
      signal: controller.signal,
      suppressErrorToast,
      validateStatus: (s) => (s >= 200 && s < 300) || s === 304,
      onDownloadProgress: (event) => {
        arm();
        const xhr = (event.event as { target?: XMLHttpRequest } | undefined)?.target;
        onProgress({
          loaded: event.loaded,
          status: xhr?.status ?? 200,
          etag: xhr?.getResponseHeader?.('ETag') ?? null,
        });
      },
    });
    if (response.status === 304) return { status: 304 };
    const blob = response.data;
    const etag = (response.headers?.etag as string | undefined) ?? null;
    return { status: 200, blob, etag, mime: blob.type || (response.headers?.['content-type'] as string) || '' };
  } catch (error) {
    if (!stalled || (error as ProcessedError | null)?.type !== ErrorType.REQUEST_CANCELLED) throw error;
    // The same error, and toast, as apiClient's own timeout gave before: callers and their messages do not change.
    const timedOut = processError(new AxiosError(`timeout of ${stallMs}ms exceeded`, AxiosError.ECONNABORTED));
    if (!suppressErrorToast) showErrorToast(timedOut);
    throw timedOut;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', follow);
  }
}
