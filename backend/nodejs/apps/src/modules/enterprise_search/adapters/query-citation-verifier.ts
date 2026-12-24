import { z } from 'zod/v3';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import {
  CITATION_VERIFICATION_STATUSES,
  VERIFICATION_POLICY_MODES,
  VERIFICATION_STEPS,
  type CheckedCitationResult,
} from '../../../libs/repositories/citation-verification';
import type { ArtifactEraserConfig } from './harness-artifact-eraser';
import type { CitationBlockFill } from '../../../libs/repositories/conversation/types';

const TOKEN_TTL = '5m';
/** Citations one request carries at most: the query service's own bound (`MAX_CITATIONS_PER_REQUEST`). */
export const CITATIONS_PER_REQUEST = 100;
export const VERIFY_TIMEOUT_MS = 10_000;

/** A citation as the verifier reads it: the shared citation object's references (design 3.12), never its text. */
export type VerifierCitation = { citationId: string } & Record<string, unknown>;

export interface CitationVerifierPort {
  /** One result per citation the verifier checks; throws when the query service does not answer. */
  verify(
    orgId: string,
    citations: readonly VerifierCitation[],
    signal?: AbortSignal,
  ): Promise<CheckedCitationResult[]>;
}

const resultSchema = z
  .object({
    citationId: z.string().min(1).max(256),
    // `unverified` is a row's state before any check, never a result.
    status: z
      .enum(CITATION_VERIFICATION_STATUSES)
      .refine((status) => status !== 'unverified'),
    verifiedRevision: z.string().max(1024).nullable(),
    checks: z.array(
      z.object({ step: z.enum(VERIFICATION_STEPS), passed: z.boolean() }),
    ),
    policy: z.object({
      mode: z.enum(VERIFICATION_POLICY_MODES),
      maxAgeMs: z.number().int().nonnegative().nullable(),
    }),
    // The row the check started from, as sent (`verificationBasis`): the write lands only on that row.
    basis: z.object({
      version: z.number().int().nonnegative(),
      status: z.enum(CITATION_VERIFICATION_STATUSES),
      verifiedRevision: z.string().max(1024).nullable(),
      lastVerifiedAt: z.string().datetime().nullable(),
    }),
  })
  .strip();
const answerSchema = z.object({ results: z.array(resultSchema) }).strip();
const foundSchema = z
  .object({
    found: z.array(
      z
        .object({
          citationId: z.string().min(1).max(256),
          blockId: z.string().min(1).max(1024),
          blockHash: z.string().max(300).optional(),
        })
        .strip(),
    ),
  })
  .strip();

/** The citation backfill's read (MEM-V2-CIT-5): the blocks older answer citations name by position and text. */
export interface CitationBlockLocatorPort {
  /** One entry per citation whose block was found; throws when the query service does not answer. */
  locateBlocks(
    orgId: string,
    citations: readonly VerifierCitation[],
  ): Promise<CitationBlockFill[]>;
}

/**
 * The query service's citation verifier (MEM-V2-CIT-3b): a service token scoped `citation:verify` whose org is the
 * citations' org, so the verifier reads that org's records only.
 */
export class QueryCitationVerifier
  implements CitationVerifierPort, CitationBlockLocatorPort
{
  constructor(
    private readonly config: () => ArtifactEraserConfig,
    private readonly timeoutMs = VERIFY_TIMEOUT_MS,
  ) {}

  async verify(
    orgId: string,
    citations: readonly VerifierCitation[],
    signal?: AbortSignal,
  ): Promise<CheckedCitationResult[]> {
    const results: CheckedCitationResult[] = [];
    for (const data of await this.post('verify', orgId, citations, signal)) {
      const parsed = answerSchema.safeParse(data);
      if (!parsed.success) throw new Error('Citation verifier was malformed');
      results.push(...(parsed.data.results as CheckedCitationResult[]));
    }
    return results;
  }

  async locateBlocks(
    orgId: string,
    citations: readonly VerifierCitation[],
  ): Promise<CitationBlockFill[]> {
    const found: CitationBlockFill[] = [];
    for (const data of await this.post('locate-blocks', orgId, citations)) {
      const parsed = foundSchema.safeParse(data);
      if (!parsed.success) throw new Error('Citation verifier was malformed');
      found.push(...parsed.data.found);
    }
    return found;
  }

  /** The answers of `path` for `citations`, in requests of `CITATIONS_PER_REQUEST`; throws on any other than a 200. */
  private async post(
    path: 'verify' | 'locate-blocks',
    orgId: string,
    citations: readonly VerifierCitation[],
    signal?: AbortSignal,
  ): Promise<unknown[]> {
    const answers: unknown[] = [];
    if (citations.length === 0) return answers;
    const config = this.config();
    const token = new AuthTokenService(
      config.jwtSecret,
      config.scopedJwtSecret,
    ).generateScopedToken(
      { orgId, scopes: [TokenScopes.CITATION_VERIFY] },
      TOKEN_TTL,
    );
    for (let at = 0; at < citations.length; at += CITATIONS_PER_REQUEST) {
      // A caller that stopped waiting (its deadline passed) sends nothing more, and its request in flight is aborted.
      signal?.throwIfAborted();
      const response = await new AIServiceCommand<unknown>({
        uri: `${config.aiBackend}/api/v1/citations/internal/${path}`,
        method: HttpMethod.POST,
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
        },
        body: { citations: citations.slice(at, at + CITATIONS_PER_REQUEST) },
        timeoutMs: this.timeoutMs,
        ...(signal !== undefined ? { signal } : {}),
      }).execute();
      if (response.statusCode !== 200) {
        throw new Error(
          `Citation verifier answered ${String(response.statusCode)}`,
        );
      }
      answers.push(response.data);
    }
    return answers;
  }
}
