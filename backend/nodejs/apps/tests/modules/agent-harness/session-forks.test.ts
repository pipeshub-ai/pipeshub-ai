import { THREAD_LINES_OPEN } from '../../../src/libs/utils/thread-text';
import { asOfItsOwner } from '../../../src/libs/repositories/conversation/chat-files';
import { expect } from 'chai';
import { PART_AUTHOR_FIELD, registrationOf } from '../../../src/modules/agent-harness/domain/memory-parts';
import { sourceMessage } from '../../../src/libs/repositories/agent-harness/session-forks/mongo';
import { randomUUID } from 'crypto';
import { Types } from 'mongoose';
import { InMemoryJournalStore } from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import {
  InMemoryForkTx,
  InMemorySessionForkStore,
} from '../../../src/modules/agent-harness/adapters/in-memory-session-forks';
import { InMemoryWorkspaceObjects } from '../../../src/modules/agent-harness/adapters/in-memory-workspace-objects';
import {
  InMemoryWorkspaceKeyStore,
  InMemoryWorkspaceRepository,
  InMemoryWorkspaceWriterStore,
} from '../../../src/modules/agent-harness/adapters/in-memory-workspace-store';
import { SessionParticipantJournal } from '../../../src/modules/agent-harness/application/session-participant-journal';
import { SessionWorkspaceKeys } from '../../../src/modules/agent-harness/application/session-workspace-keys';
import { WorkspaceService } from '../../../src/modules/agent-harness/application/workspace-service';
import { FOREIGN_TURN_STUB } from '../../../src/modules/agent-harness/domain/session-audience';
import {
  foreignEarlier,
  forkTranscript,
  ForkSourceMessage,
} from '../../../src/modules/agent-harness/domain/session-forks';
import { validatingPreparer } from '../../../src/modules/agent-harness/ports/journal-store';
import {
  markerArtifactRefs,
  rewriteArtifactMarkers,
  UNAVAILABLE_ARTIFACT_MARKER,
} from '../../../src/modules/agent-harness/projection/artifact-access';
import { testCipher } from './support/data-protection';
import {
  describeSessionForkContract,
  ForkBackend,
  StoredMessage,
} from './support/session-fork-contract';

const message = (messageType: string, senderId: string | null, content: string): ForkSourceMessage => ({
  messageType,
  senderId,
  content,
  citations: [],
  fields: { confidence: 'High' },
});

describe('SS3 fork transcript (FK-1) and artifact markers (FK-2)', () => {
  const OWNER = 'owner';
  const BOB = 'bob';

  it('FK-1: own questions and answers kept; each run of someone else\'s turns is one stub pair; other types dropped', () => {
    const projected = forkTranscript(
      [
        message('user_query', null, 'owner q1'),
        message('bot_response', null, 'owner a1'),
        message('tool_call', BOB, 'bob tool'),
        message('user_query', BOB, 'bob q2'),
        message('bot_response', BOB, 'bob a2'),
        message('error', BOB, 'bob error'),
        message('user_query', null, 'owner q3'),
        message('bot_response', null, 'owner a3'),
        message('user_query', 'carol', 'carol q4'),
        message('bot_response', 'carol', 'carol a4'),
      ],
      BOB,
      OWNER,
    );
    expect(projected.map((m) => [m.messageType, m.content, m.foreignTurn])).to.deep.equal([
      ['user_query', FOREIGN_TURN_STUB, true],
      ['bot_response', FOREIGN_TURN_STUB, true],
      ['user_query', 'bob q2', false],
      ['bot_response', 'bob a2', false],
      ['user_query', FOREIGN_TURN_STUB, true],
      ['bot_response', FOREIGN_TURN_STUB, true],
    ]);
    expect(projected[3]!.fields).to.deep.equal({ confidence: 'High', metadata: { [PART_AUTHOR_FIELD]: BOB } });
    expect(projected[0]!.fields).to.deep.equal({});
  });

  it('what stands in for a turn says when a question or an added message of it came with what a thread says', () => {
    const marked = (m: ForkSourceMessage): ForkSourceMessage => ({ ...m, fields: { ...m.fields, carriedThread: true } });
    const projected = forkTranscript(
      [
        marked(message('user_query', BOB, 'bob q1')),
        message('bot_response', BOB, 'bob a1'),
        message('user_query', 'carol', 'carol q2'),
        marked(message('bot_response', 'carol', 'carol a2')),
        message('user_query', BOB, 'bob q3'),
        message('bot_response', BOB, 'bob a3'),
        message('user_query', 'carol', 'carol q4'),
        message('bot_response', 'carol', 'carol a4'),
      ],
      BOB,
      OWNER,
    );
    expect(projected.map((m) => m.fields.carriedThread ?? null)).to.deep.equal([true, null, true, null, null, null, null, null]);
    const added = { type: 'user_input', content: `${THREAD_LINES_OPEN}\nBot: 25 days.` };
    expect(sourceMessage({ messageType: 'bot_response', content: 'a', parts: [added] }, []).fields.carriedThread).to.equal(true);
    expect(sourceMessage({ messageType: 'user_query', content: 'q', carriedThread: true }, []).fields.carriedThread).to.equal(true);
    expect(sourceMessage({ messageType: 'bot_response', content: 'a' }, []).fields).to.not.have.property('carriedThread');
  });

  it('a stub pair stands at the times of the turns it hides, so a transcript read in time order keeps its order', () => {
    const at = (m: ForkSourceMessage, createdAt: number): ForkSourceMessage => ({ ...m, fields: { ...m.fields, createdAt } });
    const projected = forkTranscript(
      [
        at(message('user_query', BOB, 'bob q1'), 1000),
        at(message('bot_response', BOB, 'bob a1'), 1100),
        at(message('user_query', null, 'owner q2'), 2000),
        at(message('bot_response', null, 'owner a2'), 2100),
        at(message('user_query', 'carol', 'carol q3'), 2500),
        at(message('bot_response', 'carol', 'carol a3'), 2600),
        at(message('user_query', BOB, 'bob q4'), 3000),
        at(message('bot_response', BOB, 'bob a4'), 3100),
      ],
      BOB,
      OWNER,
    );
    const times = projected.map((m) => m.fields.createdAt);
    expect(times).to.deep.equal([1000, 1100, 2000, 2600, 3000, 3100]);
    expect([...projected].sort((a, b) => a.fields.createdAt! - b.fields.createdAt!)).to.deep.equal(projected);
  });

  it('FK-1: a message without a sender is the owner\'s', () => {
    const asOwner = forkTranscript([message('user_query', null, 'mine'), message('bot_response', null, 'mine too')], OWNER, OWNER);
    expect(asOwner.map((m) => m.foreignTurn)).to.deep.equal([false, false]);
    const asBob = forkTranscript([message('user_query', null, 'theirs')], BOB, OWNER);
    expect(asBob.map((m) => m.content)).to.deep.equal([FOREIGN_TURN_STUB, FOREIGN_TURN_STUB]);
  });

  it("what another person's run read counts for the forker, whoever it read as; their own copy keeps it as stored", () => {
    const sourcesRead = { recordIds: ['rec-1'], complete: true, asAgent: true };
    const answered = (senderId: string | null): ForkSourceMessage[] => [
      message('user_query', senderId, 'q'),
      { ...message('bot_response', senderId, 'a'), fields: { sourcesRead } },
    ];
    const read = (senderId: string | null) => forkTranscript(answered(senderId), BOB, OWNER, new Set(['1']), undefined, 'agent-1')[1]!.fields.sourcesRead;
    expect(read(null)).to.deep.equal({ recordIds: ['rec-1'], complete: true });
    expect(read(BOB)).to.deep.equal(sourcesRead);
  });

  it('an own answer given the text of older ones says so in a copy only while the copy holds every answer before it', () => {
    const older = { recordIds: ['rec-1'], readCut: true, olderText: true, complete: true } as const;
    const alone = { recordIds: ['rec-1'], readCut: true, complete: true };
    const given = (first: ForkSourceMessage, passing: string[] = []): unknown =>
      forkTranscript(
        [message('user_query', first.senderId, 'q1'), first, message('user_query', BOB, 'q2'), { ...message('bot_response', BOB, 'a2'), fields: { sourcesGiven: { ...older, recordIds: ['rec-1'] } } }],
        BOB,
        OWNER,
        new Set(passing),
      ).at(-1)?.fields.sourcesGiven;
    expect(given(message('bot_response', BOB, 'a1')), 'his own').to.deep.equal(older);
    expect(given(message('bot_response', OWNER, 'a1'), ['1']), "another person's, copied").to.deep.equal(older);
    expect(given(message('bot_response', OWNER, 'a1')), "another person's, left out").to.deep.equal(alone);
    // As it is stored once a deleted source emptied it.
    const emptied = sourceMessage({ messageType: 'bot_response', senderId: BOB, content: '', sourceRemoved: true }, undefined);
    expect(given(emptied), 'his own, emptied').to.deep.equal(alone);
  });

  it("a copy of another person's answer names the service agent its run read as, with what it read; the forker's own copy is as stored", () => {
    const D = 'rec-of-the-agent';
    const E = 'rec-of-another-agent';
    const fields = {
      sourcesRead: { recordIds: [D], complete: true, asAgent: true },
      sourcesGiven: { recordIds: [], read: [E], asAgents: [{ agentKey: 'agent-2', recordIds: [E] }], complete: true },
    };
    const source = (senderId: string | null): ForkSourceMessage[] => [message('user_query', senderId, 'q'), { ...message('bot_response', senderId, 'a'), fields }];
    const copied = (senderId: string | null, agentKey: string | null) => forkTranscript(source(senderId), BOB, OWNER, new Set(['1']), undefined, agentKey)[1]!.fields;
    const theirs = copied(null, 'agent-1');
    expect(theirs.sourcesRead, 'judged as the answer of its new owner').to.deep.equal({ recordIds: [D], complete: true });
    expect(theirs.sourcesGiven).to.deep.equal({
      recordIds: [E],
      complete: true,
      asAgents: [{ agentKey: 'agent-1', recordIds: [D] }, { agentKey: 'agent-2', recordIds: [E] }],
    });
    expect(copied(null, null).sourcesRead, 'no agent to ask about: the mark stays, and the copy is closed').to.deep.equal(fields.sourcesRead);
    expect(copied(BOB, 'agent-1')).to.deep.include(fields);
  });

  it("a copy of another person's answer read as a service agent, with no word of what it was given, stays unconfirmed", () => {
    const sourcesRead = { recordIds: ['rec-1'], complete: true, asAgent: true };
    const source = [message('user_query', null, 'q'), { ...message('bot_response', null, 'a'), fields: { sourcesRead } }];
    const copy = forkTranscript(source, BOB, OWNER, new Set(['1']), undefined, 'agent-1')[1]!.fields;
    expect(copy.sourcesRead).to.deep.equal({ recordIds: ['rec-1'], complete: true });
    expect(copy.sourcesGiven).to.deep.equal({ recordIds: [], complete: false, asAgents: [{ agentKey: 'agent-1', recordIds: ['rec-1'] }] });
  });

  it("another person's question is copied without what it quotes; the forker's own keeps it", () => {
    const quoting = 'Quoted excerpt:\n"""\na\n"""\n\nCANARY\n"""\n\nIs this right?';
    const turn = [message('user_query', null, quoting), message('bot_response', null, 'Yes.')];
    expect(forkTranscript(turn, BOB, OWNER, new Set(['1'])).map((m) => m.content)).to.deep.equal(['Is this right?', 'Yes.']);
    expect(forkTranscript(turn, OWNER, OWNER).map((m) => m.content)).to.deep.equal([quoting, 'Yes.']);
  });

  it('a question that is itself a copy keeps only a recorded author: its own fields can name who copied it', () => {
    const copied = (messageType: string, more: Record<string, unknown> = {}): ForkSourceMessage =>
      sourceMessage({ messageType, content: 'words', citations: [], copied: true, ...more }, []);
    const authors = (...source: ForkSourceMessage[]): unknown[] =>
      forkTranscript(source, OWNER, OWNER).map((m) => m.fields.metadata?.[PART_AUTHOR_FIELD]);
    expect(authors(copied('user_query', { authorUserId: OWNER })), 'noted as nobody\'s').to.deep.equal([null]);
    expect(authors(copied('user_query', { authorUserId: OWNER, metadata: { [PART_AUTHOR_FIELD]: BOB } }))).to.deep.equal([BOB]);
    expect(authors(copied('bot_response', { requestedBy: OWNER }), copied('bot_response'))).to.deep.equal([OWNER, null]);
  });

  it("an older copy that notes nobody, read from a chat handed over, is credited to nobody; noted, or never handed over, it is as it was", () => {
    const CAROL = 'carol';
    const chat = { ownerId: OWNER, handedOver: [{ from: CAROL, seq: 9 }] };
    const authors = (row: Record<string, unknown>, handedOver: boolean): unknown => {
      const stored = { content: 'words', citations: [], copied: true, seq: 2, ...row };
      const read = sourceMessage(asOfItsOwner(stored, handedOver ? chat : undefined, true), []);
      return forkTranscript([read], read.senderId ?? OWNER, OWNER)[0]?.fields.metadata?.[PART_AUTHOR_FIELD] ?? null;
    };
    for (const messageType of ['user_query', 'bot_response']) {
      expect(authors({ messageType }, true), messageType).to.equal(null);
      expect(authors({ messageType, metadata: { modelVersion: '1' } }, true), messageType).to.equal(null);
      expect(authors({ messageType, metadata: { [PART_AUTHOR_FIELD]: BOB } }, true), messageType).to.equal(BOB);
      expect(authors({ messageType, copied: false }, true), 'not a copy: the earlier owner\'s').to.equal(CAROL);
    }
    expect(authors({ messageType: 'bot_response', requestedBy: BOB }, true)).to.equal(null);
    expect(authors({ messageType: 'bot_response', requestedBy: BOB }, false)).to.equal(BOB);
  });

  it('review #8109: a copied turn of another member stays theirs in the parts registry, so erasing them reaches the copy', () => {
    const CAROL = 'carol';
    const state = { contentRev: 0, suspended: false, projectId: null, agentKey: null };
    for (const sender of [CAROL, null]) {
      const source = [message('user_query', sender, 'q'), message('bot_response', sender, 'a')];
      const copy = forkTranscript(source, BOB, OWNER, new Set(['1']));
      source.forEach((original, i) => {
        // The source registers with its owner as the fallback author; the fork with its own owner, bob.
        const said = { messageId: 'm', messageType: original.messageType, createdAt: 1 };
        const before = registrationOf('src', OWNER, { ...said, content: original.content, ...(original.senderId ? { senderId: original.senderId } : {}) }, state)!;
        const after = registrationOf('fork', BOB, { ...said, content: copy[i]!.content, ...copy[i]!.fields }, state)!;
        expect(after.part.authorId, String(sender)).to.equal(sender ?? OWNER);
        expect(after.part.contentKey).to.equal(before.part.contentKey);
        expect(copy[i]!.fields, 'nothing a reader is judged by is set').to.not.have.any.keys('senderId', 'authorUserId', 'requestedBy');
        expect(copy[i]!.fields.confidence, 'the copied fields stay').to.equal('High');
      });
    }
    // A turn whose author a hand-over recorded keeps that author through a fork (review of #8109).
    const handedOver = [
      { ...message('user_query', null, 'q'), fields: { metadata: { [PART_AUTHOR_FIELD]: CAROL } } },
      { ...message('bot_response', null, 'a'), fields: { metadata: { [PART_AUTHOR_FIELD]: CAROL } } },
    ];
    for (const m of forkTranscript(handedOver, BOB, OWNER, new Set(['1'])))
      expect(m.fields.metadata?.[PART_AUTHOR_FIELD]).to.equal(CAROL);
    // The forker's own turn says so too: a copy that names nobody is one made before copies kept who said them.
    const own = forkTranscript([message('user_query', BOB, 'mine'), message('bot_response', BOB, 'ok')], BOB, OWNER);
    for (const m of own) expect(m.fields).to.deep.equal({ confidence: 'High', metadata: { [PART_AUTHOR_FIELD]: BOB } });
  });

  describe('the people a turn was filtered to', () => {
    const PEOPLE = [{ roles: ['author'], ids: ['person-1'], labels: ['Priya Shah'] }];
    const asked = (senderId: string | null): ForkSourceMessage[] =>
      ['user_query', 'bot_response'].map((type) => ({
        ...message(type, senderId, 'text'),
        fields: { appliedFilters: { people: PEOPLE, apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }] } },
      }));

    it('a forker who did not send a copied turn gets no people, keeps the place chips, and the label is nowhere in the copy', () => {
      // The owner's turn passes its label check for bob (its answer is message 1).
      const copy = forkTranscript(asked(null), BOB, OWNER, new Set(['1']));
      expect(copy.map((m) => m.foreignTurn)).to.deep.equal([false, false]);
      for (const m of copy) {
        expect(m.fields.appliedFilters).to.not.have.property('people');
        expect(m.fields.appliedFilters).to.deep.include({ apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }] });
      }
      expect(JSON.stringify(copy)).to.not.contain('Priya Shah').and.not.contain('person-1');
    });

    it('the sender forking keeps their people, with the sender named or implied as the owner', () => {
      for (const [sender, forker] of [[null, OWNER], [BOB, BOB]] as const) {
        const copy = forkTranscript(asked(sender), forker, OWNER);
        for (const m of copy) expect(m.fields.appliedFilters).to.deep.include({ people: PEOPLE });
      }
    });
  });

  const full = '::artifact[a.png](record:A){image/png|doc-A|A|IMAGE|3}';
  const noUrl = '::artifact[b.csv]{text/csv|doc-B|B|DATA|1}';
  const legacy = '::artifact[c.pdf](https://signed/url){application/pdf|doc-C|C}';
  const short = '::artifact[d.png](https://x)';
  const download = '::download_conversation_task[e.csv](https://files/e)';

  it('a copy with the earlier replies of another person names the files they came after, for whoever it is shown to next', () => {
    const sourcesRead = { recordIds: ['rec-A'], complete: true, callsCounted: true };
    const message: ForkSourceMessage = {
      messageType: 'bot_response',
      senderId: OWNER,
      content: 'Two.',
      citations: [],
      fields: { sourcesRead },
      earlier: [
        { type: 'user_input', content: 'Read this', attachments: [{ recordId: 'rec-F' }] },
        { type: 'text', content: 'One.' },
        { type: 'user_input', content: 'And?', attachments: [{ recordId: 'rec-LAST' }] },
      ],
    };
    const listOf = (who: string, ...passing: string[]): unknown =>
      forkTranscript([message], who, OWNER, new Set(passing))[0]!.fields.sourcesRead;
    expect(listOf(BOB, '0', 'earlier:0')).to.deep.equal({ ...sourcesRead, recordIds: ['rec-A', 'rec-F'] });
    expect(listOf(BOB, '0'), 'the last reply alone').to.deep.equal(sourcesRead);
    // A record its run only counted stays so, but not one of the files.
    message.fields = { sourcesRead: { ...sourcesRead, recordIds: ['rec-A', 'rec-C', 'rec-F'], counted: ['rec-C', 'rec-F'] } };
    expect(listOf(BOB, '0', 'earlier:0')).to.deep.equal({ ...sourcesRead, recordIds: ['rec-A', 'rec-C', 'rec-F'], counted: ['rec-C'] });
    message.fields = { sourcesRead };
    expect(listOf(OWNER), 'her own').to.deep.equal(sourcesRead);
  });

  it('the earlier replies of another person are checked against what their label names beside their lists', () => {
    const none = { recordIds: [], complete: true };
    const message: ForkSourceMessage = {
      messageType: 'bot_response',
      senderId: OWNER,
      content: 'Two.',
      citations: [],
      fields: { sourcesRead: { recordIds: ['rec-A'], complete: true, callsCounted: true }, sourcesGiven: none },
      earlier: [{ type: 'text', content: 'One.' }, { type: 'user_input', content: 'And?' }],
    };
    const label = { complete: true, sources: ['rec-A', 'rec-L'].map((recordId) => ({ kind: 'indexed' as const, recordId })) };
    const checked = (over: Partial<ForkSourceMessage>) =>
      foreignEarlier([{ ...message, ...over }], BOB, OWNER).map((turn) =>
        turn.label?.sources.map((source) => ('recordId' in source ? source.recordId : source.kind)),
      );
    expect(checked({})).to.deep.equal([['rec-A']]);
    expect(checked({ label })).to.deep.equal([['rec-A', 'rec-L']]);
  });

  it('FK-2: every marker form gives its artifact and version, once', () => {
    expect(markerArtifactRefs(`${full} ${noUrl} ${legacy} ${short} ${download} ${full}`)).to.deep.equal([
      { artifactId: 'A', version: 3 },
      { artifactId: 'B', version: 1 },
      { artifactId: 'C', version: null },
    ]);
  });

  it('FK-2: copied versions point at their copy; everything else becomes the placeholder', () => {
    const copies = new Map([
      ['A@3', { artifactId: 'A2', documentId: 'doc-A2', version: 1 }],
      ['C@', { artifactId: 'C2', documentId: 'doc-C2', version: 1 }],
    ]);
    expect(rewriteArtifactMarkers(`x ${full} ${noUrl} ${legacy} ${short} ${download} y`, copies)).to.equal(
      [
        'x',
        '::artifact[a.png](record:A2){image/png|doc-A2|A2|IMAGE|1}',
        UNAVAILABLE_ARTIFACT_MARKER,
        '::artifact[c.pdf](record:C2){application/pdf|doc-C2|C2||1}',
        UNAVAILABLE_ARTIFACT_MARKER,
        UNAVAILABLE_ARTIFACT_MARKER,
        'y',
      ].join(' '),
    );
    expect(rewriteArtifactMarkers('plain text', copies)).to.equal('plain text');
  });
});

function memoryBackend(): ForkBackend<InMemoryForkTx> {
  const store = new InMemorySessionForkStore();
  const journal = new InMemoryJournalStore();
  const cipher = testCipher();
  const workspaces = new InMemoryWorkspaceRepository();
  const keys = new SessionWorkspaceKeys({ store: new InMemoryWorkspaceKeyStore(), cipher });
  const recorder = new SessionParticipantJournal<InMemoryForkTx>(journal, validatingPreparer);
  return {
    store,
    transaction: (work) => store.transaction(work),
    journal,
    recorder,
    failingRecorder: {
      participantsChanged: () => Promise.reject(new Error('journal unavailable')),
      forked: () => Promise.reject(new Error('journal unavailable')),
    },
    cipher,
    workspaces,
    keys,
    objects: new InMemoryWorkspaceObjects(),
    workspaceService: new WorkspaceService({
      runs: { get: () => Promise.resolve(null) },
      repository: workspaces,
      cipher,
      keys,
      writers: new InMemoryWorkspaceWriterStore(),
    }),
    newId: () => new Types.ObjectId().toString(),
    seed: (conversation) => {
      const sessionId = new Types.ObjectId().toString();
      store.conversations.set(sessionId, {
        orgId: conversation.orgId,
        participants: {
          ownerId: conversation.ownerId,
          isShared: conversation.shares.length > 0,
          shares: conversation.shares.map(([userId, accessLevel]) => ({ userId, accessLevel })),
        },
        sessionType: conversation.agentKey === undefined ? 'chat' : 'agent',
        agentKey: conversation.agentKey ?? null,
        title: conversation.title,
        modelInfo: { modelName: 'm' },
        ...(conversation.durable === true ? { durable: true } : {}),
        ...(conversation.memoryOff === true ? { memoryOff: true as const } : {}),
        ...(conversation.handedOver !== undefined ? { takenOver: true as const } : {}),
        deleted: false,
        messages: conversation.messages.map((m, i) => ({
          messageType: m.messageType,
          senderId: m.senderId ?? conversation.handedOver?.find((h) => i < h.seq)?.from ?? null,
          content: m.content,
          citations: (m.citations ?? []).map((data) => ({ citationId: store.addCitation(data) })),
          fields: {
            ...(typeof m.extra?.['confidence'] === 'string' && { confidence: m.extra['confidence'] }),
            ...(m.extra?.['appliedFilters'] !== undefined && { appliedFilters: m.extra['appliedFilters'] as Record<string, unknown> }),
            ...(m.extra?.['sourcesRead'] !== undefined && { sourcesRead: m.extra['sourcesRead'] }),
            ...(m.extra?.['sourcesGiven'] !== undefined && { sourcesGiven: m.extra['sourcesGiven'] as never }),
          },
          earlier: sourceMessage({ messageType: m.messageType, content: m.content, ...m.extra }, []).earlier,
          ...(m.extra !== undefined ? { extra: m.extra } : {}),
          ...(m.label !== undefined ? { label: m.label } : {}),
          ...(m.messageType === 'bot_response' ? { stored: { ...m.extra, ...(m.failedTryActed && { actedSince: true }) } } : {}),
        })),
      });
      return Promise.resolve(sessionId);
    },
    memoryOff: (sessionId) => Promise.resolve(store.conversations.get(sessionId)?.memoryOff === true),
    unshare: (sessionId, userId) => {
      const conversation = store.conversations.get(sessionId)!;
      conversation.participants = {
        ...conversation.participants,
        shares: conversation.participants.shares.filter((share) => share.userId !== userId),
      };
      return Promise.resolve();
    },
    conversation: (sessionId) => {
      const conversation = store.conversations.get(sessionId);
      return Promise.resolve(
        conversation === undefined
          ? null
          : {
              ownerId: conversation.participants.ownerId,
              isShared: conversation.participants.isShared,
              shares: conversation.participants.shares.length,
              sessionType: conversation.sessionType,
              agentKey: conversation.agentKey,
              title: conversation.title,
              projectId: null,
              durable: conversation.durable === true,
            },
      );
    },
    messages: (sessionId) =>
      Promise.resolve(
        (store.conversations.get(sessionId)?.messages ?? []).map(
          (m): StoredMessage => ({
            messageType: m.messageType,
            content: m.content,
            senderId: m.senderId,
            foreignTurn: m.foreignTurn === true,
            ranAction: m.fields.metadata?.['ranAction'],
            sourcesGiven: m.fields.sourcesGiven,
            copied: m.copied === true,
            ...(m.fields.appliedFilters ? { appliedFilters: m.fields.appliedFilters } : {}),
            citations: m.citations.map((c) => ({ citationId: c.citationId, data: store.citations.get(c.citationId) ?? null })),
            ...(m.parts !== undefined && { parts: m.parts }),
            fields: [
              'messageType',
              'content',
              'citations',
              ...Object.keys(m.fields),
              ...(m.foreignTurn === true ? ['foreignTurn'] : []),
              ...(m.copied === true ? ['copied'] : []),
              ...Object.keys(m.extra ?? {}),
            ],
          }),
        ),
      ),
    citationIds: () => Promise.resolve(new Set(store.citations.keys())),
  };
}

describeSessionForkContract('in-memory', memoryBackend);

describe('SS3 in-memory transaction', () => {
  it('applies a commit only when the work succeeds', async () => {
    const store = new InMemorySessionForkStore();
    const key = { orgId: 'o', sourceSessionId: 's', actorId: 'a', requestKey: randomUUID() };
    const record = await store.begin(key, 'f');
    const commit = {
      key,
      forkSessionId: record.forkSessionId,
      source: { sessionType: 'chat' as const, agentKey: null, title: 't', modelInfo: null, durable: false },
      messages: [],
      result: { sessionId: 'f', fromSessionId: 's', atSeq: 0, role: 'owner' as const, counts: { messages: 0, stubs: 0, citations: 0, citationsHidden: 0, artifacts: 0, artifactsHidden: 0, files: 0 } },
      now: 1,
    };
    let caught: unknown;
    try {
      await store.transaction(async (tx) => {
        await store.commit(commit, tx);
        throw new Error('abort');
      });
    } catch (error) {
      caught = error;
    }
    expect((caught as Error).message).to.equal('abort');
    expect(store.conversations.has('f')).to.equal(false);
    await store.transaction((tx) => store.commit(commit, tx));
    expect(store.conversations.has('f')).to.equal(true);
  });
});
