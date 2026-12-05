import { Express } from 'express';
import { Container } from 'inversify';
import { Logger } from '../../../../libs/services/logger.service';
import { shadowEnabled } from '../../../../libs/repositories/shadow';
import {
  docStore,
  fallbackList,
} from '../../../../libs/repositories/store-select';
import { AppConfig } from '../../../tokens_manager/config/config';

/** The containers the conversation edition may bind into. */
export interface ConversationEditionContainers {
  enterpriseSearch: Container;
  projects: Container;
  knowledgeBase: Container;
  entityManager: Container;
  notification: Container;
}

/**
 * How the application wires conversations: which services back the guards and turn handlers and
 * which extra routes exist. Chosen at build time through `src/config.ts`.
 */
export interface ConversationEdition {
  /** Response headers browsers may read, besides the application's own. */
  readonly exposedHeaders: readonly string[];
  /** Once at startup, after the containers exist and before any router is built. */
  bind(
    containers: ConversationEditionContainers,
    appConfig: AppConfig,
    logger: Logger,
  ): void;
  /** Routes mounted on the application beside the conversation routers. */
  mountRoutes(app: Express, containers: ConversationEditionContainers): void;
}

/** What an operator is told on `DOC_STORE=shadow`. */
export const CHATS_NOT_SHADOWED =
  'Chats do not run with DOC_STORE=shadow in this version: chat reads are not compared yet. ' +
  'Set DOC_STORE=mongo or DOC_STORE=postgres. ' +
  'See "Document store on PostgreSQL" in deployment/docker-compose/postgres/README.md.';

/**
 * The repositories a chat writes in one unit of work or durable transaction with the conversation. On `DOC_STORE=postgres`
 * that unit is a PostgreSQL one, so none of them may be kept on MongoDB: its write would not commit with the rest.
 */
export const CHAT_REPOSITORIES = [
  'conversation',
  'project',
  'notification',
  'outbox',
  'user',
] as const;

/** What an operator is told when `DOC_STORE_MONGO_REPOS` keeps a chat repository on MongoDB under `DOC_STORE=postgres`. */
export const chatsSplitAcrossStores = (kept: readonly string[]): string =>
  `DOC_STORE=postgres keeps chats on PostgreSQL, but DOC_STORE_MONGO_REPOS keeps ${kept.join(', ')} on MongoDB: ` +
  'a chat would then write to two stores that do not commit together. Remove them from DOC_STORE_MONGO_REPOS.';

/**
 * Refuses, at start-up, a document store chats cannot run on. Chats read and write through the repositories, so they run on
 * `mongo` and on `postgres`. `shadow` is refused: chat reads have not been checked under shadow yet. On `postgres`,
 * `DOC_STORE_MONGO_REPOS` may not keep a chat repository on MongoDB.
 */
export function assertChatsDocStore(): void {
  if (shadowEnabled()) throw new Error(CHATS_NOT_SHADOWED);
  if (docStore() !== 'postgres') return;
  const kept = fallbackList();
  const split = CHAT_REPOSITORIES.filter((name) => kept.has(name));
  if (split.length > 0) throw new Error(chatsSplitAcrossStores(split));
}

/** Conversations as the containers bind them by default, with no extra routes. Refuses a document store chats can't use. */
export const defaultConversationEdition: ConversationEdition = {
  exposedHeaders: [],
  bind: () => assertChatsDocStore(),
  mountRoutes: () => undefined,
};
