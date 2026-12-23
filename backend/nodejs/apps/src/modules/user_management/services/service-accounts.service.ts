import { injectable, inject, optional } from 'inversify';
import { erasureOnDelete } from '../../agent-harness/config';
import {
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
import { randomUUID } from 'crypto';
import { getUserRepository } from '../../../libs/repositories/user';
import type { UserDto } from '../../../libs/repositories/user';
import { getGroupRepository } from '../../../libs/repositories/group';
import { UniqueConstraintError } from '../../../libs/repositories/errors';
import { isValidId } from '../../../libs/repositories/ids';
import {
  BadRequestError,
  ConflictError,
  InternalServerError,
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
  runRemovalSteps,
  transferProjects,
  userDeletedEvent,
} from './user-lifecycle.service';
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
   * deleted account — revocation is what makes that survive a restore.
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

    const email = buildServiceAccountEmail(slug, orgId);

    // Deliberately not filtered by isDeleted. Deleting a service account only
    // marks the row, and email stays uniquely indexed across the whole
    // collection, so a lookup that skipped deleted rows would report the name
    // as free and then fail on the index — a 500 for what is really "this
    // name is in use" or "this name is being reused".
    const existing = await getUserRepository().getByEmail(email);

    if (existing) {
      // Only this organisation's own deleted service account may be brought
      // back. Email uniqueness is global, so the row holding this address
      // need not belong here: another organisation could have invited a
      // person at it and then deleted them. Restoring that row would undelete
      // someone else's tenant's user and announce it to the graph under this
      // organisation's id. Anything that is not ours, not a service account,
      // or not deleted is simply a name in use.
      const isOurDeletedServiceAccount =
        existing.isDeleted === true &&
        existing.kind === 'service' &&
        existing.orgId === orgId;

      if (!isOurDeletedServiceAccount) {
        throw userRefusal(
          new ConflictError(`A service account named "${slug}" already exists`),
          'name_taken',
        );
      }
      return await this.restore(existing, orgId, slug, input);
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
      if (error instanceof UniqueConstraintError) {
        throw userRefusal(
          new ConflictError(`A service account named "${slug}" already exists`),
          'name_taken',
        );
      }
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

  /**
   * Brings back a previously deleted service account under the same name.
   *
   * The row is reused rather than a new one created, because the address is
   * uniquely indexed and the graph node is keyed by it: publishing userAdded
   * for this address makes the consumer reactivate the node it already has.
   * Creating a second row would leave the first holding that address forever
   * and the name permanently unusable.
   *
   * Every field is reset from the new request, so nothing of the old account
   * survives except its identity. It comes back enabled and not deleted.
   */
  private async restore(
    existing: UserDto,
    orgId: string,
    slug: string,
    input: CreateServiceAccountInput,
  ): Promise<ServiceAccountView> {
    // Checked before anything is written. The application supplies a revoker
    // at startup, so its absence means something is wrong rather than that
    // there is nothing to revoke, and restoring an identity whose old
    // credentials might still work is not a guess worth making.
    if (!this.tokenRevoker) {
      throw new InternalServerError(
        'Cannot restore a service account without the token revoker',
      );
    }

    // Identifies this attempt, so the steps that finish or undo it cannot act
    // on somebody else's.
    const restoreOpId = randomUUID();

    // One conditional update rather than read-then-save, because two
    // administrators can reach here with the same deleted document in hand.
    // Mongoose's version key does not guard scalar assignments, so both saves
    // would succeed, both would publish userAdded, and the later would
    // overwrite the earlier one's details. Making `isDeleted: true` part of
    // the query means the transition happens once: the first request restores
    // the record, and the second matches nothing.
    // One conditional update rather than read-then-save, because two
    // administrators can reach here with the same deleted document in hand.
    // Making `isDeleted: true` part of the query means the transition happens
    // once: the first request restores the record, and the second matches
    // nothing. Restored disabled, and enabled only once the old tokens are
    // gone: clearing isDeleted is what makes this account's tokens acceptable
    // again, so doing that before revoking would let a pre-deletion credential
    // authorise a request.
    const restored = await getUserRepository().restoreServiceAccount(
      orgId,
      existing._id,
      {
        fullName: input.fullName.trim(),
        description: input.description?.trim(),
        restoreOpId,
        role: SERVICE_ACCOUNT_ROLE,
      },
    );

    if (!restored) {
      throw userRefusal(
        new ConflictError(`A service account named "${slug}" already exists`),
        'name_taken',
      );
    }

    // Only the request that won the update above revokes. Revoking before it
    // would mean the loser of a race — a request that restores nothing and
    // returns a conflict — destroying tokens the winner's client had already
    // minted from its own success.
    try {
      await this.tokenRevoker.revokeAllForServiceAccount(orgId, idOf(restored));
    } catch (error) {
      // Put it back, but only if this attempt is still the one in progress.
      // Matching on the marker as well as the id means a restore that failed
      // slowly cannot delete an account that has since been deleted,
      // recreated and restored by somebody else.
      await getUserRepository().abortServiceAccountRestore(
        restored._id,
        restoreOpId,
      );
      throw error;
    }

    // The old credentials are gone, so the account can now be used.
    //
    // `isDeleted: false` is part of the match, not just the marker. `remove`
    // does not clear the marker, so a delete landing between the revoke above
    // and this update would otherwise still match — re-enabling a deleted
    // account, adding it back to every group, announcing it to the permission
    // graph and returning 201 for a row that no longer exists.
    const finished = await getUserRepository().finishServiceAccountRestore(
      restored._id,
      restoreOpId,
    );

    // Nothing matched, so something else has moved this account on while the
    // restore was in flight. Carrying on with the document read earlier would
    // mean describing a state that is no longer true — and doing the group
    // and event work for it. Stop instead.
    if (!finished) {
      throw new ConflictError(
        `The service account "${slug}" changed while it was being restored`,
      );
    }
    auditUserChange('service_account.create', idOf(finished), 'restore');

    await getGroupRepository().addToEveryone(orgId, finished._id);

    const addedPayload: UserAddedEvent = {
      orgId,
      userId: idOf(finished),
      fullName: finished.fullName,
      email: finished.email,
      syncAction: SyncAction.Immediate,
      kind: 'service',
      // Mongo was switched back on a few lines above. Saying so explicitly is
      // what stops a disable, delete and restore coming back enabled here and
      // still switched off on the graph.
      isDisabled: false,
    };
    await this.publish({
      eventType: EventType.NewUserEvent,
      timestamp: Date.now(),
      payload: addedPayload,
    });

    return toView(finished, orgId);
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
    // a moment ago. While a restore is in flight the account is deliberately
    // disabled, because that is the only thing standing between a credential
    // issued before its deletion and the auth middleware, which refuses a
    // disabled account and checks nothing else. This endpoint is admin plus
    // user:write, so without the condition a second request arriving during
    // revocation would switch the account on with those tokens still live —
    // and the version key does not guard a scalar, so a save would simply
    // overwrite the guard.
    if (input.isDisabled === false) {
      const enabled = await getUserRepository().enableServiceAccount(
        orgId,
        account._id,
      );

      if (!enabled) {
        throw userRefusal(
          new ConflictError(
            'This service account is being restored. Try again once that has finished.',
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

    // CLEANUP-G2: what the account started goes; what it shares with people moves to an admin, both with the removal
    // below; with no admin to take it nothing is deleted. Only where a delete erases for the org (ADR-OPS-08);
    // otherwise its conversations stay as a release without CLEANUP-G2 kept them.
    const chatHandOver = (await erasureOnDelete(orgId))
      ? this.principalDeletion
      : null;
    await chatHandOver?.assertHandOverPossible(orgId, idOf(account));
    // With the connectors service down the delete fails here, and nothing has changed.
    await this.personalInstances?.assertAnswers?.();

    // Of two deletes at once, one removes and announces the account; the other answers as for a removed one.
    const removal = { onlyLive: true };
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
    return runRemovalSteps(account, [
      // First. One issued after the removal is refused anyway, and a restore ends them all again.
      [
        'tokens',
        () => this.tokenRevoker?.revokeAllForServiceAccount(orgId, id),
      ],
      // What the account made goes to the admin who removes it, as a removed person's things do: its projects here, and
      // its knowledge bases, agents and skills by the event below. No restore gives them back.
      [
        'projects',
        () => (by === undefined ? [] : transferProjects(orgId, id, by)),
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
        () =>
          this.publish(
            userDeletedEvent({ orgId, _id: id, email }, 'delete', {
              heirUserId: by ?? null,
            }),
          ),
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
