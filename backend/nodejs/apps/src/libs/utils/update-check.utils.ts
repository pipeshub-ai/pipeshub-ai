import axios from 'axios';

/** The latest published release of the public repository; drafts and pre-releases are never returned. */
export const LATEST_RELEASE_URL =
  'https://api.github.com/repos/pipeshub-ai/pipeshub-ai/releases/latest';
const RELEASE_PAGE_PREFIX =
  'https://github.com/pipeshub-ai/pipeshub-ai/releases/';
const FRESH_MS = 24 * 60 * 60 * 1000;
const RETRY_MS = 60 * 60 * 1000;
const TIMEOUT_MS = 10_000;
const OFF_VALUES = new Set(['off', 'false', '0', 'no', 'disabled']);

export interface Release {
  version: string;
  name: string;
  url: string;
  publishedAt: string | null;
}

export interface UpdateStatus {
  enabled: boolean;
  current: string | null;
  latest: Release | null;
  updateAvailable: boolean;
  checkedAt: string | null;
  /** The `--version` this Docker Compose install upgrades with: slim installs pull the `-slim` tag. */
  upgradeTag: string | null;
}

export type FetchLatest = () => Promise<unknown>;

/** On unless UPDATE_CHECK says off: an air-gapped install turns it off, and nothing is sent then. */
export function updateCheckEnabled(
  env: NodeJS.ProcessEnv = process.env,
): boolean {
  return !OFF_VALUES.has((env.UPDATE_CHECK ?? '').trim().toLowerCase());
}

/** Compose passes its IMAGE_TAG in; a slim install (`slim`, `1.3.0-slim`) stays slim. */
export function upgradeTag(
  version: string,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const tag = (env.PIPESHUB_COMPOSE_IMAGE_TAG ?? '').trim();
  return tag === 'slim' || tag.endsWith('-slim') ? `${version}-slim` : version;
}

type Parsed = { core: [number, number, number]; pre: boolean };

export function parseVersion(raw: string | null | undefined): Parsed | null {
  const m = /^v?(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$/.exec(
    (raw ?? '').trim(),
  );
  if (!m) return null;
  return {
    core: [Number(m[1]), Number(m[2]), Number(m[3])],
    pre: m[4] !== undefined,
  };
}

/** Whether `latest` is a later release than `current`; false when either is not a version (a local build, `dev`). */
export function isNewer(latest: string, current: string | null): boolean {
  const a = parseVersion(latest);
  const b = parseVersion(current);
  if (!a || !b) return false;
  const [aMajor, aMinor, aPatch] = a.core;
  const [bMajor, bMinor, bPatch] = b.core;
  if (aMajor !== bMajor) return aMajor > bMajor;
  if (aMinor !== bMinor) return aMinor > bMinor;
  if (aPatch !== bPatch) return aPatch > bPatch;
  // 1.4.0 is later than its own release candidate 1.4.0-rc.N.
  return b.pre && !a.pre;
}

// GitHub's answer crosses a trust boundary: keep only a well-formed version, and link to it on this repository's releases.
export function parseRelease(body: unknown): Release | null {
  if (body === null || typeof body !== 'object') return null;
  const r = body as Record<string, unknown>;
  if (r.draft === true || r.prerelease === true) return null;
  const tag = typeof r.tag_name === 'string' ? r.tag_name.trim() : '';
  const parsed = parseVersion(tag);
  if (!parsed || parsed.pre) return null;
  // Built from the checked tag, never taken from html_url, so it can't point anywhere else.
  const url = `${RELEASE_PAGE_PREFIX}tag/${encodeURIComponent(tag)}`;
  const version = tag.replace(/^v/, '');
  const name =
    typeof r.name === 'string' && r.name.trim() !== ''
      ? r.name.trim().slice(0, 200)
      : version;
  const publishedAt =
    typeof r.published_at === 'string' &&
    !Number.isNaN(Date.parse(r.published_at))
      ? r.published_at
      : null;
  return { version, name, url, publishedAt };
}

const fetchFromGitHub: FetchLatest = async () => {
  const res = await axios.get<unknown>(LATEST_RELEASE_URL, {
    timeout: TIMEOUT_MS,
    // GitHub refuses requests without a User-Agent. Nothing about the install is sent.
    headers: {
      Accept: 'application/vnd.github+json',
      'User-Agent': 'pipeshub-update-check',
    },
    maxRedirects: 0,
  });
  return res.data;
};

/**
 * Asks GitHub for the latest release at most once a day (once an hour after a failure), only when an admin asks,
 * and keeps the last answer through failures.
 */
export class UpdateChecker {
  private latest: Release | null = null;
  private checkedAt: number | null = null;
  private nextAttempt = 0;
  private inflight: Promise<void> | null = null;

  constructor(
    private readonly fetchLatest: FetchLatest = fetchFromGitHub,
    private readonly now: () => number = Date.now,
    private readonly env: NodeJS.ProcessEnv = process.env,
  ) {}

  async status(current: string | null): Promise<UpdateStatus> {
    if (!updateCheckEnabled(this.env)) {
      return {
        enabled: false,
        current,
        latest: null,
        updateAvailable: false,
        checkedAt: null,
        upgradeTag: null,
      };
    }
    // Awaited, so a stale answer is never served; failures retry at most hourly, so this waits rarely.
    if (this.now() >= this.nextAttempt) await this.refresh();
    return {
      enabled: true,
      current,
      latest: this.latest,
      updateAvailable:
        this.latest !== null && isNewer(this.latest.version, current),
      checkedAt:
        this.checkedAt === null ? null : new Date(this.checkedAt).toISOString(),
      upgradeTag:
        this.latest === null ? null : upgradeTag(this.latest.version, this.env),
    };
  }

  private refresh(): Promise<void> {
    this.inflight ??= (async () => {
      try {
        const release = parseRelease(await this.fetchLatest());
        if (release) {
          this.latest = release;
          this.checkedAt = this.now();
          this.nextAttempt = this.now() + FRESH_MS;
          return;
        }
      } catch {
        // Offline, rate-limited or blocked: keep the last answer and try again later.
      }
      this.nextAttempt = this.now() + RETRY_MS;
    })().finally(() => {
      this.inflight = null;
    });
    return this.inflight;
  }
}

export const updateChecker = new UpdateChecker();
