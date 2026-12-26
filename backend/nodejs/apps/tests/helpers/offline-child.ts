/**
 * Preload (`node -r`) for a test's child process, which the suite's guards do not reach: a connection past
 * this host is refused, and no name but localhost resolves.
 */
import dns from 'dns';
import net from 'net';
import { isLocal } from './no-network';

type Callback = (error: Error | null, address?: unknown, family?: number) => void;
type Lookup = (hostname: string, options: unknown, callback: Callback) => void;
type Options = { host?: string; port?: number | string; path?: string; lookup?: Lookup };

const normalize = (net as unknown as { _normalizeArgs(args: unknown[]): [Options] })._normalizeArgs;
const realConnect = net.Socket.prototype.connect as (...args: unknown[]) => net.Socket;

net.Socket.prototype.connect = function offlineConnect(this: net.Socket, ...args: unknown[]) {
  // net.connect() and the HTTP agents hand over arguments they have normalised already, as one array.
  const [options] = Array.isArray(args[0]) ? (args[0] as [Options]) : normalize(args);
  if (options.path !== undefined || isLocal(options.host)) return realConnect.apply(this, args);
  const refusal = (address: unknown): Error =>
    Object.assign(new Error(`unit tests do not reach the network: ${String(address)}:${options.port}`), {
      code: 'ECONNREFUSED',
    });
  const { lookup } = options;
  if (lookup !== undefined && !net.isIP(options.host ?? '')) {
    // The caller resolves the name itself (fetch names the origin and resolves the proxy): judge the answer.
    options.lookup = (hostname, lookupOptions, callback) =>
      lookup(hostname, lookupOptions, (error, address, family) => {
        const answers = Array.isArray(address) ? (address as { address: string }[]) : [{ address: String(address) }];
        const outside = error === null ? answers.find((answer) => !isLocal(answer.address)) : undefined;
        callback(outside === undefined ? error : refusal(outside.address), address, family);
      });
    return realConnect.apply(this, args);
  }
  const error = refusal(options.host);
  process.nextTick(() => this.destroy(error));
  return this;
} as typeof net.Socket.prototype.connect;

const realLookup = dns.lookup as unknown as (...args: unknown[]) => void;

dns.lookup = ((hostname: string, ...rest: unknown[]) => {
  if (isLocal(hostname)) return realLookup(hostname, ...rest);
  const callback = rest[rest.length - 1] as (error: NodeJS.ErrnoException) => void;
  process.nextTick(callback, Object.assign(new Error(`getaddrinfo ENOTFOUND ${hostname}`), { code: 'ENOTFOUND' }));
}) as typeof dns.lookup;
