import * as fs from 'fs';
import * as path from 'path';

/** A folder the server's connector settings want this computer to sync. */
export interface RootRequest {
  connectorId: string;
  connectorName?: string;
  /** Absolute, links resolved. */
  rootPath: string;
  apiBaseUrl?: string;
}

/**
 * The folders the person at this computer said yes to. The path of a sync folder is kept on the server, so whoever
 * controls the web account or the server could name another one, such as the home folder; nothing is mounted for a
 * connector until its folder was chosen in the native picker, or confirmed in a native dialog, here.
 */
export class ApprovedRoots {
  /** Chosen in the picker since the app started; taken by the first connector that asks for it. */
  private readonly picked = new Set<string>();
  /** Answered no since the app started: not asked again at every page, only after the folder is picked. */
  private readonly refused = new Set<string>();
  private readonly asking = new Map<string, Promise<boolean>>();

  constructor(
    private readonly file: string,
    private readonly ask: (request: RootRequest) => Promise<boolean>,
  ) {}

  /** The person chose this folder in the native picker. `rootPath` as the connector will name it, links resolved. */
  pick(rootPath: string): void {
    this.picked.add(rootPath);
  }

  /** Whether the person already said yes to this folder for this connector. Never asks. */
  has(request: RootRequest): boolean {
    return this.read()[keyOf(request)] === request.rootPath;
  }

  /** Whether this connector may sync this folder; asks the person when nobody said so yet. */
  async allow(request: RootRequest): Promise<boolean> {
    const { rootPath } = request;
    const key = keyOf(request);
    if (this.has(request)) return true;
    const question = `${key}|${rootPath}`;
    if (this.picked.delete(rootPath)) {
      this.refused.delete(question);
      this.keep(key, rootPath);
      return true;
    }
    if (this.refused.has(question)) return false;
    // Two parts of the page may start the same connector at once: one dialog.
    const open = this.asking.get(question);
    if (open) return open;
    const answer = this.ask(request)
      .then((yes) => {
        if (yes) this.keep(key, rootPath);
        else this.refused.add(question);
        return yes;
      })
      .finally(() => this.asking.delete(question));
    this.asking.set(question, answer);
    return answer;
  }

  private read(): Record<string, string> {
    try {
      const kept: unknown = JSON.parse(fs.readFileSync(this.file, 'utf8'));
      return kept !== null && typeof kept === 'object' ? (kept as Record<string, string>) : {};
    } catch {
      return {}; // none yet, or damaged: the person is asked again
    }
  }

  private keep(key: string, rootPath: string): void {
    fs.mkdirSync(path.dirname(this.file), { recursive: true });
    const next = `${this.file}.new`;
    fs.writeFileSync(next, JSON.stringify({ ...this.read(), [key]: rootPath }, null, 1), { mode: 0o600 });
    fs.renameSync(next, this.file);
  }
}

function keyOf(request: RootRequest): string {
  return `${serverOf(request.apiBaseUrl)}|${request.connectorId}`;
}

function serverOf(apiBaseUrl: string | undefined): string {
  try {
    return new URL(String(apiBaseUrl)).origin;
  } catch {
    return '';
  }
}
