/** An in-memory key-value store with the janitor's operations; `failGet` makes reads of matching keys throw. */
export class FakeKv {
  readonly data = new Map<string, string>();
  failGet: RegExp | null = null;
  sets: Array<{ key: string; value: string }> = [];

  async get<T>(key: string): Promise<T | null> {
    if (this.failGet?.test(key)) throw new Error('store down');
    return (this.data.get(key) ?? null) as T | null;
  }

  async set<T>(key: string, value: T): Promise<void> {
    this.data.set(key, value as unknown as string);
    this.sets.push({ key, value: value as unknown as string });
  }

  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if ((this.data.get(key) ?? null) !== expected) return false;
    this.data.set(key, next as unknown as string);
    return true;
  }

  async listKeysInDirectory(directory: string): Promise<string[]> {
    return [...this.data.keys()].filter((k) => k.startsWith(directory));
  }

  json(key: string): Record<string, unknown> {
    return JSON.parse(this.data.get(key)!);
  }
}

export const silentLogger = () =>
  ({ info() {}, warn() {}, error() {}, debug() {} }) as never;
