import { injectable, inject } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { sessionOf } from '../../../libs/repositories/mongo';
import type { Tx } from '../../../libs/repositories/uow';
import { getOutboxRepository } from '../../../libs/repositories/outbox';
import { IMessageProducer } from '../../../libs/types/messaging.types';

export enum AccountType {
  Individual = 'individual',
  Business = 'business',
}

export enum SyncAction {
  None = 'none',
  Immediate = 'immediate',
  Scheduled = 'scheduled',
}

export enum EventType {
  OrgCreatedEvent = 'orgCreated',
  OrgUpdatedEvent = 'orgUpdated',
  OrgDeletedEvent = 'orgDeleted',
  /** Asks the connectors service to erase a deleted organisation past its grace window. */
  OrgPurgedEvent = 'orgPurged',
  NewUserEvent = 'userAdded',
  UpdateUserEvent = 'userUpdated',
  DeleteUserEvent = 'userDeleted',
  PurgeUserEvent = 'userPurged',
}

export interface Event {
  eventType: EventType;
  timestamp: number;
  payload:
    | OrgAddedEvent
    | OrgDeletedEvent
    | OrgPurgedEvent
    | OrgUpdatedEvent
    | UserAddedEvent
    | UserDeletedEvent
    | UserPurgedEvent
    | UserUpdatedEvent;
}

export interface OrgAddedEvent {
  orgId: string;
  accountType: AccountType;
  registeredName: string;
  userId?: string;
}
export interface OrgUpdatedEvent {
  orgId: string;
  registeredName: string;
}

export interface OrgDeletedEvent {
  orgId: string;
}

export interface OrgPurgedEvent {
  orgId: string;
  /** True: count only. */
  dryRun: boolean;
  requestedAt: number;
}

export interface UserAddedEvent {
  orgId: string;
  userId: string;
  fullName?: string;
  firstName?: string;
  middleName?: string;
  lastName?: string;
  email: string;
  designation?: string;
  syncAction: SyncAction;
  /**
   * What sort of principal this is. Carried so the permission graph can tell a
   * machine identity from a person: the graph has no other way to know, and
   * the Python services that read it cannot reach this collection.
   *
   * Optional because every other producer emits a person. The consumer treats
   * its absence as `human`, so an older producer stays correct.
   */
  kind?: 'human' | 'service';
  /**
   * Whether an administrator has switched this account off. Carried because
   * the permission graph has no other way to learn it: it lives in this
   * collection, and the services that read the graph cannot reach it.
   *
   * Optional, and only ever sent for a service account. The consumer leaves
   * the stored value alone when it is absent, so an event that says nothing
   * about this — a rename, say — cannot switch an account back on.
   */
  isDisabled?: boolean;
  /** A removed account brought back inside its grace window: the connectors service gives back what its delete handed over. */
  restored?: boolean;
  /** With `restored`: who owned the projects that came back. */
  heirUserId?: string;
  /**
   * With `restored`: the collections of the projects that came back, and what that owner still is on each. Always sent
   * once the projects are given back, also when it is empty: to the consumer a missing list means a sender that does
   * not know it.
   */
  returnedCollections?: ReturnedCollection[];
  /** With `restored`: the projects could not be given back yet; another event names their collections once they are. */
  projectsToFollow?: boolean;
}

/** The hidden collection of a project that came back to a restored person. */
export interface ReturnedCollection {
  id: string;
  /** The role the project gives the person who held it, as a member; null when they are none. */
  heirRole: 'WRITER' | 'READER' | null;
}

/** A project's collection and who owns the project, where that is not the event's heir. */
export interface ProjectCollection {
  id: string;
  ownerUserId: string;
}

export interface UserDeletedEvent {
  orgId: string;
  userId: string;
  email: string;
  /** Absent (older publishers): only the graph user is switched off, as before. */
  reason?: 'delete' | 'suspend' | 'orgDeleted';
  /** The admin who took over what the person owned (`delete` only). */
  heirUserId?: string | null;
  /** `delete` only: these go to the project's owner, whoever the heir is; while that is the person, they stay. */
  projectCollections?: ProjectCollection[];
  /** Epoch ms of the removal (`delete` only). */
  deletedAt?: number;
  /** `delete` only: hand over only what others reach; the purge deletes the rest. */
  deleteData?: boolean;
}

/** A removed account past its grace window: the connectors service erases what it holds for it and writes a result. */
export interface UserPurgedEvent {
  orgId: string;
  userId: string;
  email: string;
  heirUserId: string | null;
  /** These go to the project's owner, whoever the heir is. */
  projectCollections?: ProjectCollection[];
  deletedAt: number;
  /** Count only, change nothing. */
  dryRun: boolean;
  /** The personal connectors the previous answer said were deleting; one that is back to normal had its delete fail. */
  connectorDeletes?: string[];
  /** Their chats that are someone else's now, or left to a project's people: files made in them stay. Absent: not known, so files made in any chat stay. */
  passedOnChats?: string[];
  /** Delete what only the person reached (knowledge bases, agents, templates, skills) instead of handing it over. */
  deleteData?: boolean;
  /** Names the request; the answer carries it back, since every request of the person is answered at the same key. */
  requestedAt: number;
}

export interface UserUpdatedEvent {
  orgId: string;
  userId: string;
  firstName?: string;
  middleName?: string;
  lastName?: string;
  fullName?: string;
  designation?: string;
  /** Sent only by the route that saves them; empty when removed. Absent leaves the graph user's as they are. */
  personalInstructions?: string;
  email: string;
  /**
   * Whether an administrator has switched this account off. Carried because
   * the permission graph has no other way to learn it: it lives in this
   * collection, and the services that read the graph cannot reach it.
   *
   * Optional: sent when a service account changes and when a person is
   * deactivated or reactivated. The consumer leaves the stored value alone
   * when it is absent, so an event that says nothing about this — a rename,
   * say — cannot switch an account back on.
   */
  isDisabled?: boolean;
}

/**
 * What an event is about, so the dispatcher can keep one entity's events in
 * the order they happened without holding up everyone else's.
 *
 * A user's own history is the sequence that must not be reordered — added,
 * updated, deleted — so the key is the user where there is one, and the
 * organisation otherwise. Anything without either falls back to a single
 * shared key, which is stricter than necessary and never wrong.
 */
export function orderingKeyFor(event: Event): string {
  const payload = event.payload as {
    orgId?: unknown;
    userId?: unknown;
    email?: unknown;
  };
  const org = payload.orgId == null ? '' : String(payload.orgId);
  const user =
    payload.userId == null
      ? payload.email == null
        ? ''
        : String(payload.email)
      : String(payload.userId);

  if (user !== '') return `user:${org}:${user}`;
  if (org !== '') return `org:${org}`;
  return 'global';
}

/** Writes an `entity-events` event to the outbox (see `EntitiesEventProducer.publishEvent`), for callers outside the container. */
export async function appendEntityEvent(event: Event, tx?: Tx): Promise<void> {
  await getOutboxRepository().append(
    {
      topic: 'entity-events',
      key: event.eventType,
      orderingKey: orderingKeyFor(event),
      value: JSON.stringify(event),
      headers: {
        eventType: event.eventType,
        timestamp: event.timestamp.toString(),
      },
      status: 'pending' as const,
      attempts: 0,
      nextAttemptAt: new Date(),
    },
    tx,
  );
}

@injectable()
export class EntitiesEventProducer {
  private readonly topic = 'entity-events';

  constructor(
    @inject('MessageProducer') private readonly producer: IMessageProducer,
    @inject('Logger') private readonly logger: Logger,
  ) {}

  /**
   * Kept so the many callers that bracket a publish with start/stop need no
   * change. Neither does anything now: events are written to the outbox and
   * the dispatcher owns the broker connection, along with the producer's
   * lifecycle. Disconnecting here used to be actively harmful, since the
   * producer is a single instance shared with the notification producer.
   */
  async start(): Promise<void> {
    return Promise.resolve();
  }

  async stop(): Promise<void> {
    return Promise.resolve();
  }

  isConnected(): boolean {
    return this.producer.isConnected();
  }

  /**
   * Records an event for delivery. It is written to the outbox rather than
   * sent, and the dispatcher delivers it.
   *
   * This used to publish directly and swallow broker failures, which meant a
   * caller could write a user, fail to tell the permission graph, and report
   * success — leaving someone who could sign in but see nothing, with nothing
   * explaining why. Writing it down instead makes delivery late rather than
   * lost.
   *
   * Pass the `tx` of the unit of work that made the change, where the
   * caller has one. The event is then stored by the same commit that stored
   * the change, so the two cannot disagree. Without a transaction the write still
   * happens, just not atomically: the remaining gap is the microseconds
   * between two database writes, rather than the length of a broker outage.
   *
   * Unlike the old version this throws. Failing to write to the database is
   * not a broker hiccup to be logged past; it means the caller's own operation
   * has not fully happened, and the caller should hear about it.
   */
  async publishEvent(event: Event, tx?: Tx): Promise<void> {
    await appendEntityEvent(event, tx);

    this.logger.debug('Event queued for delivery', {
      eventType: event.eventType,
      topic: this.topic,
      transactional: Boolean(sessionOf(tx)),
    });
  }
}
