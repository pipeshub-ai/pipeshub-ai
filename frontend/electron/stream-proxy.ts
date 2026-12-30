/** The body of the `stream/start` handler: a request of the renderer's, made by the main process (see main.ts). */
import { isExternalWebUrl } from './navigation';

export interface StreamStartPayload {
  streamId: string;
  url: string;
  method?: string;
  headers?: Record<string, string>;
  body?: string | Uint8Array;
}

export async function proxyStream(
  payload: StreamStartPayload | undefined,
  activeStreams: Map<string, AbortController>,
  send: (channel: string, data: unknown) => void,
  fetchFn: (url: string, init: RequestInit) => Promise<Response>,
): Promise<void> {
  const { streamId, url, method, headers, body } = payload || ({} as StreamStartPayload);
  if (!streamId || !url) return;
  // The main process can also read file: and app: addresses; a page that could name one would read the disk.
  if (!isExternalWebUrl(url)) {
    send('stream/error', { streamId, name: 'TypeError', message: 'Only http and https URLs can be requested.' });
    return;
  }

  const controller = new AbortController();
  activeStreams.set(streamId, controller);

  try {
    const response = await fetchFn(url, {
      method: method || 'GET',
      headers: headers || {},
      body: body != null ? (body as RequestInit['body']) : undefined,
      signal: controller.signal,
    });

    send('stream/headers', {
      streamId,
      status: response.status,
      statusText: response.statusText,
      ok: response.ok,
      headers: Object.fromEntries(response.headers.entries()),
    });

    if (!response.body) {
      send('stream/end', { streamId });
      return;
    }

    const reader = response.body.getReader();
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      // `value` is a Uint8Array — transferable over IPC as a plain buffer.
      send('stream/chunk', { streamId, chunk: value });
    }
    send('stream/end', { streamId });
  } catch (err) {
    const isAbort = err instanceof Error && (err.name === 'AbortError' || controller.signal.aborted);
    send('stream/error', {
      streamId,
      name: isAbort ? 'AbortError' : (err instanceof Error ? err.name : 'Error'),
      message: err instanceof Error ? err.message : 'Stream request failed',
    });
  } finally {
    activeStreams.delete(streamId);
  }
}
