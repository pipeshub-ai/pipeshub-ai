/** Mail log clean-up: entries written before the cutoff go, oldest first, a bounded batch at a time. Only this suite writes mail. */
import { expect } from 'chai';
import { contract, describeStores, uniq } from './stores';

describeStores('mail log clean-up', (s) => {
  const { mail } = s.repos;
  // a refused purge answers with its error, so it fails the comparison below like a wrong count does
  const purge = (org: string, opts: Parameters<typeof mail.purgeBatch>[1]) => mail.purgeBatch(org, opts).catch((e: unknown) => e);
  /** Three entries; the last one written is moved back to `agedTo`, so an unordered batch is told apart from an ordered one. */
  const seed = async (agedTo: Date) => {
    const org = await s.newOrg();
    const subject = `purge-${uniq()}`;
    for (let i = 0; i < 3; i++) await mail.record({ orgId: org, subject, from: 'a@x.io', to: ['b@x.io'], emailTemplateType: 't' });
    const ids = await s.raw.mailIds(subject);
    const aged = ids[ids.length - 1]!;
    await s.raw.setTime('mail', org, aged, 'createdAt', agedTo);
    return { org, subject, aged };
  };

  contract(s, 'purgeBatch removes entries written before the cutoff only, and counts the same in dry-run', async () => {
    const { org, subject, aged } = await seed(new Date(Date.now() - 3_600_000));
    const other = await seed(new Date(Date.now() - 3_600_000));
    const cutoff = new Date(Date.now() - 60_000);
    expect(await purge(org, { cutoff, limit: 10, dryRun: true })).to.deep.equal({ deleted: 1 });
    expect(await s.raw.mailIds(subject)).to.have.length(3);
    expect(await purge(org, { cutoff, limit: 10, dryRun: false })).to.deep.equal({ deleted: 1 });
    expect(await s.raw.mailIds(other.subject), 'another org keeps its old entry').to.have.length(3);
    const left = await s.raw.mailIds(subject);
    expect(left).to.have.length(2);
    expect(left).to.not.include(aged);
  });

  contract(
    s,
    'purgeBatch takes the oldest entries first',
    async () => {
      const { org, subject, aged } = await seed(new Date(Date.now() - 7_200_000));
      expect(await purge(org, { cutoff: new Date(Date.now() + 60_000), limit: 1, dryRun: false })).to.deep.equal({ deleted: 1 });
      expect(await s.raw.mailIds(subject), 'the oldest entry is the one removed').to.not.include(aged);
    },
  );
});
