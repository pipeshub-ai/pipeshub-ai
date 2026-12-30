import { NextFunction, Response } from 'express';
import { z, ZodError } from 'zod';
import { BadRequestError } from '../../../libs/errors/http.errors';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { HarnessAuthority } from '../application/harness-authority';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from '../application/harness-log';
import { MemoryService } from '../application/memory-service';
import {
  MAX_PACKET_KEYS,
  PACKET_VIA,
  type MemoryPacketService,
} from '../application/memory-packet';
import { AttemptClaims } from '../domain/authority';
import {
  HarnessUnauthorizedError,
  HarnessUnavailableError,
} from '../domain/errors';
import { HarnessAttemptRequest, logAuthorityRefusal } from './internal-auth';
import { attemptClaims, transportError } from './internal-controller';

const boundedId = z.string().min(1).max(256);
const runParams = z.object({ runId: boundedId });
const attempt = {
  attemptId: boundedId,
  fence: z.coerce.number().int().nonnegative(),
};

export const recallMemoriesSchema = z.object({
  params: runParams,
  // Memory v2 F: the after-turn pass reads what the person has, not what may be served, so a failed withdrawal scan
  // does not cost the turn its proposals. A worker mode, not an authority boundary: both modes give the run's own
  // person's memories to the attempt's worker-only credential, and the worker gives `known` to no model of the run.
  query: z.object({ ...attempt, known: z.literal('true').optional() }).strict(),
});

/** ADR-MEM-03 D3: a run's model looking a memory up in its own words. */
export const searchMemoriesSchema = z.object({
  params: runParams,
  query: z
    .object({ ...attempt, q: z.string().trim().min(1).max(500) })
    .strict(),
});

/** Memory v2 B1: the passages the worker's memory index found for the run's request, to be gated; none: a probe. */
export const memoryPacketSchema = z.object({
  params: runParams,
  body: z
    .object({
      ...attempt,
      contentKeys: z.array(z.string().min(1).max(128)).max(MAX_PACKET_KEYS),
      via: z.enum(PACKET_VIA).optional(),
    })
    .strict(),
});

export const proposeMemorySchema = z.object({
  params: runParams,
  body: z
    .object({
      ...attempt,
      content: z.string().min(1).max(2000),
      kind: z.string().min(1).max(32),
      scope: z.string().min(1).max(32),
      replaces: z.string().min(1).max(128).nullable().optional(),
    })
    .strict(),
});

const memoryParams = runParams.extend({ memoryId: boundedId });

/** ADR-MEM-04 D1: whether the run may ask its person to forget a memory, before the card is shown. */
export const forgettableMemorySchema = z.object({
  params: memoryParams,
  query: z.object(attempt).strict(),
});

/** ADR-MEM-04 D3: forget a memory on the person's own approval of the call (its interaction and call digest). */
export const forgetMemorySchema = z.object({
  params: memoryParams,
  body: z
    .object({
      ...attempt,
      interactionId: boundedId,
      callArgsDigest: z.string().regex(/^sha256:[0-9a-f]{64}$/),
      calledAs: boundedId.optional(),
    })
    .strict(),
});

type Handler = (
  req: HarnessAttemptRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

/**
 * Worker routes of governed memory (P7.3), attempt token only: the run's
 * pinned memories, and the proposals its model makes. The run is the token's;
 * nothing in a request names another run, actor or org.
 */
export class AgentHarnessMemoryController {
  constructor(
    private readonly memories: MemoryService,
    private readonly authority: HarnessAuthority,
    private readonly logger: HarnessLogger = silentHarnessLogger,
    private readonly packets: MemoryPacketService | null = null,
  ) {}

  /** Memory v2 B1: served only while this Node names `memory_packet` on its claims, which needs the service bound. */
  packet = this.handle(async (claims, req) => {
    const { body } = memoryPacketSchema.parse(req);
    const { contentKeys, via, ...fenced } = body;
    await this.authority.authorizeAttempt(claims, fenced);
    if (this.packets === null) {
      throw new HarnessUnavailableError('The memory packet is not served here');
    }
    return this.packets.serve(
      claims.orgId,
      claims.runId,
      contentKeys,
      via ?? 'push',
    );
  });

  recall = this.handle(async (claims, req) => {
    const { query } = recallMemoriesSchema.parse(req);
    const { known, ...fenced } = query;
    await this.authority.authorizeAttempt(claims, fenced);
    const [memories, proposed] = await Promise.all([
      this.memories.recallForRun(claims.orgId, claims.runId, {
        known: known !== undefined,
      }),
      this.memories.proposedInTurn(claims.orgId, claims.runId),
    ]);
    return { memories, proposed };
  });

  search = this.handle(async (claims, req) => {
    const { query } = searchMemoriesSchema.parse(req);
    const { q, ...fenced } = query;
    await this.authority.authorizeAttempt(claims, fenced);
    return {
      memories: await this.memories.searchForRun(claims.orgId, claims.runId, q),
    };
  });

  propose = this.handle(async (claims, req) => {
    const { body } = proposeMemorySchema.parse(req);
    await this.authority.authorizeAttempt(claims, body);
    return this.memories.propose(claims.orgId, claims.runId, {
      content: body.content,
      kind: body.kind,
      scope: body.scope,
      ...(body.replaces !== undefined ? { replaces: body.replaces } : {}),
    });
  });

  forgettable = this.handle(async (claims, req) => {
    const { params, query } = forgettableMemorySchema.parse(req);
    await this.authority.authorizeAttempt(claims, query);
    return this.memories.forgettableForRun(
      claims.orgId,
      claims.runId,
      params.memoryId,
    );
  });

  forget = this.handle(async (claims, req) => {
    const { params, body } = forgetMemorySchema.parse(req);
    const { interactionId, callArgsDigest, calledAs, ...fenced } = body;
    await this.authority.authorizeAttempt(claims, fenced);
    return this.memories.forgetForRun(
      claims.orgId,
      claims.runId,
      params.memoryId,
      {
        interactionId,
        callArgsDigest,
        ...(calledAs !== undefined ? { calledAs } : {}),
      },
    );
  });

  private handle(
    work: (
      claims: AttemptClaims,
      req: HarnessAttemptRequest,
    ) => Promise<unknown>,
  ): Handler {
    return async (req, res, next) => {
      try {
        res.status(HTTP_STATUS.OK).json(await work(attemptClaims(req), req));
      } catch (error) {
        next(this.refused(req, error));
      }
    };
  }

  private refused(req: HarnessAttemptRequest, error: unknown): unknown {
    if (error instanceof HarnessUnauthorizedError) {
      logAuthorityRefusal(this.logger, req, error);
    }
    if (error instanceof ZodError) {
      this.logger.warn(
        'memory.refused',
        harnessLogMeta('memory.refused', {
          orgId: req.harnessAttempt?.orgId,
          runId: req.harnessAttempt?.runId,
          reason: 'invalid_request',
        }),
      );
      return new BadRequestError('Invalid memory request');
    }
    return transportError(error);
  }
}
