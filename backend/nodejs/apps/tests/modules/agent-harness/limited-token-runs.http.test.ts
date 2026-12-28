import "reflect-metadata";
import { expect } from "chai";
import sinon from "sinon";
import { Container } from "inversify";
import express, { Router } from "express";
import { AddressInfo } from "node:net";
import { Server } from "node:http";
import { OAuthScopeNames } from "../../../src/libs/enums/oauth-scopes.enum";
import { AuthMiddleware } from "../../../src/libs/middlewares/auth.middleware";
import { ErrorMiddleware } from "../../../src/libs/middlewares/error.middleware";
import { APP_SESSION_REQUIRED } from "../../../src/libs/middlewares/require-app-session.middleware";
import { pipeshubPromptCommands } from "../../../src/modules/agent-harness/application/pipeshub-prompt-commands";
import * as tokens from "../../../src/modules/agent-harness/binders/tokens";
import { KNOWLEDGE_LIMITED_MESSAGE } from "../../../src/modules/agent-harness/transport/request-identity";
import { createAgentHarnessRunsRouter } from "../../../src/modules/agent-harness/transport/run-list-routes";
import {
  createAgentHarnessSessionRouter,
  createChatHarnessSessionRouter,
} from "../../../src/modules/agent-harness/transport/session-routes";
import {
  expandChatCommand,
  pipeshubCommandsFor,
} from "../../../src/modules/enterprise_search/utils/chat-command";

/**
 * The routes a token limited to certain knowledge may still call, by what follows the session in the path. Every other
 * route must refuse it, a new one included: add one here only if it neither opens nor continues a run.
 */
const STILL_OPEN: Record<string, string> = {
  "POST /runs/:runId/cancel": "stops a run; the answer is its status",
  "POST /compact": "a note for the next run",
  "POST /workspace/files": "adds files; the answer names those",
  "POST /workspace/versions/:revision/restore":
    "sets the current version; the answer is its number",
  "PUT /coding-engine": "a setting of the conversation",
  "DELETE /sandbox/kept": "ends a kept sandbox",
  "PUT /seen": "the person's mark; the answer is its time",
  "DELETE /grants/:grantId":
    "takes a permission back; the answer leaves the destination out",
};

/**
 * Answered only in the app: any token, limited or not, is refused before its limit is looked at.
 */
const APP_ONLY = new Set([
  "POST /runs/:runId/interactions/:interactionId/decision",
  "POST /runs/:runId/interactions/decisions",
]);

/** Bound so that every route is there; none is reached by a refused call. */
const SERVICES = [
  "AGENT_HARNESS_SESSION_RUN_SERVICE",
  "AGENT_HARNESS_RUN_ADMISSION_SERVICE",
  "AGENT_HARNESS_SESSION_INTERACTIONS",
  "AGENT_HARNESS_RUN_STREAMS",
  "AGENT_HARNESS_RUN_TIMELINES",
  "AGENT_HARNESS_RUN_ACTIVITY",
  "AGENT_HARNESS_RUN_FOLLOWUPS",
  "AGENT_HARNESS_RUN_LISTS",
  "AGENT_HARNESS_SESSION_WORKSPACES",
  "AGENT_HARNESS_MEMORIES",
] as const;

const person = { orgId: "org-1", userId: "user-1" };
const token = {
  ...person,
  isOAuth: true,
  oauthScopes: [
    OAuthScopeNames.AGENT_READ,
    OAuthScopeNames.AGENT_EXECUTE,
    OAuthScopeNames.CONVERSATION_READ,
    OAuthScopeNames.CONVERSATION_CHAT,
  ],
};
const pat = { ...token, oauthClientId: "pat-system:org-1" };
const app = { ...token, oauthClientId: "client-9" };
const LIMITED: Record<string, Record<string, unknown>> = {
  "personal access token": {
    ...pat,
    knowledgeLimit: { apps: [], recordGroups: ["kb-1"], records: [] },
  },
  "personal access token whose limit names nothing": {
    ...pat,
    knowledgeLimit: { apps: [], recordGroups: [], records: [] },
  },
  "connected app": {
    ...app,
    oauthAppKnowledgeLimit: { apps: ["app-1"], recordGroups: [], records: [] },
  },
};
const UNLIMITED: Record<string, Record<string, unknown>> = {
  session: { ...person, tokenClass: "session" },
  "personal access token": { ...pat, knowledgeLimit: null },
  "connected app": app,
};

/** What a start needs to pass its validation, so that its own refusal answers. */
const START = {
  idempotencyKey: "key-1",
  query: "hello",
  chatMode: "internal_search",
};
const COMMAND = {
  idempotencyKey: "key-1",
  command: "ls",
  chatMode: "internal_search",
};

interface ListedRoute {
  method: string;
  path: string;
}

const routesOf = (router: Router): ListedRoute[] =>
  (router.stack as any[])
    .filter((layer) => layer.route)
    .map((layer) => ({
      method: String(layer.route.stack[0].method).toUpperCase(),
      path: String(layer.route.path),
    }));

const afterSession = ({ method, path }: ListedRoute): string =>
  `${method} ${path.replace(/^\/(:agentKey\/conversations\/)?:sessionId(?=\/)/, "")}`;

const filled = (path: string): string =>
  path
    .replace(":revision", "1")
    .replace(":grantId", `cg_${"0".repeat(40)}`)
    .replace(/:(\w+)/g, "$1-1");

describe("a token limited to certain knowledge and existing runs", () => {
  let server: Server;
  let base: string;
  let user: Record<string, unknown>;
  let originalLogger: unknown;
  const routers: Record<string, Router> = {};

  before(async () => {
    const container = new Container();
    container.bind<AuthMiddleware>("AuthMiddleware").toConstantValue({
      authenticate: (req: any, _res: unknown, next: () => void) => {
        req.user = user;
        next();
      },
    } as never);
    for (const name of SERVICES)
      container
        .bind((tokens as any)[name])
        .toConstantValue(
          name === "AGENT_HARNESS_SESSION_RUN_SERVICE"
            ? { assertOwner: async () => undefined }
            : {},
        );
    container.bind(tokens.AGENT_HARNESS_CONVERSATION_GRANTS).toConstantValue({
      revoke: async () => ({
        revoked: { grantId: "cg_1", destination: "#sales" },
        runs: 1,
      }),
    });
    routers["/conversations"] = createChatHarnessSessionRouter(container);
    routers["/agents"] = createAgentHarnessSessionRouter(container);
    routers["/agent-harness/runs"] = createAgentHarnessRunsRouter(container);
    const web = express();
    web.use(express.json());
    for (const [prefix, router] of Object.entries(routers))
      web.use(prefix, router);
    // A chat turn as its route takes it, up to the command's expansion.
    web.post(
      "/turn/:conversationId",
      (req: any, _res, next) => {
        req.user = user;
        next();
      },
      expandChatCommand(
        async () => ({ kind: "not_found" }),
        pipeshubCommandsFor(pipeshubPromptCommands(() => undefined)),
      ),
    );
    web.use(ErrorMiddleware.handleError());
    originalLogger = (ErrorMiddleware as any).logger;
    (ErrorMiddleware as any).logger = {
      error: sinon.stub(),
      warn: sinon.stub(),
      info: sinon.stub(),
      debug: sinon.stub(),
    };
    server = await new Promise<Server>((resolve) => {
      const listening: Server = web.listen(0, () => resolve(listening));
    });
    base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
  });

  after(async () => {
    (ErrorMiddleware as any).logger = originalLogger;
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  const call = async (
    as: Record<string, unknown>,
    prefix: string,
    { method, path }: ListedRoute,
  ): Promise<{ status: number; text: string }> => {
    user = as;
    const reply = await fetch(`${base}${prefix}${filled(path)}`, {
      method,
      ...(method === "GET"
        ? {}
        : {
            headers: { "content-type": "application/json" },
            body: JSON.stringify(
              path.endsWith("/commands/run") ? COMMAND : START,
            ),
          }),
    });
    return { status: reply.status, text: await reply.text() };
  };

  const every = (): Array<{ prefix: string; route: ListedRoute }> =>
    Object.entries(routers).flatMap(([prefix, router]) =>
      routesOf(router).map((route) => ({ prefix, route })),
    );

  it("lists only exceptions that exist, on both kinds of conversation", () => {
    for (const prefix of ["/conversations", "/agents"]) {
      const there = routesOf(routers[prefix]!).map(afterSession);
      for (const open of Object.keys(STILL_OPEN))
        expect(there, prefix).to.include(open);
    }
  });

  for (const [name, limited] of Object.entries(LIMITED)) {
    it(`${name}: refused on every route that opens or continues a run, as on a start`, async () => {
      const passed: string[] = [];
      for (const { prefix, route } of every()) {
        if (afterSession(route) in STILL_OPEN) continue;
        const { status, text } = await call(limited, prefix, route);
        const reason = APP_ONLY.has(afterSession(route))
          ? APP_SESSION_REQUIRED
          : KNOWLEDGE_LIMITED_MESSAGE;
        if (status !== 403 || !text.includes(reason))
          passed.push(`${route.method} ${prefix}${route.path}: ${status}`);
      }
      expect(passed).to.deep.equal([]);
    });
  }

  it("a start, a read, a resume, the list and /review are refused with the same status, code and message", async () => {
    const answers = new Map<string, unknown>();
    for (const [method, path, body] of [
      ["POST", "/conversations/runs", START],
      ["GET", "/conversations/s-1/runs/r-1/stream", undefined],
      ["POST", "/agents/a-1/conversations/s-1/runs/r-1/resume", START],
      ["GET", "/agent-harness/runs/", undefined],
      ["POST", "/turn/s-1", { query: "/review" }],
    ] as const) {
      user = LIMITED["personal access token"]!;
      const reply = await fetch(`${base}${path}`, {
        method,
        ...(body !== undefined
          ? {
              headers: { "content-type": "application/json" },
              body: JSON.stringify(body),
            }
          : {}),
      });
      const { error } = (await reply.json()) as {
        error: { code: string; message: string };
      };
      answers.set(path, {
        status: reply.status,
        code: error.code,
        message: error.message,
      });
    }
    const start = answers.get("/conversations/runs");
    expect(start).to.deep.equal({
      status: 403,
      code: "HTTP_FORBIDDEN",
      message: KNOWLEDGE_LIMITED_MESSAGE,
    });
    for (const [path, answer] of answers)
      expect(answer, path).to.deep.equal(start);
  });

  it("the exceptions stay open to a limited token", async () => {
    for (const { prefix, route } of every()) {
      if (!(afterSession(route) in STILL_OPEN)) continue;
      const { text } = await call(
        LIMITED["personal access token"]!,
        prefix,
        route,
      );
      expect(text, `${route.method} ${prefix}${route.path}`).not.to.include(
        KNOWLEDGE_LIMITED_MESSAGE,
      );
    }
  });

  it("takes a permission back for a limited token, without naming its destination", async () => {
    const route = {
      method: "DELETE",
      path: "/:sessionId/grants/:grantId",
    };
    const destination = async (as: Record<string, unknown>) => {
      const { status, text } = await call(as, "/conversations", route);
      expect(status).to.equal(200);
      return (JSON.parse(text) as { revoked: { destination: unknown } }).revoked
        .destination;
    };
    for (const limited of Object.values(LIMITED))
      expect(await destination(limited)).to.equal(null);
    for (const unlimited of Object.values(UNLIMITED))
      expect(await destination(unlimited)).to.equal("#sales");
  });

  for (const [name, unlimited] of Object.entries(UNLIMITED)) {
    it(`${name} without a limit: no route refuses it, except a decision not made in the app`, async () => {
      for (const { prefix, route } of every()) {
        const { status, text } = await call(unlimited, prefix, route);
        if (name !== "session" && APP_ONLY.has(afterSession(route))) {
          expect(status, `${route.method} ${prefix}${route.path}`).to.equal(
            403,
          );
          expect(text).to.include(APP_SESSION_REQUIRED);
          continue;
        }
        expect(
          status,
          `${route.method} ${prefix}${route.path} ${text}`,
        ).not.to.equal(403);
      }
    });
  }
});
