/**
 * Whether a model endpoint may be declared local (`locality: "local"`), from
 * the URL text alone. A declaration only: no name is resolved here, and the
 * address a connection reaches is checked when it is dialled.
 *
 * Python's classifier (backend/python/app/ai_mode/locality.py) answers every
 * row of contracts/ai-mode/locality-cases.json the same way, and the lists
 * below equal that file's (a test keeps them so).
 */
import { isIPv4, isIPv6 } from 'net';

/** Cloud metadata services that sit inside an otherwise local range. */
export const METADATA_ADDRESSES: readonly string[] = [
  '100.100.100.200',
  '168.63.129.16',
  'fd00:ec2::254',
];
/** A name with one of these labels anywhere is treated as a metadata service. */
export const METADATA_LABELS: readonly string[] = ['instance-data', 'metadata'];
export const LOCAL_NETWORKS: readonly string[] = [
  '10.0.0.0/8',
  '100.64.0.0/10',
  '127.0.0.0/8',
  '172.16.0.0/12',
  '192.168.0.0/16',
  '::1/128',
  'fc00::/7',
];
export const LOCAL_NAME_SUFFIXES: readonly string[] = [
  '.home.arpa',
  '.internal',
  '.lan',
  '.local',
  '.localhost',
];

type Bytes = number[];

function ipv4Bytes(text: string): Bytes | null {
  if (!isIPv4(text)) return null;
  return text.split('.').map(Number);
}

function ipv6Bytes(text: string): Bytes | null {
  if (!isIPv6(text)) return null;
  let groupsText = text;
  let tail: number[] = [];
  const lastColon = groupsText.lastIndexOf(':');
  const last = groupsText.slice(lastColon + 1);
  if (last.includes('.')) {
    const v4 = ipv4Bytes(last);
    if (!v4) return null;
    tail = [0, 2].map((i) => ((v4[i] ?? 0) << 8) | (v4[i + 1] ?? 0));
    groupsText = groupsText.slice(0, lastColon + 1) + '0';
  }
  const [head, rest] = groupsText.split('::') as [string, string | undefined];
  const parse = (part: string): number[] =>
    part === '' ? [] : part.split(':').map((g) => parseInt(g, 16));
  let groups: number[];
  if (rest === undefined) {
    groups = parse(head);
  } else {
    const left = parse(head);
    const right = parse(rest);
    groups = [
      ...left,
      ...Array<number>(8 - left.length - right.length).fill(0),
      ...right,
    ];
  }
  if (tail.length) groups = [...groups.slice(0, 6), ...tail];
  if (groups.length !== 8) return null;
  return groups.flatMap((g) => [(g >> 8) & 0xff, g & 0xff]);
}

function addressBytes(text: string): Bytes | null {
  return ipv4Bytes(text) ?? ipv6Bytes(text);
}

function inNetwork(address: Bytes, cidr: string): boolean {
  const [base, bitsText] = cidr.split('/') as [string, string];
  const network = addressBytes(base);
  if (!network || network.length !== address.length) return false;
  let bits = Number(bitsText);
  for (let i = 0; i < address.length && bits > 0; i++, bits -= 8) {
    const mask = bits >= 8 ? 0xff : (0xff << (8 - bits)) & 0xff;
    if (((address[i] ?? 0) & mask) !== ((network[i] ?? 0) & mask)) return false;
  }
  return true;
}

const sameBytes = (a: Bytes, b: Bytes | null): boolean =>
  b !== null && a.length === b.length && a.every((value, i) => value === b[i]);

function addressIsLocal(address: Bytes): boolean {
  // An IPv4-mapped address reaches the IPv4 host it carries.
  if (
    address.length === 16 &&
    address.slice(0, 10).every((b) => b === 0) &&
    address[10] === 0xff &&
    address[11] === 0xff
  ) {
    return addressIsLocal(address.slice(12));
  }
  if (METADATA_ADDRESSES.some((m) => sameBytes(address, addressBytes(m)))) {
    return false;
  }
  return LOCAL_NETWORKS.some((cidr) => inNetwork(address, cidr));
}

// Anything outside printable ASCII (whitespace, control, non-ASCII) or a backslash: URL
// parsers disagree on those, so the two languages could disagree on the host.
const UNSAFE_INPUT = /[^\x21-\x7e]|\\/;
const HOST_NAME = /^[a-z0-9._-]+$/;
// The authority as written, before the URL parser decodes or repairs it.
const AUTHORITY = /^[a-z][a-z0-9+.-]*:\/\/([^/?#]*)/i;
const NUMERIC_LABEL = /^(?:0x[0-9a-f]*|[0-9]+)$/;

/** Whether `endpoint` (a URL, or a bare host with an optional port) names a local host. */
export function isLocalEndpoint(endpoint: unknown): boolean {
  if (
    typeof endpoint !== 'string' ||
    endpoint === '' ||
    UNSAFE_INPUT.test(endpoint)
  ) {
    return false;
  }
  const text = endpoint.includes('://') ? endpoint : `http://${endpoint}`;
  // Empty (`http:///v1`, `//host`) or percent-encoded, WHATWG parsing would find a host Python's parser does not.
  const authority = AUTHORITY.exec(text)?.[1];
  if (!authority || authority.includes('%')) return false;
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return false;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  let host = url.hostname.toLowerCase();
  if (host.startsWith('[') && host.endsWith(']')) host = host.slice(1, -1);
  if (host.endsWith('.')) host = host.slice(0, -1);
  if (host === '') return false;

  const address = addressBytes(host);
  if (address) return addressIsLocal(address);

  if (!HOST_NAME.test(host)) return false;
  const labels = host.split('.');
  if (labels.some((label) => label === '')) return false;
  if (NUMERIC_LABEL.test(labels[labels.length - 1] ?? '')) return false;
  if (labels.some((label) => METADATA_LABELS.includes(label))) return false;
  if (labels.length === 1) return true;
  return LOCAL_NAME_SUFFIXES.some((suffix) => host.endsWith(suffix));
}
