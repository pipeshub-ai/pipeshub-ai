/** Upload clean-up: the page of documents filed under a prefix, inside a created-at window. */
import { expect } from 'chai';
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types';
import type { NewDocument } from '../../../../src/libs/repositories/document';
import { contract, describeStores } from './stores';

describeStores('document clean-up', (s) => {
  const { documents } = s.repos;
  const mk = (orgId: string, documentPath: string): NewDocument => ({
    orgId,
    initiatorUserId: null,
    documentName: `doc-${s.newId()}`,
    documentPath,
    isVersionedFile: false,
    storageVendor: StorageVendor.Local,
    extension: '.txt',
  });

  contract(s, 'pageUnderPrefix returns the rows under the prefix created inside the window, every page', async () => {
    const org = s.newId();
    const prefix = `${org}/PipesHub/uploads/`;
    const now = Date.now();
    const inside = [await documents.create(mk(org, `${prefix}a`)), await documents.create(mk(org, `${prefix}Zeta/b`))];
    const old = await documents.create(mk(org, `${prefix}c`));
    const young = await documents.create(mk(org, `${prefix}d`));
    await s.raw.setTime('document', org, old._id, 'createdAt', new Date(now - 7_200_000));
    await s.raw.setTime('document', org, young._id, 'createdAt', new Date(now + 7_200_000));
    // neighbours of the prefix and another organisation's row under the same path
    await documents.create(mk(org, `${org}/PipesHub/uploads-x`));
    await documents.create(mk(org, `${org}/PipesHub/uploadsa/x`));
    await documents.create(mk(s.newId(), `${prefix}a`));
    const seen: string[] = [];
    let after: { documentPath: string; _id: string } | undefined;
    for (let pages = 0; pages < 20; pages++) {
      const page = await documents.pageUnderPrefix(org, prefix, after, 2, now - 3_600_000, now + 3_600_000);
      seen.push(...page.items.map((i) => i._id));
      if (!page.next) break;
      after = page.next;
    }
    expect(seen.sort()).to.deep.equal(inside.map((d) => d._id).sort());
  });
});
