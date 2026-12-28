import { apiClient } from './axios-instance';
import { onSessionEnd } from './session-cache';

const pending = new Map<string, Promise<unknown>>();
// An answer that lands after its session ended never settles (`apiClient`): whoever is signed in next would wait on it.
onSessionEnd(() => pending.clear());

/**
 * A GET that several parts of the app make at the same moment (the org, read by the org profile and by the rail's
 * footer as the app starts): calls that overlap share one request. A call after it has answered asks again.
 */
export function sharedGet<T>(url: string): Promise<T> {
  const inFlight = pending.get(url) as Promise<T> | undefined;
  if (inFlight) return inFlight;
  const request: Promise<T> = apiClient
    .get<T>(url)
    .then(({ data }) => data)
    .finally(() => {
      if (pending.get(url) === request) pending.delete(url);
    });
  pending.set(url, request);
  return request;
}
