import 'reflect-metadata';
import { expect } from 'chai';
import {
  rewriteCitationsForSlack,
  stripFragmentDirective,
} from '../../../src/integrations/slack-bot/src/utils/citations';
import { citationSourceBlocks } from '../../../src/integrations/slack-bot/src/utils/finished-answer';
import { markdownToSlackMrkdwn } from '../../../src/integrations/slack-bot/src/utils/md_to_mrkdwn';

describe('slack-bot citations: stripFragmentDirective', () => {
  it('returns urls without a directive unchanged', () => {
    expect(stripFragmentDirective('https://example.com/page')).to.equal('https://example.com/page');
    expect(stripFragmentDirective('https://example.com/page#section')).to.equal(
      'https://example.com/page#section',
    );
  });

  it('removes a bare directive and the dangling hash', () => {
    expect(stripFragmentDirective('https://example.com/page#:~:text=hello%20world,end')).to.equal(
      'https://example.com/page',
    );
  });

  it('keeps an anchor that precedes the directive', () => {
    expect(stripFragmentDirective('https://example.com/page#section:~:text=hello')).to.equal(
      'https://example.com/page#section',
    );
    expect(
      stripFragmentDirective('https://mail.google.com/mail?authuser=a@b.com#all/m1:~:text=Junior%20Process'),
    ).to.equal('https://mail.google.com/mail?authuser=a@b.com#all/m1');
  });

  it('drops everything after the first delimiter, including extra directives', () => {
    expect(stripFragmentDirective('https://example.com/p#a:~:text=x&text=y')).to.equal(
      'https://example.com/p#a',
    );
  });

  it('leaves the delimiter alone in a path or query', () => {
    expect(stripFragmentDirective('https://example.com/search?q=a:~:b')).to.equal(
      'https://example.com/search?q=a:~:b',
    );
    expect(stripFragmentDirective('https://example.com/search?q=a:~:b#:~:text=hello')).to.equal(
      'https://example.com/search?q=a:~:b',
    );
  });

  it('handles percent-encoded hyphens and commas in the directive', () => {
    expect(stripFragmentDirective('https://example.com/p#:~:text=e%2Dmail,Q3%2C%20done')).to.equal(
      'https://example.com/p',
    );
  });
});

describe('slack-bot citations: rewriteCitationsForSlack', () => {
  const wiki = 'https://en.wikipedia.org/wiki/Python_(programming_language)#:~:text=Python%202.0%20was%20released';
  const webCitation = { citationData: { chunkIndex: 1, metadata: { webUrl: wiki, connector: 'WEB' } } };
  const fileCitation = {
    citationData: { chunkIndex: 2, metadata: { recordId: 'abc-123', recordType: 'FILE', connector: 'CONFLUENCE' } },
  };

  it('replaces a citation whose URL has parentheses without leaving its tail in the text', () => {
    const out = rewriteCitationsForSlack(`Python 3.0 shipped in 2008 [1](${wiki}).`, [webCitation], 'https://app.test');
    expect(out).to.equal(`Python 3.0 shipped in 2008 [1](${wiki.replace(/\(/g, '%28').replace(/\)/g, '%29')}).`);
  });

  it('keeps the whole URL in the Slack link once converted to mrkdwn', () => {
    const md = rewriteCitationsForSlack(`Python 3.0 shipped in 2008 [1](${wiki}).`, [webCitation], 'https://app.test');
    const mrkdwn = markdownToSlackMrkdwn(md);
    const encoded = wiki.replace(/\(/g, '%28').replace(/\)/g, '%29');
    expect(mrkdwn).to.equal(`Python 3.0 shipped in 2008 <${encoded}|1>.`);
  });

  it('still maps a connector record citation to its record page', () => {
    const out = rewriteCitationsForSlack('Q3 grew [2](/record/abc-123/preview#blockIndex=4).', [fileCitation], 'https://app.test');
    expect(out).to.equal('Q3 grew [1](https://app.test/record/abc-123).');
  });

  // MEM-V2-CIT-1a: stores accept the verification fields and the `chat` kind before anything writes them; the bot
  // learns the chat kind in CIT-6. Until then a citation carrying them links exactly as one without.
  it('links a citation with the verification fields or an unknown source kind as it links one without', () => {
    const answer = 'Q3 grew [2](/record/abc-123/preview#blockIndex=4) and [1](' + wiki + ').';
    const plain = rewriteCitationsForSlack(answer, [webCitation, fileCitation], 'https://app.test');
    const extra = {
      sourceKind: 'something-new', externalRevisionId: 'etag-7', blockId: 'blk-1', span: { start: 4, end: 16 },
      quote: { exact: 'grew', prefix: 'Q3 ', suffix: '.' }, blockHash: 'sha256-aa', quoteHash: 'sha256-bb',
      fetchedAt: '2026-12-15T10:00:00.000Z', futureField: { nested: true },
    };
    const withExtra = [webCitation, fileCitation].map((c) => ({
      citationData: { ...c.citationData, metadata: { ...c.citationData.metadata, ...extra } },
    }));
    expect(rewriteCitationsForSlack(answer, withExtra, 'https://app.test')).to.equal(plain);
  });

  it('shows a text-free chat citation without a link until CIT-6, never as a record page', () => {
    for (const sourceKind of ['chat', ' Chat ']) {
      const chat = {
        citationData: { chunkIndex: 2, metadata: { recordId: 'chat-1', recordType: 'FILE', connector: 'CHAT', sourceKind } },
      };
      const out = rewriteCitationsForSlack('Q3 grew [2](/record/chat-1/preview).', [chat], 'https://app.test');
      expect(out).to.equal('Q3 grew .');
      expect(out).to.not.include('/record/');
    }
  });

  it('lists no chat citation under Sources, and a chat citation hides no record citation with its recordId', () => {
    for (const sourceKind of ['chat', ' Chat ']) {
      const chat = {
        citationId: 'c1',
        citationData: { chunkIndex: 1, metadata: { recordId: 'r1', recordType: 'FILE', sourceKind } },
      };
      const record = {
        citationId: 'c2',
        citationData: { chunkIndex: 2, metadata: { recordId: 'r1', recordName: 'Launch plan', webUrl: 'https://drive.test/plan' } },
      };
      expect(citationSourceBlocks([chat] as never)).to.deep.equal([]);
      const sources = JSON.stringify(citationSourceBlocks([chat, record] as never));
      expect(sources).to.include('https://drive.test/plan').and.include('Launch plan');
      expect(sources).to.not.include('/record/r1');
    }
  });

  it('reads a stored kind that is no string as an ordinary citation, in the answer and under Sources', () => {
    for (const sourceKind of [42, null, { kind: 'chat' }, ['chat']]) {
      const record = {
        citationId: 'c1',
        citationData: { chunkIndex: 1, metadata: { recordId: 'r1', recordName: 'Launch plan', webUrl: 'https://drive.test/plan', sourceKind } },
      };
      expect(rewriteCitationsForSlack('Q3 grew [1](/record/r1).', [record] as never, 'https://app.test')).to.include('https://drive.test/plan');
      expect(JSON.stringify(citationSourceBlocks([record] as never))).to.include('https://drive.test/plan');
    }
  });
});
