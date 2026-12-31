'use client';

import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Dialog, Flex, Heading, Text, TextField } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { isProcessedError } from '@/lib/api/api-error';
import { serverReason } from '../../utils/failure-messages';
import { UsersApi } from '@/app/(main)/workspace/users/api';
import type { User } from '@/app/(main)/workspace/users/types';
import { KnowledgeHubApi } from '@/knowledge-base/api';
import type { NodeType } from '@/knowledge-base/types';
import { KB_MIN_SEARCH_QUERY_LENGTH } from '@/knowledge-base/utils';
import { KbNodeNameIcon } from '@/knowledge-base/utils/kb-node-name-icon';
import { useChatStore } from '@/chat/store';
import { useNodePlaces } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/knowledge-tree';
import { ConnectorsApi } from '../../api';
import type { AccessExplanation, AccessExplanationCode } from '../../types';
import type { AccessCheckKeys } from './access-check-keys';

const PEOPLE_SEARCH_LIMIT = 10;
const RECORD_SEARCH_LIMIT = 10;
const SEARCH_DEBOUNCE_MS = 250;
const NEXT_STEP: Partial<Record<AccessExplanationCode, true>> = {
  not_linked: true,
  no_grant: true,
  restricted_container: true,
  item_restricted: true,
  parent_not_readable: true,
  pending_rewrite: true,
  syncing: true,
  scheme_unreadable: true,
  deleted_at_source: true,
  unexplained: true,
};

type Phase =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'done'; who: string; record: string; result: AccessExplanation }
  /** `detail`: the server's own reason and reference for a failure we have no sentence of our own for. */
  | { kind: 'error'; reason: 'failed' | 'notFound' | 'rateLimited'; detail?: string };

interface RecordHit {
  id: string;
  nodeType: NodeType;
  name: string;
  /** The folder or group it sits in, until its whole path is known. */
  where?: string;
  // For the icon, drawn as in the chat @ search.
  connector?: string | null;
  subType?: string | null;
  mimeType?: string | null;
  extension?: string | null;
  isPlaceholder?: boolean;
}

/** `noneReadable`: the server hides the whole connector from this admin, whose own account in the source is not linked, for example. */
type RecordSearch =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'error' }
  | { kind: 'noneReadable' }
  | { kind: 'ready'; hits: RecordHit[] };

export interface AccessCheckDialogProps {
  connectorId: string;
  /** Portal host from the drawer, so the dialog stacks above it. */
  container?: HTMLElement | null;
  /** Wording a build supplies for some results of this connector, in place of the dialog's own. */
  keys?: AccessCheckKeys;
}

function userLabel(u: User): string {
  return u.name || u.email || u.userId;
}

type PeopleSearch = { kind: 'loading' } | { kind: 'error'; detail: string } | { kind: 'ready'; people: User[]; total: number };

/** A row of a match list, 44px high, lit on hover and on keyboard focus. */
function MatchButton({ onPick, children }: { onPick: () => void; children: (lit: boolean) => ReactNode }) {
  const [lit, setLit] = useState(false);
  return (
    <button
      type="button"
      onClick={onPick}
      onMouseEnter={() => setLit(true)}
      onMouseLeave={() => setLit(false)}
      onFocus={() => setLit(true)}
      onBlur={() => setLit(false)}
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 'var(--space-2)',
        width: '100%',
        minHeight: '44px',
        padding: '0 10px',
        border: 'none',
        borderRadius: 'var(--radius-2)',
        background: lit ? 'var(--olive-3)' : 'transparent',
        cursor: 'pointer',
        textAlign: 'left',
        font: 'inherit',
        flexShrink: 0,
        transition: 'background-color 0.12s',
      }}
    >
      {children(lit)}
    </button>
  );
}

/** One person: the name, with the email beside it to tell two people of the same name apart. */
function PersonMatch({ user, onPick }: { user: User; onPick: () => void }) {
  const showEmail = Boolean(user.name && user.email);
  return (
    <MatchButton onPick={onPick}>
      {(lit) => (
        <>
          <Text
            size="2"
            weight="medium"
            truncate
            style={{ color: lit ? 'var(--slate-12)' : 'var(--slate-11)', minWidth: 0, flexShrink: 0, maxWidth: '55%' }}
          >
            {userLabel(user)}
          </Text>
          {showEmail ? (
            <Text size="2" truncate title={user.email} style={{ color: 'var(--slate-11)', minWidth: 0 }}>
              {user.email}
            </Text>
          ) : null}
        </>
      )}
    </MatchButton>
  );
}

function RecordIcon({ hit, size }: { hit: RecordHit; size: number }) {
  return (
    <span style={{ display: 'inline-flex', flexShrink: 0, alignItems: 'center', lineHeight: 0 }} aria-hidden>
      <KbNodeNameIcon
        isKnowledgeHub
        nodeType={hit.nodeType}
        connector={hit.connector || null}
        subType={hit.subType}
        mimeType={hit.mimeType}
        extension={hit.extension}
        name={hit.name}
        size={size}
        isPlaceholder={hit.isPlaceholder}
      />
    </span>
  );
}

/** One match, laid out like a row of the chat @ search: icon, name, then where it sits. */
function RecordMatch({ hit, where, onPick }: { hit: RecordHit; where?: string; onPick: () => void }) {
  return (
    <MatchButton onPick={onPick}>
      {(lit) => (
        <>
          <RecordIcon hit={hit} size={18} />
          <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
            <Text
              size="2"
              weight="medium"
              truncate
              title={hit.name}
              style={{
                color: lit ? 'var(--slate-12)' : 'var(--slate-11)',
                flexShrink: where ? 0 : 1,
                maxWidth: where ? '65%' : undefined,
                minWidth: 0,
              }}
            >
              {hit.name}
            </Text>
            {where ? (
              <>
                <Box aria-hidden style={{ width: 3, height: 3, borderRadius: '50%', background: 'var(--slate-8)', flexShrink: 0 }} />
                <Text size="2" truncate title={where} style={{ color: 'var(--slate-11)', minWidth: 0 }}>
                  {where}
                </Text>
              </>
            ) : null}
          </Flex>
        </>
      )}
    </MatchButton>
  );
}

/** Org admins only (the caller decides): whether one person can read one item of a connector, and why not. */
export function AccessCheckDialog({ connectorId, container, keys }: AccessCheckDialogProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  // What the admin typed to find a person, and the person picked from the matches.
  const [personQuery, setPersonQuery] = useState('');
  const [pickedPerson, setPickedPerson] = useState<User | null>(null);
  const [people, setPeople] = useState<PeopleSearch>({ kind: 'loading' });
  const [peopleTry, setPeopleTry] = useState(0);
  const userId = pickedPerson?.userId ?? '';
  // What the admin typed: a name to search for, or a pasted record id.
  const [recordQuery, setRecordQuery] = useState('');
  const [picked, setPicked] = useState<RecordHit | null>(null);
  const [search, setSearch] = useState<RecordSearch>({ kind: 'idle' });
  const [phase, setPhase] = useState<Phase>({ kind: 'idle' });
  const resultHeading = useRef<HTMLHeadingElement>(null);
  // Each check and each edit of the inputs takes a new number; a response that is not for the latest one is dropped.
  const latest = useRef(0);

  // The instance switcher reuses this component: another connector starts clean, and an answer still on its way for the last one is dropped.
  useEffect(() => {
    latest.current += 1;
    setPhase({ kind: 'idle' });
    setPickedPerson(null);
    setPersonQuery('');
    setRecordQuery('');
    setPicked(null);
  }, [connectorId]);

  // Searches people by name or email on the server, so an organisation of any size is found. Read only while the dialog is open.
  useEffect(() => {
    if (!open || pickedPerson) return;
    let stale = false;
    const q = personQuery.trim();
    const timer = setTimeout(
      () => {
        // Set here, after the pause, so the list does not blink and the status line is not read out on every key.
        setPeople((p) => (p.kind === 'ready' ? p : { kind: 'loading' }));
        // The dialog words a failed load itself, so the request raises no toast of its own.
        UsersApi.listUsers({ limit: PEOPLE_SEARCH_LIMIT, ...(q ? { search: q } : {}) }, { suppressErrorToast: true })
          .then((res) => {
            if (!stale) setPeople({ kind: 'ready', people: res.users, total: res.totalCount });
          })
          .catch((err: unknown) => {
            if (!stale) setPeople({ kind: 'error', detail: serverReason(err) });
          });
      },
      q ? SEARCH_DEBOUNCE_MS : 0
    );
    return () => {
      stale = true;
      clearTimeout(timer);
    };
  }, [open, pickedPerson, personQuery, peopleTry]);

  // Searches this connector's records by name. It finds only what the admin can read; any other record is checked by its id.
  useEffect(() => {
    const q = recordQuery.trim();
    if (picked || q.length < KB_MIN_SEARCH_QUERY_LENGTH) {
      setSearch({ kind: 'idle' });
      return;
    }
    setSearch({ kind: 'loading' });
    const controller = new AbortController();
    const timer = setTimeout(() => {
      KnowledgeHubApi.searchNodes({
        q,
        parent: { nodeType: 'app', id: connectorId },
        limit: RECORD_SEARCH_LIMIT,
        signal: controller.signal,
      })
        .then((res) => {
          // A late page for an earlier query must not replace the list for the text now in the field.
          if (controller.signal.aborted) return;
          const hits = res.items
            .map((n) => ({
              id: n.id,
              nodeType: n.nodeType as NodeType,
              name: n.name,
              // A match right under the connector sits nowhere worth naming.
              where: n.parent?.nodeType === 'app' ? undefined : n.parent?.name,
              connector: n.connector,
              subType: n.subType,
              mimeType: n.mimeType,
              extension: n.extension,
              isPlaceholder: n.isPlaceholder,
            }));
          setSearch({ kind: 'ready', hits });
        })
        .catch((err: unknown) => {
          if (controller.signal.aborted) return;
          setSearch({ kind: isProcessedError(err) && err.statusCode === 404 ? 'noneReadable' : 'error' });
        });
    }, SEARCH_DEBOUNCE_MS);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [connectorId, picked, recordQuery]);

  useEffect(() => {
    if (phase.kind === 'done' || phase.kind === 'error') resultHeading.current?.focus();
  }, [phase]);

  // The whole path of each match, as the chat @ search finds it: the parent's name alone cannot tell apart two files of one name (every locale folder has its own `LC_MESSAGES`).
  useNodePlaces(search.kind === 'ready' ? search.hits : []);
  const places = useChatStore((s) => s.collectionMetaCache);
  const whereOf = (hit: RecordHit): string | undefined => {
    const above = places[hit.id]?.ancestorIds;
    if (!above) return hit.where;
    // The connector itself is above every match, so it is left out.
    const path = above.filter((id) => places[id]?.nodeType !== 'app').map((id) => places[id]?.name).filter(Boolean);
    return path.length > 0 ? path.join(' / ') : undefined;
  };

  const recordId = picked?.id ?? recordQuery.trim();
  const canCheck = userId !== '' && recordId !== '' && phase.kind !== 'loading';

  const check = useCallback(async () => {
    const record = picked?.name ?? recordId;
    const mine = ++latest.current;
    setPhase({ kind: 'loading' });
    try {
      const result = await ConnectorsApi.explainAccess(connectorId, userId, recordId);
      if (mine === latest.current) setPhase({ kind: 'done', who: pickedPerson ? userLabel(pickedPerson) : '', record, result });
    } catch (err: unknown) {
      if (mine !== latest.current) return;
      const status = isProcessedError(err) ? err.statusCode : undefined;
      const reason = status === 404 ? 'notFound' : status === 429 ? 'rateLimited' : 'failed';
      // The call is quiet, so this dialog is the only place a refusal's reason (a 403, a 400) can be read.
      const detail = reason === 'failed' ? serverReason(err, { refusalsOnly: true }) : '';
      setPhase({ kind: 'error', reason, ...(detail ? { detail } : {}) });
    }
  }, [connectorId, pickedPerson, picked, recordId, userId]);

  const changeInputs = (update: () => void): void => {
    latest.current += 1;
    setPhase({ kind: 'idle' });
    update();
  };

  const container_ = (r: AccessExplanation): string =>
    r.container?.name ?? t('workspace.connectors.accessCheck.restrictedArea');

  return (
    <Dialog.Root open={open} onOpenChange={setOpen}>
      <Dialog.Trigger>
        <Button type="button" variant="soft" color="gray" size="2">
          {t('workspace.connectors.accessCheck.open')}
        </Button>
      </Dialog.Trigger>
      <Dialog.Content container={container ?? undefined} style={{ maxWidth: '37.5rem' }}>
        <Dialog.Title>{t('workspace.connectors.accessCheck.title')}</Dialog.Title>
        <Dialog.Description size="2" color="gray">
          {t('workspace.connectors.accessCheck.description')}
        </Dialog.Description>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (canCheck) void check();
          }}
        >
          <Flex direction="column" gap="3" mt="4">
            <Flex direction="column" gap="1">
              <Text as="label" size="2" weight="medium" htmlFor="access-check-person">
                {t('workspace.connectors.accessCheck.personLabel')}
              </Text>
              <TextField.Root
                id="access-check-person"
                value={personQuery}
                maxLength={256}
                autoComplete="off"
                aria-describedby="access-check-person-status"
                placeholder={t('workspace.connectors.accessCheck.personPlaceholder')}
                onChange={(e) =>
                  changeInputs(() => {
                    setPersonQuery(e.target.value);
                    setPickedPerson(null);
                  })
                }
              >
                <TextField.Slot>
                  <MaterialIcon name={pickedPerson ? 'person' : 'search'} size={16} />
                </TextField.Slot>
              </TextField.Root>
              {/* Always mounted, so a screen reader announces each change. */}
              <Text id="access-check-person-status" aria-live="polite" size="1" color="gray">
                {!pickedPerson && people.kind === 'loading'
                  ? t('workspace.connectors.accessCheck.peopleLoading')
                  : !pickedPerson && people.kind === 'ready' && people.people.length === 0
                    ? t('workspace.connectors.accessCheck.peopleNoMatches')
                    : !pickedPerson && people.kind === 'ready' && people.total > people.people.length
                      ? t('workspace.connectors.accessCheck.peopleMore', { shown: people.people.length, total: people.total })
                      : null}
              </Text>
              {!pickedPerson && people.kind === 'error' ? (
                <Flex align="center" gap="2">
                  <Text size="1" color="red">
                    {t('workspace.connectors.accessCheck.peopleFailed')}
                    {people.detail ? ` ${people.detail}` : ''}
                  </Text>
                  <Button type="button" variant="soft" size="1" onClick={() => setPeopleTry((n) => n + 1)}>
                    {t('workspace.connectors.accessCheck.peopleRetry')}
                  </Button>
                </Flex>
              ) : null}
              {!pickedPerson && people.kind === 'ready' && people.people.length > 0 ? (
                <Flex
                  role="group"
                  aria-label={t('workspace.connectors.accessCheck.peopleMatches')}
                  direction="column"
                  gap="1"
                  p="1"
                  style={{ maxHeight: '11rem', overflowY: 'auto', border: '1px solid var(--olive-3)', borderRadius: 'var(--radius-2)' }}
                >
                  {people.people.map((u) => (
                    <PersonMatch
                      key={u.userId}
                      user={u}
                      onPick={() =>
                        changeInputs(() => {
                          setPickedPerson(u);
                          setPersonQuery(userLabel(u));
                          // The list and the focused row go away with the pick, so focus moves on to the next field.
                          document.getElementById('access-check-record')?.focus();
                        })
                      }
                    />
                  ))}
                </Flex>
              ) : null}
            </Flex>
            <Flex direction="column" gap="1">
              <Text as="label" size="2" weight="medium" htmlFor="access-check-record">
                {t('workspace.connectors.accessCheck.recordLabel')}
              </Text>
              <TextField.Root
                id="access-check-record"
                value={recordQuery}
                maxLength={256}
                autoComplete="off"
                aria-describedby="access-check-record-hint"
                onChange={(e) =>
                  changeInputs(() => {
                    setRecordQuery(e.target.value);
                    setPicked(null);
                  })
                }
              >
                <TextField.Slot>
                  {picked ? <RecordIcon hit={picked} size={16} /> : <MaterialIcon name="search" size={16} />}
                </TextField.Slot>
              </TextField.Root>
              <Text id="access-check-record-hint" size="1" color="gray">
                {t('workspace.connectors.accessCheck.recordHint')}
              </Text>
              {/* Always mounted, so a screen reader announces each change; not a `status`, which belongs to the check. */}
              <Text aria-live="polite" size="1" color="gray">
                {search.kind === 'loading'
                  ? t('workspace.connectors.accessCheck.recordSearching')
                  : search.kind === 'error'
                    ? t('workspace.connectors.accessCheck.recordSearchFailed')
                    : search.kind === 'noneReadable'
                      ? t('workspace.connectors.accessCheck.recordNoneReadable')
                      : search.kind === 'ready' && search.hits.length === 0
                        ? t('workspace.connectors.accessCheck.recordNoMatches')
                        : null}
              </Text>
              {search.kind === 'ready' && search.hits.length > 0 ? (
                <Flex
                  role="group"
                  aria-label={t('workspace.connectors.accessCheck.recordMatches')}
                  direction="column"
                  gap="1"
                  p="1"
                  style={{
                    maxHeight: '14rem',
                    overflowY: 'auto',
                    border: '1px solid var(--olive-3)',
                    borderRadius: 'var(--radius-2)',
                  }}
                >
                  {search.hits.map((hit) => (
                    <RecordMatch
                      key={hit.id}
                      hit={hit}
                      where={whereOf(hit)}
                      onPick={() =>
                        changeInputs(() => {
                          setPicked(hit);
                          setRecordQuery(hit.name);
                        })
                      }
                    />
                  ))}
                </Flex>
              ) : null}
            </Flex>
          </Flex>

          <Flex justify="end" gap="2" mt="4">
            <Dialog.Close>
              <Button type="button" variant="soft" color="gray">
                {t('workspace.connectors.accessCheck.close')}
              </Button>
            </Dialog.Close>
            <Button type="submit" disabled={!canCheck}>
              {t('workspace.connectors.accessCheck.check')}
            </Button>
          </Flex>
        </form>

        <Flex direction="column" gap="2" mt="4" aria-live="polite">
          {phase.kind === 'loading' ? (
            <Text role="status" size="2" color="gray">
              {t('workspace.connectors.accessCheck.checking')}
            </Text>
          ) : null}

          {phase.kind === 'error' ? (
            <>
              <Heading as="h3" size="3" tabIndex={-1} ref={resultHeading} style={{ outline: 'none' }}>
                {t('workspace.connectors.accessCheck.resultHeading')}
              </Heading>
              <Flex direction="column" gap="1" role="alert">
                <Text size="2" color="red">
                  {t(`workspace.connectors.accessCheck.errors.${phase.reason}`)}
                </Text>
                {phase.detail ? (
                  <Text size="2" color="red">
                    {phase.detail}
                  </Text>
                ) : null}
              </Flex>
            </>
          ) : null}

          {phase.kind === 'done' ? (
            <>
              <Heading as="h3" size="3" tabIndex={-1} ref={resultHeading} style={{ outline: 'none' }}>
                <Flex align="center" gap="2">
                  <MaterialIcon
                    name={phase.result.admitted ? 'check_circle' : 'block'}
                    size={20}
                    color={phase.result.admitted ? 'var(--jade-11)' : 'var(--red-11)'}
                  />
                  {t(
                    phase.result.admitted
                      ? 'workspace.connectors.accessCheck.verdict.granted'
                      : 'workspace.connectors.accessCheck.verdict.denied',
                    { name: phase.who || t('workspace.connectors.accessCheck.theyFallback') }
                  )}
                </Flex>
              </Heading>
              <Text size="1" color="gray">
                {t('workspace.connectors.accessCheck.askedAbout', { record: phase.record })}
              </Text>
              <Text size="2">
                {t(keys?.[phase.result.code]?.reason ?? `workspace.connectors.accessCheck.reason.${phase.result.code}`, {
                  name: phase.who || t('workspace.connectors.accessCheck.theyFallback'),
                  container: container_(phase.result),
                })}
              </Text>
              {NEXT_STEP[phase.result.code] ? (
                <Text size="2" color="gray">
                  {t(keys?.[phase.result.code]?.next ?? `workspace.connectors.accessCheck.next.${phase.result.code}`, {
                    name: phase.who || t('workspace.connectors.accessCheck.theyFallback'),
                  })}
                </Text>
              ) : null}
              {phase.result.path.length > 0 ? (
                <Text size="1" color="gray">
                  {t('workspace.connectors.accessCheck.pathLabel', {
                    path: phase.result.path
                      .map((c) => c.name ?? t('workspace.connectors.accessCheck.restrictedArea'))
                      .join(' / '),
                  })}
                </Text>
              ) : null}
              <Text size="1" color="gray">
                {t('workspace.connectors.accessCheck.reference', { ref: phase.result.reference })}
              </Text>
            </>
          ) : null}
        </Flex>
      </Dialog.Content>
    </Dialog.Root>
  );
}
