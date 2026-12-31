/** PostgreSQL implementation of the used-address repository (`DOC_STORE=postgres`). */
import { assertOrg, inUnit, newObjectId, type KernelTx } from '../pg-util';
import { kernelTx } from '../pg';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import type { Tx } from '../uow';
import { importUsedAddressDocs } from './pg-import';
import { byHash } from './types';
import type { UsedAddressRepository } from './types';

/** Inside a unit already open, so the row commits with the write that frees the address. */
export async function noteUsedAddresses(
  k: KernelTx,
  addresses: string[],
): Promise<void> {
  const hashes = [...byHash(k.orgId, addresses).keys()];
  if (hashes.length === 0) return;
  await k.query(
    `/* pipeshub:identity.used_address_note */ INSERT INTO identity.used_addresses (org_id, id, address_hash, created_at, updated_at)
      SELECT $1, a.id, a.hash, $4::timestamptz, $4::timestamptz FROM unnest($2::text[], $3::text[]) AS a(id, hash) ON CONFLICT (org_id, address_hash) DO NOTHING`,
    [k.orgId, hashes.map(() => newObjectId()), hashes, new Date()],
  );
}

export async function usedAddressesAmong(
  k: KernelTx,
  addresses: string[],
): Promise<string[]> {
  const wanted = byHash(k.orgId, addresses);
  if (wanted.size === 0) return [];
  const { rows } = await k.query<{ address_hash: string }>(
    '/* pipeshub:identity.used_address_among */ SELECT a.address_hash FROM identity.used_addresses a WHERE a.org_id = $1 AND a.address_hash = ANY($2::text[]) ORDER BY a.address_hash',
    [k.orgId, [...wanted.keys()]],
  );
  const used = new Set(rows.map((r) => r.address_hash));
  return [...wanted].filter(([h]) => used.has(h)).map(([, a]) => a);
}

export class PgUsedAddressRepository
  implements UsedAddressRepository, Importable
{
  /** The migration copy: see ./pg-import. */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importUsedAddressDocs(kernelTx(tx), collection, docs);
  }

  async note(orgId: string, addresses: string[], tx?: Tx): Promise<void> {
    await inUnit(tx, { write: true }, (k) => {
      assertOrg(k, orgId);
      return noteUsedAddresses(k, addresses);
    });
  }

  async usedAmong(
    orgId: string,
    addresses: string[],
    tx?: Tx,
  ): Promise<string[]> {
    return inUnit(tx, { write: false }, (k) => {
      assertOrg(k, orgId);
      return usedAddressesAmong(k, addresses);
    });
  }

  noteHolders(): Promise<void> {
    return Promise.resolve();
  }

  noteErased(): Promise<void> {
    return Promise.resolve();
  }
}
