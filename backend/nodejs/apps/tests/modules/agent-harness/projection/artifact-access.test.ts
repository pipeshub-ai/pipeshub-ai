import { expect } from 'chai';
import {
  ArtifactAccess,
  cardArtifactId,
  cardArtifactRef,
  markerArtifactRefs,
  messageArtifactIds,
  UNAVAILABLE_ARTIFACT_MARKER,
} from '../../../../src/modules/agent-harness/projection/artifact-access';

const marker = (name: string, recordId: string, url = `record:${recordId}`) =>
  `::artifact[${name}](${url}){text/csv|doc-${recordId}|${recordId}|SPREADSHEET|2}`;

describe('agent-harness projection: ArtifactAccess (SS0)', () => {
  const access = ArtifactAccess.showing(['art-open']);

  it('AN-1: a shown card is unchanged; a hidden or undecided one is a placeholder naming nothing', () => {
    const open = { artifactId: 'art-open', fileName: 'open.csv', recordId: 'art-open' };
    expect(access.card(open)).to.equal(open);
    expect(access.card({ artifactId: 'art-secret', fileName: 'secret.csv' })).to.deep.equal({ unavailable: true });
    expect(access.card({ recordId: 'art-open' })).to.deep.equal({ recordId: 'art-open' });
    expect(access.card({ fileName: 'no-id.csv' })).to.deep.equal({ unavailable: true });
    expect(access.card('junk')).to.deep.equal({ unavailable: true });
    expect(ArtifactAccess.hideAll().card(open)).to.deep.equal({ unavailable: true });
  });

  it('AN-2: hidden markers become the placeholder; markers without lineage are always hidden', () => {
    const text = [
      'Answer.',
      marker('open.csv', 'art-open'),
      marker('secret.csv', 'art-secret'),
      '::artifact[no-meta.csv](https://bucket.example/x.csv)',
      '::artifact[bare.csv]',
      '::artifact[no-url.csv]{text/csv|doc|art-open|SPREADSHEET|1}',
      '::artifact[old.csv](https://bucket.example/old.csv?sig=1){text/csv||||}',
      '::download_conversation_task[export.csv](https://bucket.example/export.csv?X-Amz-Signature=1)',
    ].join('\n');
    const out = access.text(text);
    expect(out.split('\n')).to.deep.equal([
      'Answer.',
      marker('open.csv', 'art-open'),
      UNAVAILABLE_ARTIFACT_MARKER,
      UNAVAILABLE_ARTIFACT_MARKER,
      UNAVAILABLE_ARTIFACT_MARKER,
      '::artifact[no-url.csv]{text/csv|doc|art-open|SPREADSHEET|1}',
      UNAVAILABLE_ARTIFACT_MARKER,
      UNAVAILABLE_ARTIFACT_MARKER,
    ]);
    for (const leak of ['secret.csv', 'art-secret', 'bucket.example', 'export.csv']) {
      expect(out, leak).to.not.include(leak);
    }
    expect(access.text('no markers here')).to.equal('no markers here');
  });

  it('a kept marker is not matched again by a shorter form', () => {
    const kept = marker('open.csv', 'art-open');
    expect(access.text(`${kept} and ${kept}`)).to.equal(`${kept} and ${kept}`);
  });

  it('messages: answer text, nested text parts and tool parts referencing a hidden artifact', () => {
    const messages = [
      { messageType: 'user_query', content: 'q' },
      {
        messageType: 'bot_response',
        content: marker('secret.csv', 'art-secret'),
        parts: [
          { type: 'tool_call', artifactId: 'art-secret-result', toolName: 'run_code' },
          { type: 'tool_call', artifactId: 'art-open' },
          { type: 'sub_agent', parts: [{ type: 'text', content: marker('secret.csv', 'art-secret') }] },
        ],
      },
    ];
    expect(messageArtifactIds(messages)).to.deep.equal(['art-secret', 'art-secret-result', 'art-open', 'art-secret']);
    const out = access.messages(messages);
    expect(out[0]).to.deep.equal(messages[0]);
    expect(JSON.stringify(out)).to.not.include('art-secret');
    expect(out[1]!.parts![1]).to.deep.equal({ type: 'tool_call', artifactId: 'art-open' });
    expect(out[1]!.content).to.equal(UNAVAILABLE_ARTIFACT_MARKER);
  });

  it('completion: the answer and its final parts', () => {
    const completion = { answer: marker('secret.csv', 'art-secret'), parts: [{ type: 'text', content: marker('open.csv', 'art-open') }] };
    expect(access.completion(completion)).to.deep.equal({
      answer: UNAVAILABLE_ARTIFACT_MARKER,
      parts: [{ type: 'text', content: marker('open.csv', 'art-open') }],
    });
  });

  describe('a file only some of whose versions are open', () => {
    const only = (...versions: number[]) => ArtifactAccess.of(new Map([['a1', versions]]));
    const card = (version?: number) => ({ artifactId: 'a1', fileName: 'lisbon.csv', ...(version !== undefined && { version }) });
    const cited = (version: number | '') => `::artifact[lisbon.csv](record:a1){text/csv|d1|a1|SPREADSHEET|${String(version)}}`;

    it('shows the open one, by its card and its marker, and hides the closed one', () => {
      expect(only(1).card(card(1))).to.deep.equal(card(1));
      expect(only(1).card(card(2))).to.deep.equal({ unavailable: true });
      expect(only(1).text(`${cited(1)} ${cited(2)}`)).to.equal(`${cited(1)} ${UNAVAILABLE_ARTIFACT_MARKER}`);
    });

    it('one without its version is hidden, unless every version is open', () => {
      expect(only(1, 2).card(card())).to.deep.equal({ unavailable: true });
      expect(only(1, 2).text(cited(''))).to.equal(UNAVAILABLE_ARTIFACT_MARKER);
      expect(ArtifactAccess.showing(['a1']).card(card())).to.deep.equal(card());
      expect(ArtifactAccess.showing(['a1']).text(cited(''))).to.equal(cited(''));
      expect(only(1, 2).messages([{ parts: [{ type: 'tool_call', artifactId: 'a1' }] }])).to.deep.equal([{ parts: [{ type: 'tool_call' }] }]);
    });

    it('a later one is shown without the name while the first is closed', () => {
      expect(only(2).card(card(2))).to.deep.equal({ ...card(2), fileName: 'Untitled file' });
      const text = only(2).text(`Here: ${cited(2)}`);
      expect(text).to.equal('Here: ::artifact[Untitled file](record:a1){text/csv|d1|a1|SPREADSHEET|2}');
    });

    it('the later decision of a file holds', () => {
      expect(ArtifactAccess.showing(['a1']).with(only(1)).shows('a1', 2)).to.equal(false);
      expect(ArtifactAccess.showing(['a1']).with(ArtifactAccess.hiding(['a1'])).shows('a1', 1)).to.equal(false);
    });
  });

  it('ids: from markers with meta, and from cards by artifactId then recordId', () => {
    expect(markerArtifactRefs(`${marker('a', 'a1')} ::artifact[b]{m|d|b1|t|1} ::artifact[c](x)`)).to.deep.equal([
      { artifactId: 'a1', version: 2 },
      { artifactId: 'b1', version: 1 },
    ]);
    expect(markerArtifactRefs(undefined)).to.deep.equal([]);
    expect(cardArtifactRef({ recordId: 'y', version: 3 })).to.deep.equal({ artifactId: 'y', version: 3 });
    expect(cardArtifactId({ artifactId: 'x', recordId: 'y' })).to.equal('x');
    expect(cardArtifactId({ recordId: 'y' })).to.equal('y');
    expect(cardArtifactId(null)).to.equal(undefined);
  });

  it('decisions made in batches add up', () => {
    const both = ArtifactAccess.showing(['a']).with(ArtifactAccess.showing(['b']));
    expect(both.shows('a') && both.shows('b')).to.equal(true);
    expect(both.shows('c')).to.equal(false);
    expect(both.shows(undefined)).to.equal(false);
  });
});
