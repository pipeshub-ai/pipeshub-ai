import { Types } from 'mongoose';
import { OAuthAccessToken } from '../../../modules/oauth_provider/schema/oauth.access_token.schema';
import { OAuthRefreshToken } from '../../../modules/oauth_provider/schema/oauth.refresh_token.schema';
import { AuthorizationCode } from '../../../modules/oauth_provider/schema/authorization_code.schema';
import { OAuthDeviceCode } from '../../../modules/oauth_provider/schema/oauth.device_code.schema';
import { OAuthAgentRegistration } from '../../../modules/oauth_provider/schema/oauth.agent_registration.schema';
import { mapMongoError } from '../mongo';
import { ConflictError } from '../../errors/http.errors';
import { toPlain } from '../plain';
import type { KnowledgeLimit } from '../../../modules/oauth_provider/types/oauth.types';
import {
  AgentRegistrationStatus,
  OAuthDeviceCodeStatus,
  OWNER_DEACTIVATED,
  OWNER_REMOVED,
  REFRESH_ROTATED,
  REFRESH_REUSE_DETECTED,
  type AccessTokenDto,
  type AgentClaimAttempt,
  type AgentRegistrationDto,
  type NewAgentRegistration,
  type AuthorizationCodeDto,
  type DeviceCodeDto,
  type NewAccessToken,
  type NewAuthorizationCode,
  type NewDeviceCode,
  type NewRefreshToken,
  type OAuthTokenRepository,
  type RefreshTokenDto,
} from './types';

const oid = (id: string): Types.ObjectId => new Types.ObjectId(id);
const liveSince = (): {
  isRevoked: { $eq: boolean };
  expiresAt: { $gt: Date };
} => ({
  isRevoked: { $eq: false },
  expiresAt: { $gt: new Date() },
});

export class MongoOAuthTokenRepository implements OAuthTokenRepository {
  async issueAccess(input: NewAccessToken): Promise<AccessTokenDto> {
    try {
      const stored = await OAuthAccessToken.create({
        tokenHash: input.tokenHash,
        clientId: input.clientId,
        userId: input.userId ? oid(input.userId) : undefined,
        orgId: oid(input.orgId),
        scopes: input.scopes,
        expiresAt: input.expiresAt,
        name: input.name,
        actorUserId:
          input.actorUserId === undefined ? undefined : oid(input.actorUserId),
        knowledgeLimit: input.knowledgeLimit,
        parentRefreshTokenId:
          input.signInId === undefined ? undefined : oid(input.signInId),
      });
      return toPlain<AccessTokenDto>(stored);
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async issueRefresh(input: NewRefreshToken): Promise<RefreshTokenDto> {
    try {
      const stored = await OAuthRefreshToken.create({
        tokenHash: input.tokenHash,
        clientId: input.clientId,
        userId: oid(input.userId),
        orgId: oid(input.orgId),
        scopes: input.scopes,
        expiresAt: input.expiresAt,
        knowledgeLimit: input.knowledgeLimit,
        previousTokenHash: input.signInId,
      });
      return toPlain<RefreshTokenDto>(stored);
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async findRefreshByHash(tokenHash: string): Promise<RefreshTokenDto | null> {
    const stored = await OAuthRefreshToken.findOne({
      tokenHash: { $eq: tokenHash },
    });
    return stored ? toPlain<RefreshTokenDto>(stored) : null;
  }

  async findAccessByHash(tokenHash: string): Promise<AccessTokenDto | null> {
    const stored = await OAuthAccessToken.findOne({
      tokenHash: { $eq: tokenHash },
    });
    return stored ? toPlain<AccessTokenDto>(stored) : null;
  }

  async rotateRefresh(id: string): Promise<boolean> {
    const result = await OAuthRefreshToken.updateOne(
      { _id: oid(id), isRevoked: false },
      {
        $set: {
          isRevoked: true,
          revokedAt: new Date(),
          revokedReason: REFRESH_ROTATED,
        },
      },
    );
    return result.modifiedCount === 1;
  }

  async flagRefreshReplayed(id: string): Promise<void> {
    await OAuthRefreshToken.updateOne(
      { _id: oid(id) },
      { $set: { revokedReason: REFRESH_REUSE_DETECTED } },
    );
  }

  async touchAccessLastUsed(id: string, at: Date): Promise<void> {
    await OAuthAccessToken.updateOne({ _id: oid(id) }, { lastUsedAt: at });
  }

  async revokeAccessByHash(
    tokenHash: string,
    clientId: string,
  ): Promise<boolean> {
    // RFC 7009: the token must have been issued to the requesting client
    const result = await OAuthAccessToken.updateOne(
      {
        tokenHash: { $eq: tokenHash },
        clientId: { $eq: clientId },
        isRevoked: { $eq: false },
      },
      { isRevoked: true, revokedAt: new Date() },
    );
    return result.modifiedCount > 0;
  }

  async revokeRefreshByHash(
    tokenHash: string,
    clientId: string,
  ): Promise<boolean> {
    const result = await OAuthRefreshToken.updateOne(
      {
        tokenHash: { $eq: tokenHash },
        clientId: { $eq: clientId },
        isRevoked: { $eq: false },
      },
      { isRevoked: true, revokedAt: new Date() },
    );
    return result.modifiedCount > 0;
  }

  async revokeIssued(accessHash: string, refreshHash?: string): Promise<void> {
    const revoked = { isRevoked: true, revokedAt: new Date() };
    await Promise.all([
      OAuthAccessToken.updateOne({ tokenHash: { $eq: accessHash } }, revoked),
      refreshHash
        ? OAuthRefreshToken.updateOne(
            { tokenHash: { $eq: refreshHash } },
            revoked,
          )
        : Promise.resolve(),
    ]);
  }

  async revokeRefreshWithoutKnowledgeLimit(clientId: string): Promise<void> {
    await OAuthRefreshToken.updateMany(
      {
        clientId: { $eq: clientId },
        isRevoked: { $eq: false },
        knowledgeLimit: { $exists: false },
      },
      { isRevoked: true, revokedAt: new Date() },
    );
  }

  async revokeAllForClient(clientId: string): Promise<void> {
    await Promise.all([
      OAuthAccessToken.updateMany(
        { clientId: { $eq: clientId }, isRevoked: { $eq: false } },
        { isRevoked: true, revokedAt: new Date() },
      ),
      OAuthRefreshToken.updateMany(
        { clientId: { $eq: clientId }, isRevoked: { $eq: false } },
        { isRevoked: true, revokedAt: new Date() },
      ),
    ]);
  }

  async revokeAllForUser(userId: string, reason?: string): Promise<void> {
    const userObjId = oid(userId);
    const revoked = {
      isRevoked: true,
      revokedAt: new Date(),
      ...(reason === undefined ? {} : { revokedReason: reason }),
    };
    await Promise.all([
      OAuthAccessToken.updateMany(
        { userId: { $eq: userObjId }, isRevoked: { $eq: false } },
        revoked,
      ),
      OAuthRefreshToken.updateMany(
        { userId: { $eq: userObjId }, isRevoked: { $eq: false } },
        revoked,
      ),
    ]);
    if (reason === OWNER_REMOVED) {
      await OAuthAccessToken.updateMany(
        {
          userId: { $eq: userObjId },
          isRevoked: { $eq: true },
          revokedReason: { $eq: OWNER_DEACTIVATED },
        },
        { revokedReason: OWNER_REMOVED },
      );
    }
  }

  async deleteRevokedAccessForUser(
    orgId: string,
    userId: string,
  ): Promise<number> {
    const { deletedCount } = await OAuthAccessToken.deleteMany({
      orgId: { $eq: oid(orgId) },
      userId: { $eq: oid(userId) },
      isRevoked: { $eq: true },
    });
    return deletedCount;
  }

  async revokeAllForClientUser(
    clientId: string,
    userId: string,
  ): Promise<void> {
    const userObjId = oid(userId);
    await Promise.all([
      OAuthAccessToken.updateMany(
        {
          clientId: { $eq: clientId },
          userId: { $eq: userObjId },
          isRevoked: { $eq: false },
        },
        { isRevoked: true, revokedAt: new Date() },
      ),
      OAuthRefreshToken.updateMany(
        {
          clientId: { $eq: clientId },
          userId: { $eq: userObjId },
          isRevoked: { $eq: false },
        },
        { isRevoked: true, revokedAt: new Date() },
      ),
    ]);
  }

  async revokeAllForClientUserBecause(
    clientId: string,
    userId: string,
    reason: string,
  ): Promise<void> {
    const userObjId = oid(userId);
    await Promise.all([
      OAuthAccessToken.updateMany(
        { clientId: { $eq: clientId }, userId: userObjId, isRevoked: false },
        { isRevoked: true, revokedAt: new Date(), revokedReason: reason },
      ),
      OAuthRefreshToken.updateMany(
        { clientId: { $eq: clientId }, userId: userObjId, isRevoked: false },
        { isRevoked: true, revokedAt: new Date(), revokedReason: reason },
      ),
    ]);
  }

  async revokeSignInBecause(
    clientId: string,
    userId: string,
    signInId: string,
    reason: string,
  ): Promise<void> {
    const held = {
      clientId: { $eq: clientId },
      userId: oid(userId),
      isRevoked: false,
    };
    const revoked = {
      isRevoked: true,
      revokedAt: new Date(),
      revokedReason: reason,
    };
    await Promise.all([
      OAuthAccessToken.updateMany(
        { ...held, parentRefreshTokenId: oid(signInId) },
        revoked,
      ),
      OAuthRefreshToken.updateMany(
        { ...held, previousTokenHash: { $eq: signInId } },
        revoked,
      ),
    ]);
  }

  async revokeDelegatedForActor(
    actorUserId: string,
    revokedBy: string | undefined,
    reason: string,
  ): Promise<number> {
    const result = await OAuthAccessToken.updateMany(
      { actorUserId: oid(actorUserId), isRevoked: false },
      {
        $set: {
          isRevoked: true,
          revokedAt: new Date(),
          revokedReason: reason,
          ...(revokedBy === undefined ? {} : { revokedBy: oid(revokedBy) }),
        },
      },
    );
    return result.modifiedCount;
  }

  async revokeAccessById(
    id: string,
    clientId: string,
    userId: string,
    revokedBy: string,
    reason?: string,
  ): Promise<boolean> {
    // A malformed id would otherwise throw a BSONError out of the ObjectId
    // constructor; treat it like "not found".
    if (!Types.ObjectId.isValid(id)) {
      return false;
    }
    const result = await OAuthAccessToken.updateOne(
      {
        _id: { $eq: oid(id) },
        clientId: { $eq: clientId },
        userId: { $eq: oid(userId) },
        isRevoked: { $eq: false },
      },
      {
        isRevoked: true,
        revokedAt: new Date(),
        revokedBy: oid(revokedBy),
        revokedReason: reason,
      },
    );
    return result.modifiedCount > 0;
  }

  async setAccessKnowledgeLimit(
    id: string,
    clientId: string,
    userId: string,
    limit: KnowledgeLimit | null,
  ): Promise<AccessTokenDto | null> {
    if (!Types.ObjectId.isValid(id) || !Types.ObjectId.isValid(userId)) {
      return null;
    }
    const updated = await OAuthAccessToken.findOneAndUpdate(
      {
        _id: { $eq: oid(id) },
        clientId: { $eq: clientId },
        userId: { $eq: oid(userId) },
        isRevoked: { $eq: false },
        expiresAt: { $gt: new Date() },
      },
      limit
        ? {
            $set: {
              knowledgeLimit: {
                apps: [...limit.apps],
                recordGroups: [...limit.recordGroups],
                records: [...limit.records],
              },
            },
          }
        : { $unset: { knowledgeLimit: 1 } },
      { returnDocument: 'after' },
    );
    return updated ? toPlain<AccessTokenDto>(updated) : null;
  }

  async revokeAccessByIdForClient(
    id: string,
    clientId: string,
    revokedBy: string,
    reason?: string,
  ): Promise<boolean> {
    if (!Types.ObjectId.isValid(id)) {
      return false;
    }
    const result = await OAuthAccessToken.updateOne(
      {
        _id: { $eq: oid(id) },
        clientId: { $eq: clientId },
        isRevoked: { $eq: false },
      },
      {
        isRevoked: true,
        revokedAt: new Date(),
        revokedBy: oid(revokedBy),
        revokedReason: reason,
      },
    );
    if (result.modifiedCount > 0) return true;
    const cleared = await OAuthAccessToken.updateOne(
      {
        _id: { $eq: oid(id) },
        clientId: { $eq: clientId },
        isRevoked: { $eq: true },
        revokedReason: { $eq: OWNER_REMOVED },
      },
      {
        $set: {
          revokedBy: oid(revokedBy),
          ...(reason === undefined ? {} : { revokedReason: reason }),
        },
        ...(reason === undefined ? { $unset: { revokedReason: 1 } } : {}),
      },
    );
    return cleared.modifiedCount > 0;
  }

  async listLiveForClient(
    clientId: string,
    limit: number,
  ): Promise<{ access: AccessTokenDto[]; refresh: RefreshTokenDto[] }> {
    const [access, refresh] = await Promise.all([
      OAuthAccessToken.find({ clientId: { $eq: clientId }, ...liveSince() })
        .sort({ createdAt: -1, _id: -1 })
        .limit(limit)
        .exec(),
      OAuthRefreshToken.find({ clientId: { $eq: clientId }, ...liveSince() })
        .sort({ createdAt: -1, _id: -1 })
        .limit(limit)
        .exec(),
    ]);
    return {
      access: access.map((t) => toPlain<AccessTokenDto>(t)),
      refresh: refresh.map((t) => toPlain<RefreshTokenDto>(t)),
    };
  }

  async listLiveAccessForUser(
    clientId: string,
    userId: string,
    limit: number,
  ): Promise<AccessTokenDto[]> {
    const tokens = await OAuthAccessToken.find({
      clientId: { $eq: clientId },
      userId: { $eq: oid(userId) },
      ...liveSince(),
    })
      .sort({ createdAt: -1, _id: -1 })
      .limit(limit)
      .exec();
    return tokens.map((t) => toPlain<AccessTokenDto>(t));
  }

  countLiveAccessForUser(clientId: string, userId: string): Promise<number> {
    return OAuthAccessToken.countDocuments({
      clientId: { $eq: clientId },
      userId: { $eq: oid(userId) },
      ...liveSince(),
    }).exec();
  }

  async listAccessForClientPage(
    clientId: string,
    page: number,
    limit: number,
  ): Promise<{ rows: AccessTokenDto[]; total: number }> {
    const filter = {
      clientId: { $eq: clientId },
      expiresAt: { $gt: new Date() },
      $or: [
        { isRevoked: { $eq: false } },
        { revokedReason: { $eq: OWNER_REMOVED } },
      ],
    };
    const [tokens, total] = await Promise.all([
      OAuthAccessToken.find(filter)
        .sort({ createdAt: -1, _id: -1 })
        .skip((page - 1) * limit)
        .limit(limit)
        .exec(),
      OAuthAccessToken.countDocuments(filter),
    ]);
    return { rows: tokens.map((t) => toPlain<AccessTokenDto>(t)), total };
  }

  async createCode(input: NewAuthorizationCode): Promise<void> {
    try {
      await AuthorizationCode.create({
        ...input,
        userId: oid(input.userId),
        orgId: oid(input.orgId),
      });
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async findCode(
    code: string,
    clientId: string,
  ): Promise<AuthorizationCodeDto | null> {
    const authCode = await AuthorizationCode.findOne({
      code: { $eq: code },
      clientId: { $eq: clientId },
    });
    return authCode ? toPlain<AuthorizationCodeDto>(authCode) : null;
  }

  async consumeCode(code: string, clientId: string): Promise<boolean> {
    const result = await AuthorizationCode.updateOne(
      {
        code: { $eq: code },
        clientId: { $eq: clientId },
        isUsed: false,
        expiresAt: { $gte: new Date() },
      },
      { $set: { isUsed: true, usedAt: new Date() } },
    );
    return result.modifiedCount === 1;
  }

  async flagCodeReplayed(code: string, clientId: string): Promise<void> {
    await AuthorizationCode.updateOne(
      { code: { $eq: code }, clientId: { $eq: clientId } },
      { $set: { replayedAt: new Date() } },
    );
  }

  async deleteCode(id: string): Promise<void> {
    await AuthorizationCode.deleteOne({ _id: oid(id) });
  }

  async deleteExpiredCodes(): Promise<number> {
    const result = await AuthorizationCode.deleteMany({
      $or: [{ expiresAt: { $lt: new Date() } }, { isUsed: true }],
    });
    return result.deletedCount;
  }

  async deleteUnusedCodesForUser(userId: string): Promise<void> {
    await AuthorizationCode.deleteMany({ userId: oid(userId), isUsed: false });
  }

  async deleteUnusedCodesForClient(clientId: string): Promise<void> {
    await AuthorizationCode.deleteMany({
      clientId: { $eq: clientId },
      isUsed: false,
    });
  }

  async hasGrantRowsSince(clientId: string, since: Date): Promise<boolean> {
    const filter = {
      clientId: { $eq: clientId },
      $or: [{ expiresAt: { $gt: new Date() } }, { createdAt: { $gt: since } }],
    };
    const found = await Promise.all([
      OAuthAccessToken.exists(filter),
      OAuthRefreshToken.exists(filter),
      AuthorizationCode.exists(filter),
      OAuthDeviceCode.exists(filter),
    ]);
    return found.some((f) => f !== null);
  }

  async createDevice(input: NewDeviceCode): Promise<void> {
    try {
      await OAuthDeviceCode.create({
        ...input,
        status: OAuthDeviceCodeStatus.PENDING,
      });
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  async findDeviceByUserCode(userCode: string): Promise<DeviceCodeDto | null> {
    const record = await OAuthDeviceCode.findOne({ userCode });
    return record ? toPlain<DeviceCodeDto>(record) : null;
  }

  async findDeviceByHash(
    deviceCodeHash: string,
    clientId: string,
  ): Promise<DeviceCodeDto | null> {
    const record = await OAuthDeviceCode.findOne({
      deviceCodeHash: { $eq: deviceCodeHash },
      clientId: { $eq: clientId },
    });
    return record ? toPlain<DeviceCodeDto>(record) : null;
  }

  async decideDevice(
    id: string,
    decision:
      | { status: OAuthDeviceCodeStatus.DENIED }
      | {
          status: OAuthDeviceCodeStatus.APPROVED;
          userId: string;
          orgId: string;
        },
  ): Promise<void> {
    if (decision.status !== OAuthDeviceCodeStatus.APPROVED) {
      // A denial leaves an approved request as it is, as on PostgreSQL, and says so rather than report a denial that never happened.
      const denied = await OAuthDeviceCode.updateOne(
        {
          _id: oid(id),
          status: {
            $in: [OAuthDeviceCodeStatus.PENDING, OAuthDeviceCodeStatus.DENIED],
          },
        },
        { $set: { status: decision.status } },
      );
      if (denied.matchedCount !== 1)
        throw new ConflictError(
          'This device authorization can no longer be denied.',
        );
      return;
    }
    const approver = {
      status: OAuthDeviceCodeStatus.APPROVED,
      userId: oid(decision.userId),
      orgId: oid(decision.orgId),
    };
    // Only a pending request, or one this person already approved (a repeated confirm): a decided request stays decided.
    const approved = await OAuthDeviceCode.updateOne(
      {
        _id: oid(id),
        $or: [{ status: OAuthDeviceCodeStatus.PENDING }, approver],
      },
      { $set: approver },
    );
    if (approved.matchedCount !== 1)
      throw new ConflictError(
        'This device authorization can no longer be approved.',
      );
  }

  async recordDevicePoll(id: string, at: Date): Promise<void> {
    await OAuthDeviceCode.updateOne(
      { _id: oid(id) },
      { $set: { lastPolledAt: at } },
    );
  }

  async claimApprovedDevice(id: string): Promise<DeviceCodeDto | null> {
    const claimed = await OAuthDeviceCode.findOneAndDelete({
      _id: oid(id),
      status: OAuthDeviceCodeStatus.APPROVED,
      expiresAt: { $gt: new Date() },
    });
    return claimed ? toPlain<DeviceCodeDto>(claimed) : null;
  }

  // ---- agent registrations ----------------------------------------------------------------------------------------------
  async createAgentRegistration(
    input: NewAgentRegistration,
  ): Promise<AgentRegistrationDto> {
    try {
      const stored = await OAuthAgentRegistration.create(input);
      return toPlain<AgentRegistrationDto>(stored);
    } catch (error) {
      throw mapMongoError(error);
    }
  }

  private async findAgentRegistration(
    filter: Record<string, unknown>,
  ): Promise<AgentRegistrationDto | null> {
    const record = await OAuthAgentRegistration.findOne(filter);
    return record ? toPlain<AgentRegistrationDto>(record) : null;
  }

  async findAgentRegistrationById(
    id: string,
  ): Promise<AgentRegistrationDto | null> {
    return Types.ObjectId.isValid(id)
      ? this.findAgentRegistration({ _id: oid(id) })
      : null;
  }

  findAgentRegistrationByClaimHash(
    hash: string,
  ): Promise<AgentRegistrationDto | null> {
    return this.findAgentRegistration({ claimTokenHash: { $eq: hash } });
  }

  findAgentRegistrationByAttemptHash(
    hash: string,
  ): Promise<AgentRegistrationDto | null> {
    return this.findAgentRegistration({ attemptTokenHash: { $eq: hash } });
  }

  async startAgentClaimAttempt(
    id: string,
    attempt: AgentClaimAttempt,
  ): Promise<boolean> {
    const r = await OAuthAgentRegistration.updateOne(
      { _id: oid(id), status: AgentRegistrationStatus.PENDING },
      { $set: { ...attempt, failedAttempts: 0 } },
    );
    return r.modifiedCount === 1;
  }

  async recordAgentFailedAttempt(id: string, max: number): Promise<void> {
    const next = { $add: ['$failedAttempts', 1] };
    await OAuthAgentRegistration.updateOne(
      { _id: oid(id), status: AgentRegistrationStatus.PENDING },
      [
        {
          $set: {
            failedAttempts: next,
            status: {
              $cond: [
                { $gte: [next, max] },
                AgentRegistrationStatus.EXPIRED,
                '$status',
              ],
            },
          },
        },
      ],
      { updatePipeline: true },
    );
  }

  async recordAgentPoll(id: string, at: Date): Promise<void> {
    await OAuthAgentRegistration.updateOne(
      { _id: oid(id) },
      { $set: { lastPolledAt: at } },
    );
  }

  async decideAgentRegistration(
    id: string,
    decision:
      | { status: AgentRegistrationStatus.REVOKED }
      | {
          status: AgentRegistrationStatus.CLAIMED;
          userId: string;
          orgId: string;
          scopes: string[];
        },
  ): Promise<boolean> {
    const r = await OAuthAgentRegistration.updateOne(
      { _id: oid(id), status: AgentRegistrationStatus.PENDING },
      {
        $set:
          decision.status === AgentRegistrationStatus.CLAIMED
            ? {
                status: decision.status,
                claimedUserId: oid(decision.userId),
                claimedOrgId: oid(decision.orgId),
                approvedScopes: decision.scopes,
              }
            : { status: decision.status },
      },
    );
    return r.modifiedCount === 1;
  }

  async consumeAgentRegistration(
    id: string,
    purgeAt: Date,
  ): Promise<AgentRegistrationDto | null> {
    const row = await OAuthAgentRegistration.findOneAndUpdate(
      { _id: oid(id), status: AgentRegistrationStatus.CLAIMED },
      { $set: { status: AgentRegistrationStatus.CONSUMED, purgeAt } },
      { returnDocument: 'after' },
    );
    return row ? toPlain<AgentRegistrationDto>(row) : null;
  }

  async listAgentRegistrationsForUser(
    userId: string,
  ): Promise<AgentRegistrationDto[]> {
    if (!Types.ObjectId.isValid(userId)) return [];
    const rows = await OAuthAgentRegistration.find({
      claimedUserId: oid(userId),
      status: {
        $in: [
          AgentRegistrationStatus.CLAIMED,
          AgentRegistrationStatus.CONSUMED,
        ],
      },
    }).sort({ createdAt: -1 });
    return rows.map((r) => toPlain<AgentRegistrationDto>(r));
  }

  async revokeAgentRegistration(id: string, userId?: string): Promise<boolean> {
    if (!Types.ObjectId.isValid(id)) return false;
    if (userId !== undefined && !Types.ObjectId.isValid(userId)) return false;
    const r = await OAuthAgentRegistration.updateOne(
      {
        _id: oid(id),
        ...(userId !== undefined ? { claimedUserId: oid(userId) } : {}),
        status: {
          $in: [
            AgentRegistrationStatus.CLAIMED,
            AgentRegistrationStatus.CONSUMED,
          ],
        },
      },
      { $set: { status: AgentRegistrationStatus.REVOKED } },
    );
    return r.modifiedCount === 1;
  }

  async revokeAgentRegistrationsForUser(userId: string): Promise<void> {
    await OAuthAgentRegistration.updateMany(
      {
        claimedUserId: oid(userId),
        status: {
          $in: [
            AgentRegistrationStatus.CLAIMED,
            AgentRegistrationStatus.CONSUMED,
          ],
        },
      },
      { $set: { status: AgentRegistrationStatus.REVOKED } },
    );
  }

  async revokeAllAgentRegistrations(): Promise<void> {
    await OAuthAgentRegistration.updateMany(
      {
        status: {
          $in: [
            AgentRegistrationStatus.CLAIMED,
            AgentRegistrationStatus.CONSUMED,
          ],
        },
      },
      { $set: { status: AgentRegistrationStatus.REVOKED } },
    );
  }
}
