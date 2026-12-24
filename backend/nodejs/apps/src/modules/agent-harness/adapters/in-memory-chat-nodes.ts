import type { ChatNode, ChatNodes } from '../ports/chat-nodes';

/** `ChatNodes` in memory, for tests and a deployment without the connectors service. */
export class InMemoryChatNodes implements ChatNodes {
  readonly nodes = new Map<string, Map<string, ChatNode>>();

  idsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const ids = [...(this.nodes.get(orgId)?.keys() ?? [])].sort();
    return Promise.resolve(
      ids.filter((id) => after === null || id > after).slice(0, limit),
    );
  }

  sync(
    orgId: string,
    put: readonly ChatNode[],
    remove: readonly string[],
  ): Promise<void> {
    const org = this.nodes.get(orgId) ?? new Map<string, ChatNode>();
    for (const n of put) org.set(n.recordId, { ...n });
    for (const id of remove) org.delete(id);
    this.nodes.set(orgId, org);
    return Promise.resolve();
  }
}
