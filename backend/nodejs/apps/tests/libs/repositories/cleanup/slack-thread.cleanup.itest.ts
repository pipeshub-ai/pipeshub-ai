/** Slack thread clean-up: the links to purged conversations go, in the organisation named only. */
import { expect } from 'chai';
import { contract, describeStores, uniq } from './stores';

describeStores('slack thread clean-up', (s) => {
  const { slack } = s.repos;
  const link = async () => {
    const [threadId, conversationId] = [uniq(), s.newId()];
    await slack.saveConversationId({ threadId, botId: 'b1', email: 'a@x.io', conversationId });
    return { threadId, conversationId };
  };

  contract(s, 'deleteByConversationIds removes the links of those conversations only', async () => {
    const org = await s.installOrg();
    const [gone, kept] = [await link(), await link()];
    expect(await slack.deleteByConversationIds(org, [gone.conversationId])).to.equal(1);
    expect(await slack.deleteByConversationIds(org, [gone.conversationId])).to.equal(0);
    expect(await slack.deleteByConversationIds(org, [])).to.equal(0);
    expect(await slack.getConversationId(gone.threadId, 'b1', 'a@x.io')).to.equal(null);
    expect(await slack.getConversationId(kept.threadId, 'b1', 'a@x.io')).to.equal(kept.conversationId);
  });

  contract(
    s,
    'deleteByConversationIds for another organisation removes nothing',
    async () => {
      await s.installOrg();
      const l = await link();
      expect(await slack.deleteByConversationIds(s.newId(), [l.conversationId])).to.equal(0);
      expect(await slack.getConversationId(l.threadId, 'b1', 'a@x.io')).to.equal(l.conversationId);
    },
  );
});
