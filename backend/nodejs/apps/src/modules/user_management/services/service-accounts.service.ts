import { injectable, inject, optional } from 'inversify';
import { erasureOnDelete } from '../../agent-harness/config';
import {
  passOnWithProjects,
  PRINCIPAL_DELETION,
  PrincipalDeletionService,
} from './principal-deletion.service';
import {
  MODEL_ACCOUNT_ERASER,
  ModelAccountEraser,
} from '../../agent-harness/ports/model-accounts';
import {
  MEMORY_ERASER,
  MemoryEraser,
} from '../../agent-harness/ports/memory-store';
import {
  DATA_ERASER_EXTENSION,
  DataEraserExtension,
} from '../../agent-harness/ports/data-eraser-extension';
import {
  PERSONAL_INSTANCE_ERASER,
  PersonalInstanceEraser,
} from '../../agent-harness/ports/personal-instances';
import { getUserRepository } from '../../../libs/repositories/user';
import type { UserDto } from '../../../libs/repositories/user';
import { getGroupRepository } from '../../../libs/repositories/group';
import { UniqueConstraintError } from '../../../libs/repositories/errors';
import { isValidId } from '../../../libs/repositories/ids';
import {
  BadRequestError,
  ConflictError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import {
  EntitiesEventProducer,
  Event,
  EventType,
  SyncAction,
  UserAddedEvent,
  UserUpdatedEvent,
} from './entity_events.service';
import {
  handOverProjects,
  planHandOver,
  projectCollections,
  runRemovalSteps,
  userDeletedEvent,
  withActiveHeir,
  withProjectsLeft,
} from './user-lifecycle.service';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import {
  SERVICE_ACCOUNT_ROLE,
  buildServiceAccountEmail,
  isValidServiceAccountSlug,
  serviceAccountSlugFromEmail,
  SERVICE_ACCOUNT_SLUG_MIN_LENGTH,
  SERVICE_ACCOUNT_SLUG_MAX_LENGTH,
} from '../constants/service-account.constants';
import { auditUserChange, userRefusal } from '../utils/user-audit';

export interface ServiceAccountView {
  id: string;
  slug: string;
  fullName: string;
  email: string;
  description?: string;
  isDisabled: boolean;
  createdAt?: Date;
  updatedAt?: Date;
}

export interface CreateServiceAccountInput {
  slug: string;
  fullName: string;
  description?: string;
}

/**
 * The part of the token service this one needs.
 *
 * Service accounts and the tokens they hold are owned by different modules,
 * with their own dependency containers, so the connection is made explicitly
 * at wiring time rather than by reaching across. Stated as the one operation
 * that is needed, so what this service can do to tokens is visible here.
 */
export interface ServiceAccountTokenRevoker {
  revokeAllForServiceAccount(
    orgId: string,
    serviceAccountId: string,
  ): Promise<void>;
  /**
   * Kills the tokens this account holds to act as other people, leaving its
   * allow-list intact. Used when the account is disabled rather than deleted.
   */
  revokeDelegatedTokensForServiceAccount(
    orgId: string,
    serviceAccountId: string,
  ): Promise<void>;
}

export interface UpdateServiceAccountInput {
  fullName?: string;
  description?: string;
  isDisabled?: boolean;
}

const idOf = (doc: { _id: string }): string => doc._id;

function toView(user: UserDto, orgId: string): ServiceAccountView {
  return {
    id: idOf(user),
    slug: serviceAccountSlugFromEmail(user.email, orgId),
    fullName: user.fullName ?? '',
    email: user.email,
    description: user.description,
    isDisabled: user.isDisabled ?? false,
    createdAt: user.createdAt,
    updatedAt: user.updatedAt,
  };
}

/**
 * Service accounts: machine identities that automation authenticates as.
 *
 * The important design decision is that a service account is an ordinary user
 * record with `kind: 'service'`, rather than a new sort of principal. That is
 * what lets it reach the permission graph through the path human users already
 * take, and it is why "what can this service account see" is answered by the
 * same code that answers the question for people. A parallel notion of access
 * would be a second thing to keep correct, and the two would drift.
 */
@injectable()
export class ServiceAccountsService {
  constructor(
    @inject('EntitiesEventProducer')
    private readonly eventService: EntitiesEventProducer,
    @inject(MODEL_ACCOUNT_ERASER)
    @optional()
    private readonly modelAccounts: ModelAccountEraser | null = null,
    @inject(MEMORY_ERASER)
    @optional()
    private readonly memories: MemoryEraser | null = null,
    @inject(PRINCIPAL_DELETION)
    @optional()
    private readonly principalDeletion: PrincipalDeletionService | null = null,
    @inject(PERSONAL_INSTANCE_ERASER)
    @optional()
    private readonly personalInstances: PersonalInstanceEraser | null = null,
    @inject(DATA_ERASER_EXTENSION)
    @optional()
    private readonly extension: DataEraserExtension | null = null,
  ) {}

  private tokenRevoker?: ServiceAccountTokenRevoker;

  /**
   * Supplied once both containers exist. Until it is, deleting a service
   * account still stops its tokens, because the auth middleware refuses a
   * deleted account.
   */
  setTokenRevoker(revoker: ServiceAccountTokenRevoker): void {
    this.tokenRevoker = revoker;
  }

  async create(
    orgId: string,
    input: CreateServiceAccountInput,
  ): Promise<ServiceAccountView> {
    const slug = input.slug.trim().toLowerCase();
    if (!isValidServiceAccountSlug(slug)) {
      throw new BadRequestError(
        `Name must be ${String(SERVICE_ACCOUNT_SLUG_MIN_LENGTH)}-${String(SERVICE_ACCOUNT_SLUG_MAX_LENGTH)} characters of lowercase letters, digits and single hyphens, and may not start or end with a hyphen`,
      );
    }

    // By name, not by address: the live account of this name may hold any of the
    // addresses below.
    const nameTaken = (): Error =>
      userRefusal(
        new ConflictError(`A service account named "${slug}" already exists`),
        'name_taken',
      );
    if (await this.findByName(orgId, slug)) throw nameTaken();

    // The first address no stored record holds. A deleted account keeps its
    // own until it is purged, and is never brought back: whoever reuses its
    // name gets a new account, with an id and an address of its own and nothing
    // the old one was given.
    // shortcut: one indexed read per deleted account of this name. Read the
    // highest number in one query if a name is reused by the thousand.
    let nth = 1;
    let email = buildServiceAccountEmail(slug, orgId);
    let holder = await getUserRepository().getByEmail(email);
    while (holder) {
      // Made since the check above, by another request for the same name.
      if (!holder.isDeleted && holder.orgId === orgId) throw nameTaken();
      nth += 1;
      email = buildServiceAccountEmail(slug, orgId, nth);
      holder = await getUserRepository().getByEmail(email);
    }

    // Saved before the event goes out: the consumer builds a permission-graph
    // node from it, and a node for a record that failed to save would be a
    // principal with access and no way to administer it.
    let serviceAccount: UserDto;
    try {
      serviceAccount = await getUserRepository().create(orgId, {
        email,
        fullName: input.fullName.trim(),
        description: input.description?.trim(),
        kind: 'service',
        // Never an admin, whoever creates it. A service account that could hold
        // admin rights would be a way to obtain them without a person attached.
        role: SERVICE_ACCOUNT_ROLE,
        isDisabled: false,
      });
    } catch (error) {
      // Two administrators creating the same name at once both pass the check
      // above; the unique index fails the loser. That is a conflict, not a
      // server error.
      if (error instanceof UniqueConstraintError) throw nameTaken();
      throw error;
    }
    auditUserChange('service_account.create', idOf(serviceAccount));

    await getGroupRepository().addToEveryone(orgId, idOf(serviceAccount));

    const addedPayload: UserAddedEvent = {
      orgId,
      userId: idOf(serviceAccount),
      fullName: serviceAccount.fullName,
      email: serviceAccount.email,
      syncAction: SyncAction.Immediate,
      // Told to the graph rather than inferred there. A consumer that had to
      // work this out from the address would be guessing at a rule this
      // service owns.
      kind: 'service',
      isDisabled: false,
    };
    await this.publish({
      eventType: EventType.NewUserEvent,
      timestamp: Date.now(),
      payload: addedPayload,
    });

    return toView(serviceAccount, orgId);
  }

  /** The org's live account of this name, at whichever of its addresses; `create` tells a taken name by it. */
  async findByName(
    orgId: string,
    slug: string,
  ): Promise<ServiceAccountView | null> {
    const accounts = await getUserRepository().listServiceAccounts(orgId);
    const found = accounts.find(
      (a) => serviceAccountSlugFromEmail(a.email, orgId) === slug,
    );
    return found ? toView(found, orgId) : null;
  }

  async list(orgId: string): Promise<ServiceAccountView[]> {
    const accounts = await getUserRepository().listServiceAccounts(orgId);
    return accounts.map((account) => toView(account, orgId));
  }

  async get(orgId: string, id: string): Promise<ServiceAccountView> {
    return toView(await this.findOrThrow(orgId, id), orgId);
  }

  async update(
    orgId: string,
    id: string,
    input: UpdateServiceAccountInput,
  ): Promise<ServiceAccountView> {
    const account = await this.findOrThrow(orgId, id);
    // Read before anything below mutates it, so the graph is told only when
    // the answer actually moved. Enabling and disabling are written on
    // different paths, and neither alone says whether anything changed.
    const wasDisabled = account.isDisabled === true;

    // Enabling is a conditional write, not an assignment to the document read
    // a moment ago. An account an earlier version was still bringing back when
    // it stopped is disabled for good (`restoreOpId`): its old tokens may never
    // have been revoked, and the auth middleware refuses a disabled account and
    // checks nothing else. Nothing finishes that restore any more, so the way
    // on is a new account.
    if (input.isDisabled === false) {
      const enabled = await getUserRepository().enableServiceAccount(
        orgId,
        account._id,
      );

      if (!enabled) {
        throw userRefusal(
          new ConflictError(
            'This service account was only partly restored. Delete it and create it again.',
          ),
          'restoring',
        );
      }
      auditUserChange('service_account.update', idOf(account), 'enable');
      account.isDisabled = false;
    }

    // Everything else is safe to write unconditionally. Disabling is among
    // them: it only ever removes access, so no race makes it dangerous.
    const changes: Record<string, unknown> = {};
    if (input.fullName !== undefined) {
      account.fullName = input.fullName.trim();
      changes.fullName = account.fullName;
    }
    if (input.description !== undefined) {
      account.description = input.description.trim();
      changes.description = account.description;
    }
    if (input.isDisabled === true) {
      account.isDisabled = true;
      changes.isDisabled = true;
    }

    if (Object.keys(changes).length > 0) {
      const written = await getUserRepository().updateServiceAccount(
        orgId,
        account._id,
        changes,
      );

      // Nothing matched means the account stopped being one between the read
      // at the top of this method and this write — deleted, in practice.
      // Nothing was stored, so there is nothing to tell the graph, and saying
      // it anyway would leave the graph holding a state no database agrees
      // with. On a deleted account that state is what a bound agent is
      // checked against, so it would put a removed identity back in use.
      if (!written) {
        throw userRefusal(
          new NotFoundError('Service account not found'),
          'not_found',
        );
      }
      if ('fullName' in changes || 'description' in changes) {
        auditUserChange('service_account.update', idOf(account), 'profile');
      }
      if (changes.isDisabled === true) {
        auditUserChange('service_account.update', idOf(account), 'disable');
      }
    }

    // Disabling has to reach the tokens this account obtained to act as other
    // people. The ones it holds in its own name stop working on their own,
    // because the middleware refuses a disabled account — but a delegated
    // token names a colleague who is not disabled, so nothing else would stop
    // it before it expired.
    //
    // After the write rather than before: revoking first would leave a window
    // where the account is still enabled and could mint a replacement.
    if (changes.isDisabled === true) {
      await this.tokenRevoker?.revokeDelegatedTokensForServiceAccount(
        orgId,
        idOf(account),
      );
    }

    // Two reasons the graph has to hear about this.
    //
    // It keeps its own copy of the display name, so a rename has to reach it
    // or search results will go on showing the old one.
    //
    // And it has no other way to learn that an account was switched off. The
    // token paths all re-read this collection, but an agent bound to a service
    // account searches as that identity on the graph alone — so without this
    // it would go on reading with the reach of an account an administrator has
    // just switched off. Published on enabling too: a flag written only on the
    // way down would stay set after the account came back.
    //
    // Published whenever the request named `isDisabled`, not only when the
    // stored value moved. If an earlier attempt wrote Mongo and then failed
    // before publishing — token revocation throws, or the broker is down —
    // the account is already disabled by the time the retry arrives, so
    // nothing changed and a check on change alone would publish nothing. The
    // graph would keep an account that is switched off in Mongo, and a bound
    // agent would go on searching with it. The event carries the state rather
    // than a transition, so publishing it twice says the same thing twice.
    const isDisabledNow = account.isDisabled === true;
    const disabledChanged = isDisabledNow !== wasDisabled;
    if (
      input.fullName !== undefined ||
      input.isDisabled !== undefined ||
      disabledChanged
    ) {
      const updatedPayload: UserUpdatedEvent = {
        orgId,
        userId: idOf(account),
        fullName: account.fullName,
        email: account.email,
        // Always sent on this event, so a rename cannot leave the graph
        // holding a stale answer it was never told to update.
        isDisabled: isDisabledNow,
      };
      await this.publish({
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: updatedPayload,
      });
    }

    return toView(account, orgId);
  }

  async remove(orgId: string, id: string, by?: string): Promise<void> {
    const account = await this.findOrThrow(orgId, id, true);
    if (account.isDeleted) return this.finishRemoval(orgId, account, by);

    // CLEANUP-G2: what the account started goes; what others can open moves on, both with the removal
    // below; with no admin to take what it shares nothing is deleted. Only where a delete erases for the org (ADR-OPS-08);
    // otherwise its conversations stay as a release without CLEANUP-G2 kept them.
    const chatHandOver = (await erasureOnDelete(orgId))
      ? this.principalDeletion
      : null;
    await chatHandOver?.assertHandOverPossible(orgId, idOf(account));
    // With the connectors service down the delete fails here, and nothing has changed.
    await this.personalInstances?.assertAnswers?.();

    // Of two deletes at once, one removes and announces the account; the other answers as for a removed one.
    // What it made goes to the admin who removes it: kept with the removal, so a repeated delete by another admin sends
    // the files of a project that moved already to the project's owner.
    const removal = {
      onlyLive: true,
      ...(by === undefined
        ? {}
        : await planHandOver(orgId, idOf(account), { actorUserId: by })),
    };
    const removed = chatHandOver
      ? await chatHandOver.handOverUser(
          orgId,
          idOf(account),
          by ?? idOf(account),
          removal,
        )
      : await getUserRepository().markDeleted(orgId, account._id, removal);
    if (!removed) {
      throw userRefusal(
        new NotFoundError('Service account not found'),
        'not_found',
      );
    }
    auditUserChange('service_account.delete', idOf(account));
    await this.finishRemoval(orgId, removed, by);
  }

  /** What follows the removal; a delete of an account already removed runs it again. */
  private finishRemoval(
    orgId: string,
    account: UserDto,
    by?: string,
  ): Promise<void> {
    const id = idOf(account);
    const { email } = account;
    let heir = account;
    const activeHeir = async (): Promise<string | null> => {
      heir = await withActiveHeir(
        { ...heir, deletedAt: account.deletedAt },
        isReplicaSet(),
      );
      return heir.purge?.heirUserId ?? null;
    };
    return runRemovalSteps(account, [
      // First. One issued after the removal is refused anyway.
      [
        'tokens',
        () => this.tokenRevoker?.revokeAllForServiceAccount(orgId, id),
      ],
      // What the account made goes to the admin who removes it, as a removed person's things do: its projects here, and
      // its knowledge bases, agents and skills by the event below.
      [
        'projects',
        async () => {
          if (by === undefined) return;
          heir = await withProjectsLeft(heir);
          await activeHeir();
          await handOverProjects(heir, isReplicaSet());
          await passOnWithProjects(account, this.principalDeletion);
        },
      ],
      ['modelAccounts', () => this.modelAccounts?.eraseUser(orgId, id)],
      ['memories', () => this.memories?.eraseUser(orgId, id)],
      // An account acts through the API like a person, so stores this build does not know of may hold its data.
      ['extension', () => this.extension?.eraseUser(orgId, id)],
      // An account is an ordinary user record, so it may have added its own actions and MCP servers (main #4324).
      ['instances', () => this.personalInstances?.eraseUser(orgId, id)],
      [
        'groups',
        () =>
          getGroupRepository().removeFromAll(orgId, id, { everyGroup: true }),
      ],
      [
        'event',
        async () => {
          const heirUserId = by === undefined ? null : await activeHeir();
          const now = await getUserRepository().getAny(orgId, id);
          await this.publish(
            userDeletedEvent({ orgId, _id: id, email }, 'delete', {
              heirUserId,
              ...(await projectCollections(orgId, now?.purge)),
            }),
          );
        },
      ],
    ]);
  }

  /**
   * Looks a service account up within one organisation.
   *
   * `kind: 'service'` is part of the query rather than something checked
   * afterwards, so this can never be used to reach a human user's record by
   * passing their id to a service-account route.
   */
  private async findOrThrow(
    orgId: string,
    id: string,
    orRemoved = false,
  ): Promise<UserDto> {
    // An id from another org reads as missing too: tagged, so a probe is audited.
    if (!isValidId(id)) {
      throw userRefusal(
        new NotFoundError('Service account not found'),
        'not_found',
      );
    }
    const users = getUserRepository();
    let account = await users.getServiceAccount(orgId, id);
    if (!account && orRemoved) {
      const any = await users.getAny(orgId, id);
      if (any?.kind === 'service' && any.isDeleted) account = any;
    }
    if (!account) {
      throw userRefusal(
        new NotFoundError('Service account not found'),
        'not_found',
      );
    }
    return account;
  }

  private async publish(event: Event): Promise<void> {
    // `start()` only connects if the producer is not already connected, so it
    // is safe to call. There is deliberately no matching `stop()`: the message
    // producer is a single instance shared with the notification producer, and
    // disconnecting it after each event could break a publication already in
    // flight elsewhere. Its lifecycle belongs to the container that made it.
    await this.eventService.start();
    await this.eventService.publishEvent(event);
  }
}
