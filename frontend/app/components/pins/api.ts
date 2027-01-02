import { apiClient } from '@/lib/api';

export type PinKind = 'dashboard' | 'artifact';

/** Something the person pinned and can open now. The server decides that each time; nothing says what it left out. */
export interface PinnedItem {
  kind: PinKind;
  id: string;
  title: string;
  /** Of a file. */
  artifactType?: string;
  mimeType?: string;
  pinnedAt: string;
}

export interface PinnedItems {
  items: PinnedItem[];
  /** Something could not be read, so an item may be missing. */
  incomplete: boolean;
}

const BASE_URL = '/api/v1/pins';
const addressOf = (kind: PinKind, id: string) => `${BASE_URL}/${kind}/${encodeURIComponent(id)}`;

export const PinsApi = {
  /** Nobody asked for it by hand, so a failure is no toast. */
  async list(): Promise<PinnedItems> {
    const { data } = await apiClient.get<PinnedItems>(BASE_URL, { suppressErrorToast: true });
    return data;
  },

  async pin(kind: PinKind, id: string): Promise<PinnedItem> {
    const { data } = await apiClient.put<PinnedItem>(addressOf(kind, id));
    return data;
  },

  async unpin(kind: PinKind, id: string): Promise<void> {
    await apiClient.delete(addressOf(kind, id));
  },
};
