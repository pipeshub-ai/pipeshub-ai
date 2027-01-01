import { createHash } from 'crypto';
import { execFile } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { ignoreRule, type IgnoreTest } from './gitignore';

/**
 * Pushes a folder into the local server's code graph over `/api/v1/local-repos`
 * (`backend/python/app/api/routes/local_repos.py`, forwarded by Node).
 *
 * Algorithm: register -> manifest (complete) ->
 * upload what the server lacks in batches -> commit. The server never reads a
 * path from us; paths here are repo-relative.
 */

export interface RepoLimits {
  maxFiles: number;
  maxFileBytes: number;
  maxBatchFiles: number;
  maxBatchBytes: number;
  maxManifestEntries: number;
  maxTotalBytes?: number;
}

export interface RepoStatus {
  repoKey: string;
  name: string;
  state: 'empty' | 'syncing' | 'indexing' | 'ready' | 'failed' | 'deleting';
  files: number;
  indexing?: { total: number; completed: number; failed: number; skipped: number };
}

export class LocalRepoApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

/**
 * The person's words in a refusal. The connectors service answers `detail` as text or as `{reasonCode, message}`;
 * the Node API's own errors are `{error: {code, message}}`. Anything else has no words for a person.
 */
function refusalText(body: unknown): string {
  const { detail, error } = (body ?? {}) as { detail?: unknown; error?: unknown };
  for (const part of [detail, (detail as { message?: unknown } | null)?.message, (error as { message?: unknown } | null)?.message]) {
    if (typeof part === 'string' && part) return part;
  }
  return '';
}

export class LocalRepoClient {
  constructor(
    private readonly baseUrl: string,
    private readonly getToken: () => string | null,
    private readonly fetchFn: typeof fetch = fetch,
  ) {}

  register(repoKey: string, name: string) {
    return this.call<{ limits: RepoLimits } & RepoStatus>('PUT', `/${repoKey}`, { name });
  }
  manifest(repoKey: string, body: { files: ManifestEntry[]; complete: boolean; deleted?: string[] }) {
    return this.call<{ upload: string[]; deleted: string[]; unchanged: number; rejected: RejectedFile[] }>(
      'POST', `/${repoKey}/manifest`, body);
  }
  upload(repoKey: string, files: { path: string; sha256: string; content: string }[]) {
    return this.call<{ stored: string[]; rejected: RejectedFile[] }>('PUT', `/${repoKey}/files`, { files });
  }
  commit(repoKey: string) {
    return this.call<RepoStatus>('POST', `/${repoKey}/commit`);
  }
  status(repoKey: string) {
    return this.call<RepoStatus>('GET', `/${repoKey}`);
  }
  async list(): Promise<RepoStatus[]> {
    return (await this.call<{ repos: RepoStatus[] }>('GET', '')).repos;
  }
  remove(repoKey: string) {
    return this.call<{ state: string }>('DELETE', `/${repoKey}`);
  }

  private async call<T>(method: string, suffix: string, body?: unknown): Promise<T> {
    const token = this.getToken();
    if (!token) throw new LocalRepoApiError(401, 'Not signed in to the local server.');
    const res = await this.fetchFn(`${this.baseUrl}/api/v1/local-repos${suffix}`, {
      method,
      headers: {
        authorization: `Bearer ${token}`,
        ...(body === undefined ? {} : { 'content-type': 'application/json' }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!res.ok) {
      const detail = await res.json().then(refusalText, () => '');
      throw new LocalRepoApiError(res.status, detail || `${method} local-repos failed (${res.status})`);
    }
    return (await res.json()) as T;
  }
}

export interface RejectedFile {
  path: string;
  reason: string;
}

/** The server's own rules on what it indexes; any other refusal means a file that should be there is not. */
const NOT_INDEXED = new Set(['ignored', 'too_large']);

export interface ManifestEntry {
  path: string;
  sha256: string;
  size: number;
}

interface LoadedFile extends ManifestEntry {
  content: string;
}

const SKIP_DIRS = new Set(['.git', 'node_modules', 'dist', 'build', 'vendor', '.venv', '__pycache__', '.next', 'target']);
/** Never sent, whatever git or .gitignore say: likely secrets (as the CLI's `pipeshub index` skips them). */
const SECRET_FILE = /^(\.env(\..*)?|.*\.(pem|key|p12|pfx|jks|keystore)|id_(rsa|dsa|ecdsa|ed25519)(\..*)?|credentials(\..*)?|\.npmrc|\.pypirc|\.netrc)$/i;
/** This app's ceiling, whatever the server allows: a push is one manifest, and every file is held in memory. A missing or invalid server limit uses it. */
const LIMIT_CEILING = {
  maxFiles: 20000, maxFileBytes: 1024 * 1024, maxBatchFiles: 100, maxBatchBytes: 4 * 1024 * 1024,
  maxManifestEntries: 20000, maxTotalBytes: 512 * 1024 * 1024,
};
type Limits = typeof LIMIT_CEILING;

export function effectiveLimits(server: Partial<Record<keyof Limits, unknown>> | undefined): Limits {
  const out = { ...LIMIT_CEILING };
  for (const k of Object.keys(out) as (keyof Limits)[]) {
    const v = server?.[k];
    if (typeof v === 'number' && Number.isFinite(v) && v > 0) out[k] = Math.min(v, LIMIT_CEILING[k]);
  }
  return out;
}

export interface ListOptions {
  /** Path of git, or null when there is none; default: found on PATH or in the usual install folders. */
  git?: string | null;
}

/** git's path: a packaged app's PATH is minimal (no Homebrew), so the usual install folders are searched too. */
export function findGit(env: NodeJS.ProcessEnv = process.env): string | null {
  const dirs = [...(env.PATH ?? '').split(path.delimiter), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin'];
  for (const dir of dirs) {
    if (!dir) continue;
    const candidate = path.join(dir, process.platform === 'win32' ? 'git.exe' : 'git');
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return candidate;
    } catch {
      // next folder
    }
  }
  return null;
}

/** The folder or one above it holds .git: git's view of ignored files is then the only one to trust. */
function insideGitRepo(root: string): boolean {
  for (let dir = path.resolve(root); ; dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, '.git'))) return true;
    if (path.dirname(dir) === dir) return false;
  }
}

function runGit(git: string, root: string): Promise<string[]> {
  // The selected folder's own config must not run anything: no fsmonitor command, no hooks.
  const hooks = fs.mkdtempSync(path.join(os.tmpdir(), 'ph-nohooks-'));
  const args = ['-c', 'core.fsmonitor=', '-c', `core.hooksPath=${hooks}`, 'ls-files', '--cached', '--others', '--exclude-standard', '-z'];
  return new Promise<string[]>((resolve, reject) => {
    execFile(git, args, { cwd: root, maxBuffer: 256 * 1024 * 1024 }, (err, stdout, stderr) => {
      fs.rmSync(hooks, { recursive: true, force: true });
      if (err) reject(new LocalRepoApiError(422, `git could not list the files of ${root}: ${String(stderr || err.message).trim()}. Nothing was sent.`));
      else resolve(stdout.split('\0').filter(Boolean));
    });
  });
}

/** The rules of a folder's .gitignore. One that cannot be read stops the listing: its files would be sent as if none were ignored. */
async function readIgnoreRules(dir: string): Promise<IgnoreTest[]> {
  const file = path.join(dir, '.gitignore');
  let text: string;
  try {
    text = await fs.promises.readFile(file, 'utf8');
  } catch (e) {
    if (['ENOENT', 'EISDIR'].includes((e as NodeJS.ErrnoException).code ?? '')) return [];
    throw new LocalRepoApiError(422, `Could not read ${file}, which says what to leave out (${(e as NodeJS.ErrnoException).code}). Nothing was sent.`);
  }
  return text.replace(/^\uFEFF/, '').split('\n').map(ignoreRule).filter((rule): rule is IgnoreTest => rule !== null);
}

async function walkPlainFolder(root: string): Promise<string[]> {
  const out: string[] = [];
  const walk = async (dir: string, rules: { base: string; test: IgnoreTest }[]): Promise<void> => {
    const abs = path.join(root, dir);
    const here = [...rules, ...(await readIgnoreRules(abs)).map((test) => ({ base: dir, test }))];
    const ignored = (rel: string, isDir: boolean) =>
      here.some((r) => (r.base === '' || rel.startsWith(`${r.base}/`)) && r.test(r.base ? rel.slice(r.base.length + 1) : rel, isDir));
    for (const entry of await fs.promises.readdir(abs, { withFileTypes: true })) {
      const rel = dir ? `${dir}/${entry.name}` : entry.name;
      if (entry.isDirectory()) {
        if (!SKIP_DIRS.has(entry.name) && !ignored(rel, true)) await walk(rel, here);
      } else if (entry.isFile() && !ignored(rel, false)) out.push(rel);
    }
  };
  await walk('', []);
  return out;
}

/** Without the tracked files that are gone from the disk: git goes on listing those until the deletion is staged. */
async function onDisk(root: string, names: string[]): Promise<string[]> {
  const out: string[] = [];
  for (let i = 0; i < names.length; i += 256) {
    const part = names.slice(i, i + 256);
    const gone = await Promise.all(part.map((rel) => fs.promises.lstat(path.join(root, rel)).then(
      () => false,
      (e: NodeJS.ErrnoException) => e.code === 'ENOENT' || e.code === 'ENOTDIR', // anything else: loadFile reports it
    )));
    out.push(...part.filter((_, n) => !gone[n]));
  }
  // The folder itself went away (an unplugged disk, a removed subfolder): its files were not deleted one by one.
  const there = out.length === names.length || (await fs.promises.stat(root).then((s) => s.isDirectory(), () => false));
  if (!there || !insideGitRepo(root)) throw new LocalRepoApiError(409, `${root} is no longer there; nothing was changed. Try again.`);
  return out;
}

/**
 * Tracked plus untracked-not-ignored files of a git working copy. Inside a repository, git must answer: if it is missing or
 * fails for any reason, nothing is listed (a walk that ignores .gitignore would send ignored files such as .env). A folder
 * outside any repository is walked, following its .gitignore files. Likely secrets are dropped either way.
 */
export async function listRepoFiles(root: string, opts: ListOptions = {}): Promise<string[]> {
  const git = opts.git === undefined ? findGit() : opts.git;
  let names: string[];
  if (insideGitRepo(root)) {
    if (!git) throw new LocalRepoApiError(422, `${root} is a git repository, but git was not found. Install git, then add the folder again. Nothing was sent.`);
    names = await onDisk(root, await runGit(git, root));
  } else {
    names = await walkPlainFolder(root);
  }
  return names.filter((rel) => !SECRET_FILE.test(path.posix.basename(rel)));
}

/** Read failed (permission, locked, vanished): the sync stops rather than let the server count the file as deleted. */
class ReadFailed extends LocalRepoApiError {
  constructor(rel: string, cause: unknown) {
    super(409, `Could not read ${rel} (${(cause as NodeJS.ErrnoException)?.code ?? String(cause)}); nothing was changed. Try again.`);
  }
}

/** macOS: open() fails when any folder on the path is a link. Node has no name for the flag. */
const O_NOFOLLOW_ANY = 0x20000000;

/**
 * Opens a file by its resolved path, or returns null when what was opened lies outside the folder: somebody who can change
 * the folder may swap one above the file for a link after the path was resolved, so the check is made by or after the open.
 */
export async function openInside(realRoot: string, file: string): Promise<fs.promises.FileHandle | null> {
  const flags = fs.constants.O_RDONLY | (process.platform === 'darwin' ? O_NOFOLLOW_ANY : (fs.constants.O_NOFOLLOW ?? 0));
  const handle = await fs.promises.open(file, flags);
  if (process.platform === 'linux') {
    const opened = await fs.promises.readlink(`/proc/self/fd/${handle.fd}`).catch(() => '');
    if (!opened.startsWith(realRoot + path.sep)) {
      await handle.close();
      return null;
    }
  }
  return handle;
}

/** A text file within the size limit: a regular file inside the folder, not binary (NUL in the first 4 KiB), valid UTF-8. Null = not indexable. */
async function loadFile(root: string, realRoot: string, rel: string, maxBytes: number): Promise<LoadedFile | null> {
  const normalised = rel.normalize('NFC').split(path.sep).join('/');
  if (Buffer.byteLength(normalised) > 1024) return null;
  const abs = path.resolve(root, rel);
  if (!abs.startsWith(root + path.sep)) return null;
  let handle: fs.promises.FileHandle | null;
  try {
    // A folder above the file may be a symlink out of the folder; the file itself is opened without following one.
    const parent = await fs.promises.realpath(path.dirname(abs));
    if (parent !== realRoot && !parent.startsWith(realRoot + path.sep)) return null;
    handle = await openInside(realRoot, path.join(parent, path.basename(abs)));
    if (!handle) return null;
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === 'ELOOP') return null; // a symlink: not indexed
    throw new ReadFailed(normalised, e);
  }
  try {
    const st = await handle.stat();
    if (!st.isFile() || st.size > maxBytes) return null;
    const bytes = await handle.readFile();
    if (bytes.subarray(0, 4096).includes(0)) return null;
    let content: string;
    try {
      // ignoreBOM keeps a leading BOM: the server hashes what it is sent.
      content = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
    } catch {
      return null; // not UTF-8: not indexable
    }
    return { path: normalised, sha256: createHash('sha256').update(bytes).digest('hex'), size: bytes.length, content };
  } catch (e) {
    throw new ReadFailed(normalised, e);
  } finally {
    await handle.close();
  }
}

export interface IndexResult {
  status: RepoStatus;
  scanned: number;
  uploaded: number;
  skipped: number;
  /** Files the server refused though they are fit to index: it still has their old content, or none. */
  rejected: RejectedFile[];
}

export async function indexRepository(
  client: LocalRepoClient,
  root: string,
  repoKey: string,
  name: string,
  opts: ListOptions = {},
): Promise<IndexResult> {
  const registered = await client.register(repoKey, name);
  const limits = effectiveLimits(registered.limits);
  const absRoot = path.resolve(root);
  const realRoot = await fs.promises.realpath(absRoot);
  const names = await listRepoFiles(absRoot, opts);
  const maxFiles = Math.min(limits.maxFiles, limits.maxManifestEntries);
  const loaded: LoadedFile[] = [];
  let total = 0;
  for (const rel of names) {
    const f = await loadFile(absRoot, realRoot, rel, limits.maxFileBytes);
    if (!f) continue;
    loaded.push(f);
    total += f.size;
    // Checked while reading, so a huge folder is refused before it is held in memory.
    if (loaded.length > maxFiles) throw new LocalRepoApiError(413, `This folder has more than ${maxFiles} indexable files; the limit is ${maxFiles}.`);
    if (total > limits.maxTotalBytes) throw new LocalRepoApiError(413, `This folder's indexable files exceed ${limits.maxTotalBytes} bytes, the limit for one repository.`);
  }
  // Complete: every listed file was read (a read failure stopped above), so a path missing here really is gone.
  const plan = await client.manifest(repoKey, {
    files: loaded.map(({ path: p, sha256, size }) => ({ path: p, sha256, size })),
    complete: true,
  });
  const rejected = plan.rejected.filter((r) => !NOT_INDEXED.has(r.reason));
  const dropped = new Set(plan.rejected.map((r) => r.path));
  const byPath = new Map(loaded.map((f) => [f.path, f]));
  const toSend = plan.upload.filter((p) => byPath.has(p) && !dropped.has(p)).map((p) => byPath.get(p) as LoadedFile);

  let batch: LoadedFile[] = [];
  let batchBytes = 0;
  let uploaded = 0;
  const flush = async (): Promise<void> => {
    if (!batch.length) return;
    const res = await client.upload(repoKey, batch.map(({ path: p, sha256, content }) => ({ path: p, sha256, content })));
    uploaded += res.stored.length;
    rejected.push(...res.rejected);
    batch = [];
    batchBytes = 0;
  };
  for (const f of toSend) {
    if (batch.length >= limits.maxBatchFiles || batchBytes + f.size > limits.maxBatchBytes) await flush();
    batch.push(f);
    batchBytes += f.size;
  }
  await flush();
  const status = await client.commit(repoKey);
  return { status, scanned: names.length, uploaded, skipped: names.length - loaded.length, rejected };
}
