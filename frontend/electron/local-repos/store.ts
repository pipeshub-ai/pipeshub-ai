import { randomBytes } from 'crypto';
import * as fs from 'fs';
import * as path from 'path';

export interface LocalRepoEntry {
  repoKey: string;
  name: string;
  rootPath: string;
}

/** The account the entry belongs to: the server keeps repositories per account, so each has its own key for a folder. */
interface StoredEntry extends LocalRepoEntry {
  owner: string;
}

/**
 * (account, rootPath) -> repoKey, kept in the app's user-data folder. The key must be
 * stable per working copy (same key = same repo on the server) and is kept out
 * of the user's tree so adding a repository never writes into it.
 *
 * The file is read for each call, so what is reported is what a restart will find, also after a write that failed.
 */
export class LocalRepoStore {
  constructor(private readonly file: string) {}

  list(owner: string): LocalRepoEntry[] {
    return this.read().filter((e) => e.owner === owner).map(({ repoKey, name, rootPath }) => ({ repoKey, name, rootPath }));
  }

  findByKey(owner: string, repoKey: string): LocalRepoEntry | undefined {
    return this.list(owner).find((e) => e.repoKey === repoKey);
  }

  /** The account's existing entry for the folder, or a new one with a fresh random key. */
  ensure(owner: string, rootPath: string): LocalRepoEntry {
    const resolved = path.resolve(rootPath);
    const found = this.list(owner).find((e) => e.rootPath === resolved);
    if (found) return found;
    const entry = { repoKey: randomBytes(16).toString('hex'), name: path.basename(resolved) || 'repository', rootPath: resolved };
    this.save([...this.read(), { ...entry, owner }]);
    return entry;
  }

  remove(owner: string, repoKey: string): void {
    this.save(this.read().filter((e) => e.owner !== owner || e.repoKey !== repoKey));
  }

  private save(entries: StoredEntry[]): void {
    fs.mkdirSync(path.dirname(this.file), { recursive: true });
    const tmp = `${this.file}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(entries, null, 2));
    fs.renameSync(tmp, this.file);
  }

  /** Only a missing file is an empty list: writing over one that could not be read would lose every key in it. */
  private read(): StoredEntry[] {
    let raw: unknown;
    try {
      raw = JSON.parse(fs.readFileSync(this.file, 'utf8'));
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
      throw new Error(`The list of repositories could not be read (${this.file}).`);
    }
    if (!Array.isArray(raw)) throw new Error(`The list of repositories could not be read (${this.file}).`);
    return raw.filter((e) => [e?.repoKey, e?.rootPath, e?.name, e?.owner].every((v) => typeof v === 'string'));
  }
}
