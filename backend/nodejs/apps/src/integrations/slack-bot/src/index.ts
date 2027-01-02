import { config } from "dotenv";
// Before anything that loads .env: it reads what Node started with.
import { assertNativeProxySupport } from '../../../libs/http/proxy-agent';
import { applyStoreUmbrella } from "../../../libs/config/storeUmbrella";
import { checkStartup } from '../../../edition';
config({ quiet: true }); // Load environment variables first
assertNativeProxySupport();
applyStoreUmbrella(); // PIPESHUB_STORE=postgres fills in the per-store settings
checkStartup();

import { json, urlencoded, Request, Response } from "express";
import { connect, dropLegacyThreadBotIndex } from "./utils/db";
import { initDocStore } from '../../../libs/repositories/doc-store';
import { usesMongo } from '../../../libs/repositories/store-select';
import { getFromDatabase, saveToDatabase } from "./utils/conversation";
import axios from "axios";
import { marked } from "marked";
// Disable marked's email mangling to prevent HTML entity encoding of email addresses.
marked.setOptions({ mangle: false } as any);
import app from "./slackApp";
import receiver from "./receiver";
// Side-effect import: registers edition-specific Redis providers for this process.
import "../../../redisProviders";
import {
  RedisConnectionProviderFactory,
  getPreparedRedisProvider,
} from "../../../libs/services/redis/connectionProviderFactory";
import { ConfigService } from "../../../modules/tokens_manager/services/cm.service";
import { slackJwtGenerator } from "../../../libs/utils/createJwt";
import { markdownToSlackMrkdwn } from "./utils/md_to_mrkdwn";
import {
  createSlackAGUIEventHandler,
  type SlackAGUICallbacks,
  type SlackHandOff,
} from './utils/agui-stream';
import { handOffText } from "./utils/hand-off";
import {
  THREAD_LINES_OPEN,
  TYPED_AFTER_LINES,
} from '../../../libs/utils/thread-text';
import {
  SlackActivityBuilder,
  slackActivityCallbacks,
  stripSlackActivityTimeline,
} from "./utils/activity-ui";
import {
  formatAskUserQuestionMrkdwn,
  type AskUserQuestionEvent,
  isDirectMessageChannel,
} from "./utils/ask-user-format";
import {
  closeOpenCard,
  openCardKey,
  readOpenCard,
  reopenCardAfterFailedReply,
  cardReplyRequestFields,
  saveOpenCard,
  showThenSaveCard,
  type CardAnswer,
} from './utils/ask-user-reply';
import { createCardTurn } from './utils/ask-user-card-source';
import { parseArtifactMarkers } from "./utils/parse-artifact-markers";
import { finishedAnswer, newestBotResponse } from "./utils/finished-answer";
import {
  stripTinyRefCitationLinks,
} from "./utils/citations";

import {
  type SlackBotConfig,
  getCurrentMatchedSlackBot,
} from "./botRegistry";
import { WebClient } from "@slack/web-api";
import { slackClientOptions } from "./utils/web-api";
import { setSlackRefusalNotifier } from "./receiver";
import { resolveSlackActor, type SlackActor } from "./identity/actor";
import { dropPreOrgSlackUserLinkIndex } from "../../../libs/repositories/slack-user-link/mongo";
import { asBotOrg, slackBotEdition } from "./edition";
import { SLACK_REFUSAL_TEXT } from "./caller-identity";
import { injectRequestHeaders } from '../../../libs/context/request-context';

import {
  type ConversationData,
  type StreamStartResult,
  type SlackMessagePayload,
  type TypedSlackClient,
  type AttachmentRef,
  type SlackAttachmentUploadResult,
  type SlackFile,
  REMOVED_MESSAGE,
  FAILED_RESPONSE_GENERATION_MESSAGE,
  STREAM_UPDATE_THROTTLE_MS,
  STREAM_UPDATE_MAX_CHARS,
  ACTIVITY_UPDATE_THROTTLE_MS,
  SLACK_STREAM_MARKDOWN_LIMIT,
  SLACK_STREAM_MESSAGE_CHAR_LIMIT,
  NO_UNFURL_OPTIONS,
  STREAM_FAILURE_MESSAGE,
  BACKEND_STREAM_TIMEOUT_MS,
  TABLE_STREAMING_PAUSED_HINT,
  truncateForSlack,
  truncateForSlackStreamMarkdown,
  splitByLengthPreferringNewlines,
  hasMarkdownTableStartOutsideCodeFences,
  classifySlackFiles,
  resolveSkippedAttachmentsAfterUpload,
  uploadSlackAttachments,
  postSkippedAttachmentsNotice,
  buildSkippedAttachmentsNotice,
  handleIncomingAttachments,
  messageHasQuestionText,
  resolveMentionsInText,
  resolveSlackErrorMessage,
  slackFailureText,
  resolveSlackErrorMessageAsync,
  parseSSEEvents,
  finalTurnRow,
  buildChatStreamUrl,
  resolveSlackBotForEvent,
  resolveThreadId,
  slackClientMessageId,
  slackMessageTime,
  sendUserFacingSlackErrorMessage,
  slackCallerDisplayName,
  isIgnoredSlackMessage,
  isThreadFollowUpMessage,
  fetchPriorThread,
  collectThreadFilesSinceLastBotReply,
  resolveOwnBotIdentity,
  type PriorThreadMessages,
  type SlackOwnBotIdentity,
  MAX_ATTACHMENTS_PER_QUESTION,
  resolveThreadUserLabels,
  inferThreadMessageSpeaker,
  threadMessageText,
  threadHasOtherParticipants,
  formatUntrustedThreadContextQuery,
  removeContinuousDuplicateMarkdownLinks,
  resolveSlackArtifactLink,
  slackArtifactLink,
  getFrontendBaseUrl,
} from "./helpers";

interface TypedSlackContext {
  botUserId?: string;
  teamId?: string;
  matchedBotId?: string;
  matchedBotUserId?: string;
  matchedBotTeamId?: string;
  matchedBotAgentId?: string | null;
}

/** Mid-stream: hide normalized record citation links (final message rewrites them). */
const INLINE_RECORD_CITATION_LINK_PATTERN =
  /\[(\d+)\]\((?=([^)]*?\/record\/))\2[^)]*\)/g;

async function buildThreadContextualQuery(
  query: string,
  priorMessages: SlackMessagePayload[],
  userLabelsById: Map<string, string>,
  typedClient: TypedSlackClient,
  currentUserId?: string,
  botUserId?: string,
): Promise<string> {
  const contextLines = await Promise.all(
    priorMessages.map(async (message) => {
      const withoutActivity = stripSlackActivityTimeline(
        threadMessageText(message, botUserId),
      );
      const normalizedText = await resolveMentionsInText(
        withoutActivity,
        typedClient,
      );
      if (!normalizedText) {
        return null;
      }
      const speaker = inferThreadMessageSpeaker(
        message,
        userLabelsById,
        botUserId,
      );
      return `${speaker}: ${normalizedText}`;
    })
  ).then((lines) => lines.filter((line): line is string => Boolean(line)));

  if (contextLines.length === 0) {
    return query;
  }

  // Alone with the bot, the thread is the user's own words: keep the plain format.
  if (!threadHasOtherParticipants(priorMessages, currentUserId, botUserId)) {
    return `${THREAD_LINES_OPEN}\n${contextLines.join("\n")}\n\n${TYPED_AFTER_LINES}${query}`;
  }
  return formatUntrustedThreadContextQuery(query, contextLines);
}

async function fetchThreadContext(
  typedClient: TypedSlackClient,
  typedMessage: SlackMessagePayload,
): Promise<PriorThreadMessages> {
  if (!isThreadFollowUpMessage(typedMessage)) {
    return { messages: [], complete: true };
  }
  try {
    return await fetchPriorThread(typedClient, typedMessage);
  } catch (error) {
    console.error('Failed to fetch Slack thread context:', error);
    return { messages: [], complete: false };
  }
}

/** Thread files for this question; none unless the whole thread was read. */
function collectThreadFiles(
  typedMessage: SlackMessagePayload,
  thread: PriorThreadMessages,
  own: SlackOwnBotIdentity,
): SlackFile[] {
  if (!thread.complete) {
    return [];
  }
  const prior = thread.messages.filter((m) => m.ts !== typedMessage.ts);
  return collectThreadFilesSinceLastBotReply(prior, own.userId, own.botId);
}

async function buildQueryWithThreadContext(
  typedClient: TypedSlackClient,
  priorMessages: SlackMessagePayload[],
  query: string,
  currentUserId?: string,
  botUserId?: string,
): Promise<string> {
  if (priorMessages.length === 0) {
    return query;
  }

  try {
    const userLabelsById = await resolveThreadUserLabels(typedClient, priorMessages);
    return await buildThreadContextualQuery(
      query,
      priorMessages,
      userLabelsById,
      typedClient,
      currentUserId,
      botUserId,
    );
  } catch (error) {
    console.error("Failed to fetch Slack thread context:", error);
    return query;
  }
}

/** Upload thread files for this question. Never fails the reply: on error it logs and sends none. */
async function uploadThreadFiles(
  threadFiles: SlackFile[],
  slots: number,
  botToken: string | undefined,
  accessToken: string,
  agentId: string | null | undefined,
): Promise<AttachmentRef[]> {
  const files = threadFiles.slice(0, Math.max(slots, 0));
  if (files.length === 0 || botToken === undefined || botToken === '') {
    return [];
  }
  try {
    const upload = await uploadSlackAttachments(
      files,
      botToken,
      accessToken,
      agentId,
    );
    return upload.attachments;
  } catch (error) {
    console.error(
      'Error uploading Slack thread files:',
      error instanceof Error ? error.message : String(error),
    );
    return [];
  }
}

// Middleware setup
receiver.router.use(json());
receiver.router.use(urlencoded());

// Routes
receiver.router.get("/", (_req: Request, res: Response) => {
  res.send("Running");
});


receiver.router.post("slack/command", (req: Request, res: Response) => {
  if (req.body.type === "url_verification") {
    res.send({ challenge: req.body.challenge });
  } else {
    res.status(200).send();
  }
});

export { removeContinuousDuplicateMarkdownLinks };

/** Who the bot answers as, once admitted (ADR-SLACKID-01). `email` is the linked PipesHub account's own address. */
type AdmittedSlackCaller = SlackActor;

/** The organisation the bot serves is the edition's answer (`./edition`); a bot that serves none answers nobody. */
async function admitSlackCaller(
  typedClient: TypedSlackClient,
  typedMessage: SlackMessagePayload,
  typedContext: TypedSlackContext,
  bot: SlackBotConfig | null,
): Promise<AdmittedSlackCaller | null> {
  if (!bot) return null;
  return resolveSlackActor({
    bot,
    client: typedClient,
    message: typedMessage,
    orgId: await slackBotEdition().orgOfBot(bot),
    eventTeamId: typedContext.teamId,
    botUserId: typedContext.botUserId,
  });
}

setSlackRefusalNotifier(async ({ bot, refusal, event }) => {
  if (refusal === "bot") return;
  const channel = typeof event.channel === "string" ? event.channel : "";
  const user = typeof event.user === "string" ? event.user : "";
  if (!channel || !user) return;
  const client = new WebClient(bot.botToken, slackClientOptions());
  await client.chat.postEphemeral({
    channel,
    user,
    text: SLACK_REFUSAL_TEXT[refusal],
    ...(typeof event.thread_ts === "string" ? { thread_ts: event.thread_ts } : {}),
  });
});

async function processSlackMessage(
  typedMessage: SlackMessagePayload,
  typedClient: TypedSlackClient,
  typedContext: TypedSlackContext,
  query: string,
  resolvedSlackBot: SlackBotConfig | null,
  caller: AdmittedSlackCaller,
  threadFiles: SlackFile[] = [],
): Promise<void> {

  if (!typedMessage.user || !typedMessage.channel) {
    return;
  }
  const handOffChannel = typedMessage.channel;

  const threadId = resolveThreadId(typedMessage);

  const email = caller.email;
  const callerDisplayName = slackCallerDisplayName(caller.person);
  // Slack returns the user's IANA timezone (e.g. "America/Los_Angeles") on
  // users.info. Forward it to the AI backend so build_llm_time_context can
  // localize the LLM's time-relative answers to the user's actual zone
  // instead of falling back to the server clock.
  const userTimezone = caller.person.tz || undefined;
  const configService = ConfigService.getInstance();

  const currentAgentId = resolvedSlackBot?.agentId || null;
  const currentBotId = resolvedSlackBot?.botId;
  if (!currentBotId) {
    throw new Error("Unable to resolve Slack bot id for conversation persistence.");
  }

  const accessToken = slackJwtGenerator(
    caller.linked ? email : "",
    await configService.getScopedJwtSecret(),
    undefined,
    { configId: currentBotId, orgId: caller.orgId, slackTeamId: caller.teamId, slackUserId: caller.slackUserId },
  );

  const conversation = await asBotOrg(caller.orgId, () => getFromDatabase(
    threadId,
    currentBotId,
    email,
  ));
  let streamTs: string | null = null;
  let streamStopped = false;
  let streamCharCount = 0;
  let rolledOverStreamTs: string[] = [];
  // Messages Slack refused to delete: each is asked for once more as the run ends, and emptied if refused again.
  const undeletedStreamTs = new Set<string>();
  let queuedStreamAppend: Promise<void> = Promise.resolve();
  let waitingMessageTs: string | null = null;

  const sendOrUpdateNonStreamMessage = async (
    text: string,
    blocks?: any[],
  ): Promise<void> => {

    const truncatedText = truncateForSlack(text);
    if (!text && (!blocks || blocks.length === 0)) {
      return;
    }
    if (waitingMessageTs) {
      try {
        await typedClient.chat.update({
          channel: typedMessage.channel!,
          ts: waitingMessageTs,
          text: truncatedText,
          ...(blocks && blocks.length > 0 ? { blocks } : {}),
          ...NO_UNFURL_OPTIONS,
        });
        return;
      } catch (error) {
        console.error("Error updating Slack waiting message:", error);
        if (blocks && blocks.length > 0) {
          throw error;
        }
        else {
          try {
            await typedClient.chat.update({
              channel: typedMessage.channel!,
              ts: waitingMessageTs,
              text: truncatedText,
              ...NO_UNFURL_OPTIONS,
            });
            return;
          } catch (fallbackError) {
            console.error(
              "Error updating Slack waiting message with text fallback:",
              fallbackError,
            );
            throw fallbackError;
          }
        }
      }
    }

    try {
      await typedClient.chat.postMessage({
        channel: typedMessage.channel!,
        thread_ts: threadId,
        text: truncatedText,
        ...(blocks && blocks.length > 0 ? { blocks } : {}),
        ...NO_UNFURL_OPTIONS,
      });
    } catch (error) {
      if (blocks && blocks.length > 0) {
        throw error;
      }
      console.error("Error posting Slack non-stream blocks message:", error);
      await typedClient.chat.postMessage({
        channel: typedMessage.channel!,
        thread_ts: threadId,
        text: truncatedText,
        ...NO_UNFURL_OPTIONS,
      });
    }
  };

  const postThreadChunkMessage = async (chunk: any[]): Promise<void> => {
    try {
      await typedClient.chat.postMessage({
        channel: typedMessage.channel!,
        thread_ts: threadId,
        text: "",
        blocks: chunk,
        ...NO_UNFURL_OPTIONS,
      });
    } catch (error) {
      console.error("Error posting Slack chunk as blocks, retrying with text:", error);
      await typedClient.chat.postMessage({
        channel: typedMessage.channel!,
        thread_ts: threadId,
        text: FAILED_RESPONSE_GENERATION_MESSAGE,
        ...NO_UNFURL_OPTIONS,
      });
    }
  };

  const stopSlackStream = async (markdownText?: string): Promise<boolean> => {
    if (!streamTs || streamStopped) {
      return true;
    }

    const payload: Record<string, unknown> = {
      channel: typedMessage.channel!,
      ts: streamTs,
    };
    if (typeof markdownText === "string" && markdownText.length > 0) {
      payload.markdown_text = truncateForSlackStreamMarkdown(markdownText);
    }

    try {
      await typedClient.apiCall("chat.stopStream", payload);
      streamStopped = true;
      return true;
    } catch (error) {
      if (
        error &&
        typeof error === "object" &&
        "data" in error &&
        (error as { data?: { error?: string } }).data?.error ===
          "message_not_in_streaming_state"
      ) {
        streamStopped = true;
        return true;
      }
      console.error("Error stopping Slack stream:", error);
      return false;
    }
  };

  const rolloverSlackStream = async (): Promise<void> => {
    if (!streamTs) return;
    try {
      await typedClient.apiCall("chat.stopStream", {
        channel: typedMessage.channel!,
        ts: streamTs,
      });
    } catch (error) {
      const code = (error as { data?: { error?: string } }).data?.error;
      if (code !== "message_not_in_streaming_state") throw error;
    }
    rolledOverStreamTs.push(streamTs);
    streamTs = null;
    streamCharCount = 0;
    // streamStopped stays false — the overall session is still active
  };

  try {
    const streamRecipientPayload: Record<string, unknown> = {};
    streamRecipientPayload.recipient_user_id = typedMessage.user;
    if (typedContext.teamId) {
      streamRecipientPayload.recipient_team_id = typedContext.teamId;
    }

    try {
      const waitingMessage = await typedClient.chat.postMessage({
        channel: typedMessage.channel!,
        thread_ts: threadId,
        text: "_Thinking..._",
        ...NO_UNFURL_OPTIONS,
      });
      waitingMessageTs = waitingMessage.ts || null;
    } catch (error) {
      console.error("Error posting Slack waiting message:", error);
    }

    // Handle file attachments for agents
    let attachmentRefs: AttachmentRef[] = [];
    if (typedMessage.files && typedMessage.files.length > 0) {
      const classification = classifySlackFiles(typedMessage.files);
      const supportedFiles = classification.supported;
      if (supportedFiles.length > 0) {
        try {
          let upload: SlackAttachmentUploadResult = { attachments: [], unreadable: [], oversized: [] };
          const botToken = resolvedSlackBot?.botToken;
          if (botToken) {
            upload = await uploadSlackAttachments(supportedFiles, botToken, accessToken, currentAgentId);
            attachmentRefs = upload.attachments;
            console.log(`Uploaded ${attachmentRefs.length} attachment(s) for chat`);
          }
          const { skipped, followUp, hasSkipped } = resolveSkippedAttachmentsAfterUpload(
            classification,
            upload,
            messageHasQuestionText(typedMessage.text, typedContext.botUserId),
          );
          if (hasSkipped && followUp === "none") {
            // Attachment-only and nothing usable is left: the notice is the reply.
            await sendOrUpdateNonStreamMessage(buildSkippedAttachmentsNotice(skipped, followUp));
            return;
          }
          await postSkippedAttachmentsNotice(typedClient, typedMessage, skipped, followUp);
        } catch (uploadError) {
          const errData = (uploadError as any).response?.data;
          const errMsg = errData
            ? JSON.stringify(errData)
            : (uploadError as any).message ?? String(uploadError);
          console.error("Error uploading attachments:", errMsg);
          await sendUserFacingSlackErrorMessage(typedClient, typedMessage, uploadError);
          return;
        }
      }
    }

    if (threadFiles.length > 0) {
      const threadRefs = await uploadThreadFiles(
        threadFiles,
        MAX_ATTACHMENTS_PER_QUESTION - attachmentRefs.length,
        resolvedSlackBot.botToken,
        accessToken,
        currentAgentId,
      );
      attachmentRefs = attachmentRefs.concat(threadRefs);
    }

    // A reply to a question card this bot posted in the thread: the options are looked up in the saved card, so the
    // request names them by id and carries the same `User selections:` text the web app sends.
    const cardKey = openCardKey({
      orgId: caller.orgId,
      botId: currentBotId,
      threadId,
      slackUserId: caller.slackUserId,
    });
    let cardFields: { query: string; answers?: CardAnswer[] } = { query };
    const openCard =
      conversation && isDirectMessageChannel(typedMessage.channel)
        ? readOpenCard(cardKey)
        : null;
    if (openCard) {
      closeOpenCard(cardKey);
      const withoutBotMention = typedContext.botUserId
        ? (typedMessage.text ?? '')
            .split(`<@${typedContext.botUserId}>`)
            .join('')
        : (typedMessage.text ?? '');
      const replyLines = withoutBotMention.split(/\r?\n/);
      const resolvedLines = await Promise.all(
        replyLines.map((line) => resolveMentionsInText(line, typedClient)),
      );
      cardFields = cardReplyRequestFields(
        openCard,
        resolvedLines.join('\n'),
        query,
      );
      console.log(
        `Slack card reply read: questions=${openCard.questions.length} answers=${cardFields.answers?.length ?? 0}`,
      );
    }

    const url = buildChatStreamUrl(conversation, currentAgentId);
    const request = axios.post(
      url,
      {
        ...cardFields,
        clientMessageId: slackClientMessageId(typedMessage),
        chatMode: currentAgentId? "quick" : "agent",
        // The default assistant's Agent mode asks for the agent harness as the web app's does (ASSIST1); the server
        // decides from the org's rollout, and a thread that began on the classic loop stays there.
        ...(currentAgentId ? {} : { harness: "durable" }),
        currentTime: slackMessageTime(typedMessage),
        ...(userTimezone ? { timezone: userTimezone } : {}),
        ...(callerDisplayName ? { callerDisplayName } : {}),
        ...(caller.linked ? { callerEmail: email } : {}),
        // Where Node posts the run's end if this stream ends first (ADR-OWD-09 D-SLACK-ASK).
        slackThread: { channel: typedMessage.channel, threadTs: threadId },
        ...(attachmentRefs.length > 0 ? { attachments: attachmentRefs } : {}),
      },
      {
        headers: injectRequestHeaders({
          Authorization: `Bearer ${accessToken}`,
          "Content-Type": "application/json",
          Accept: "text/event-stream",
          // Gates Python has_ui_client so CUSTOM ask_user_question SSE is emitted.
          "client-name": "slack",
        }),
        responseType: "stream",
        timeout: BACKEND_STREAM_TIMEOUT_MS,
      },
    );
    // A reply that did not reach the backend leaves its card open for the next message.
    request.catch((error: unknown) => {
      if (openCard) reopenCardAfterFailedReply(cardKey, openCard, error);
    });
    const response = await request;

    const responseStream = response.data as NodeJS.ReadableStream;
    let sseBuffer = "";
    let pendingAppendText = "";
    let lastActivityAt = 0;
    let streamErrorMessage: string | null = null;
    let completionConversation: ConversationData["conversation"] | null = null;
    // Set from the stream's onHandOff callback, which control-flow narrowing does not see.
    let handOff = null as SlackHandOff | null;
    // Answer appends and activity updates use separate queues so chat.update
    // latency cannot stall chat.appendStream mid-answer.
    let queuedActivityUpdate: Promise<void> = Promise.resolve();
    let tableStreamingDisabled = false;
    let streamTableProbeText = "";
    let tablePauseHintSent = false;
    let streamedAnswerLength = 0;
    let ignoreAnswerChunks = false;
    let askUserShown = false;
    let conversationPersisted = Boolean(conversation);
    let conversationPersistPromise: Promise<void> = Promise.resolve();
    const activityBuilder = new SlackActivityBuilder();
    let pendingActivityUpdate = false;
    let answerFlushTimer: ReturnType<typeof setTimeout> | null = null;
    let activityFlushTimer: ReturnType<typeof setTimeout> | null = null;
    const postedArtifactKeys = new Set<string>();

    // True once Slack took the update; false when it was skipped or refused.
    const updateActivityMessage = async (
      text: string,
      options?: { allowAfterAskUser?: boolean },
    ): Promise<boolean> => {
      if (!waitingMessageTs || !text) {
        return false;
      }
      // Drop stale activity flushes once ask-user questions own this message.
      if (askUserShown && !options?.allowAfterAskUser) {
        return false;
      }
      try {
        await typedClient.chat.update({
          channel: typedMessage.channel!,
          ts: waitingMessageTs,
          text: truncateForSlack(text),
          ...NO_UNFURL_OPTIONS,
        });
        return true;
      } catch (error) {
        console.error("Error updating Slack activity message:", error);
        return false;
      }
    };

    const flushActivityUpdate = (): void => {
      if (!pendingActivityUpdate || askUserShown) {
        pendingActivityUpdate = false;
        return;
      }
      pendingActivityUpdate = false;
      // Format at write time so a later setStatus("") isn't overwritten by a
      // stale snapshot captured when the flush was queued.
      queuedActivityUpdate = queuedActivityUpdate
        .then(async () => {
          await updateActivityMessage(activityBuilder.format());
        })
        .catch((error) => {
          console.error("Error flushing Slack activity update:", error);
        });
    };

    const scheduleActivityUpdate = (): void => {
      // Ask-user replaces the activity message with questions; don't overwrite it.
      if (askUserShown) {
        return;
      }
      pendingActivityUpdate = true;
      const now = Date.now();
      if (now - lastActivityAt >= ACTIVITY_UPDATE_THROTTLE_MS) {
        lastActivityAt = now;
        if (activityFlushTimer) {
          clearTimeout(activityFlushTimer);
          activityFlushTimer = null;
        }
        flushActivityUpdate();
        return;
      }
      if (!activityFlushTimer) {
        const waitMs = Math.max(
          0,
          ACTIVITY_UPDATE_THROTTLE_MS - (now - lastActivityAt),
        );
        activityFlushTimer = setTimeout(() => {
          activityFlushTimer = null;
          lastActivityAt = Date.now();
          flushActivityUpdate();
        }, waitMs);
      }
    };

    const deleteStreamMessages = async (): Promise<void> => {
      if (streamTs) {
        try {
          await stopSlackStream();
        } catch (error) {
          console.error("Error stopping Slack stream before reset:", error);
        }
        try {
          await typedClient.apiCall("chat.delete", {
            channel: typedMessage.channel!,
            ts: streamTs,
          });
        } catch (deleteError) {
          const code = (deleteError as { data?: { error?: string } }).data?.error;
          if (code !== "message_not_found") {
            console.error("Error deleting Slack stream message:", deleteError);
            undeletedStreamTs.add(streamTs);
          }
        }
        streamTs = null;
        streamStopped = false;
        streamCharCount = 0;
      }
      for (const oldTs of rolledOverStreamTs) {
        try {
          await typedClient.apiCall("chat.delete", {
            channel: typedMessage.channel!,
            ts: oldTs,
          });
        } catch (deleteError) {
          const code = (deleteError as { data?: { error?: string } }).data?.error;
          if (code !== "message_not_found") {
            console.error("Error deleting rolled-over stream message:", deleteError);
            undeletedStreamTs.add(oldTs);
          }
        }
      }
      rolledOverStreamTs = [];
    };

    const persistConversationId = async (conversationId: string): Promise<void> => {
      if (conversationPersisted || !conversationId) {
        return;
      }
      try {
        await asBotOrg(caller.orgId, () => saveToDatabase({
          threadId: threadId,
          conversationId,
          botId: currentBotId,
          email: email,
        }));
        conversationPersisted = true;
      } catch (error) {
        console.error("Error persisting Slack conversation mapping:", error);
      }
    };

    const clearAnswerFlushTimer = (): void => {
      if (answerFlushTimer) {
        clearTimeout(answerFlushTimer);
        answerFlushTimer = null;
      }
    };

    const enqueueAnswerDelta = (nextChunk: string): void => {
      if (ignoreAnswerChunks || nextChunk.length === 0) {
        return;
      }
      if (tableStreamingDisabled) {
        return;
      }

      streamTableProbeText += nextChunk;
      if (hasMarkdownTableStartOutsideCodeFences(streamTableProbeText)) {
        tableStreamingDisabled = true;
        pendingAppendText = "";
        clearAnswerFlushTimer();
        queuedStreamAppend = queuedStreamAppend
          .then(async () => sendTableStreamingPausedHint())
          .catch((error) => {
            console.error("Error sending Slack table formatting hint:", error);
          });
        return;
      }

      pendingAppendText += nextChunk;
      // Large buffer → flush now. Otherwise arm a short idle timer so a pause
      // in token arrival still pushes what's buffered (avoids multi-second stalls).
      if (pendingAppendText.length >= STREAM_UPDATE_MAX_CHARS) {
        clearAnswerFlushTimer();
        flushPendingAppend();
        return;
      }
      if (!answerFlushTimer) {
        answerFlushTimer = setTimeout(() => {
          answerFlushTimer = null;
          flushPendingAppend();
        }, STREAM_UPDATE_THROTTLE_MS);
      }
    };

    const handleAnswerAccumulated = (accumulated: string): void => {
      if (ignoreAnswerChunks) {
        return;
      }
      if (accumulated.length < streamedAnswerLength) {
        // Preamble cleared — reset stream before applying the new buffer.
        clearAnswerFlushTimer();
        pendingAppendText = "";
        streamedAnswerLength = 0;
        queuedStreamAppend = queuedStreamAppend
          .then(async () => deleteStreamMessages())
          .catch((error) => {
            console.error("Error clearing Slack answer preamble:", error);
          });
      }
      if (accumulated.length <= streamedAnswerLength) {
        streamedAnswerLength = accumulated.length;
        return;
      }
      const nextChunk = accumulated.slice(streamedAnswerLength);
      streamedAnswerLength = accumulated.length;
      enqueueAnswerDelta(nextChunk);
    };

    // Numbered options go only to a direct message, and a card posted elsewhere is never read for ids.
    const askUserText = (card: AskUserQuestionEvent): string | null =>
      formatAskUserQuestionMrkdwn(card, {
        options: isDirectMessageChannel(typedMessage.channel),
      });

    const postAskUserCard = (
      questionText: string,
      savedCard: AskUserQuestionEvent['toolData'],
    ): void => {
      // Replace the Thinking/activity placeholder with the questions so
      // "_Thinking..._" is not left sitting above the clarification. The card is saved for a numbered reply only once
      // Slack showed it.
      queuedStreamAppend = queuedStreamAppend
        .then(async () => {
          await deleteStreamMessages();
          await queuedActivityUpdate.catch(() => undefined);
          await showThenSaveCard(
            questionText,
            waitingMessageTs
              ? async (text) => updateActivityMessage(text, { allowAfterAskUser: true })
              : undefined,
            async (text) => {
              await typedClient.chat.postMessage({
                channel: typedMessage.channel!,
                thread_ts: threadId,
                text: truncateForSlack(text),
                ...NO_UNFURL_OPTIONS,
              });
            },
            () => {
              if (savedCard && isDirectMessageChannel(typedMessage.channel)) {
                saveOpenCard(
                  openCardKey({
                    orgId: caller.orgId,
                    botId: currentBotId,
                    threadId,
                    slackUserId: caller.slackUserId,
                  }),
                  savedCard,
                );
              }
            },
          );
        })
        .catch((error) => {
          console.error("Error posting Slack ask-user question:", error);
        });
    };

    // A card of records waits for the conversation the turn ends with, where it is named for this reader.
    const askUserCards = createCardTurn(
      postAskUserCard,
      isDirectMessageChannel(typedMessage.channel),
    );
    // Keep tools/thinking timeline above the answer; remove a bare Thinking placeholder.
    const settleActivityMessage = async (): Promise<void> => {
      if (activityBuilder.hasTimeline()) {
        activityBuilder.setStatus('');
        await updateActivityMessage(activityBuilder.format(), {
          allowAfterAskUser: true,
        });
      } else if (waitingMessageTs) {
        try {
          await typedClient.apiCall('chat.delete', {
            channel: typedMessage.channel!,
            ts: waitingMessageTs,
          });
        } catch (error) {
          const code = (error as { data?: { error?: string } }).data?.error;
          if (code !== 'message_not_found') {
            console.error('Error deleting Slack activity placeholder:', error);
            undeletedStreamTs.add(waitingMessageTs);
          }
        } finally {
          waitingMessageTs = null;
        }
      }
    };
    // A card this reader may not see ends the turn as one with no card ends: no placeholder left behind.
    const showHeldRecordCard = async (): Promise<void> => {
      if (askUserCards.end() === 'withheld') await settleActivityMessage();
      await queuedStreamAppend;
    };

    const handleAskUserQuestion = (
      payload: AskUserQuestionEvent,
      fromToolCall: boolean,
    ): void => {
      const questionText = askUserText(payload);
      if (!questionText) {
        console.error(
          'Slack ask-user payload had no questions:',
          JSON.stringify(payload).slice(0, 500),
        );
        return;
      }
      // TOOL_CALL_ARGS, TOOL_CALL_RESULT and CUSTOM all carry the card; the card turn posts one, from the server's card.
      askUserCards.frame(payload, fromToolCall);
      if (askUserShown) {
        return;
      }

      ignoreAnswerChunks = true;
      askUserShown = true;
      clearAnswerFlushTimer();
      pendingAppendText = '';
      streamedAnswerLength = 0;
      pendingActivityUpdate = false;
      if (activityFlushTimer) {
        clearTimeout(activityFlushTimer);
        activityFlushTimer = null;
      }
    };

    const handleArtifact = (artifact: {
      fileName?: string;
      downloadUrl?: string;
      recordId?: string;
      visibility?: string;
    }): void => {
      if (artifact.visibility === "STAGING") {
        return;
      }
      const fileName =
        typeof artifact.fileName === "string" && artifact.fileName.trim()
          ? artifact.fileName.trim()
          : "artifact";
      const recordId =
        typeof artifact.recordId === "string" ? artifact.recordId.trim() : "";
      const link = resolveSlackArtifactLink({
        recordId,
        downloadUrl:
          typeof artifact.downloadUrl === "string"
            ? artifact.downloadUrl
            : undefined,
      });
      if (!link) {
        return;
      }
      const dedupeKey = recordId || link;
      if (postedArtifactKeys.has(dedupeKey) || postedArtifactKeys.has(link)) {
        return;
      }
      postedArtifactKeys.add(dedupeKey);
      postedArtifactKeys.add(link);
      const text = `*Artifact:* ${slackArtifactLink(link, fileName)}`;
      queuedStreamAppend = queuedStreamAppend
        .then(async () => {
          await typedClient.chat.postMessage({
            channel: typedMessage.channel!,
            thread_ts: threadId,
            text: truncateForSlack(text),
            ...NO_UNFURL_OPTIONS,
          });
        })
        .catch((error) => {
          console.error("Error posting Slack artifact link:", error);
        });
    };

    const resetAnswerStream = (): void => {
      clearAnswerFlushTimer();
      pendingAppendText = '';
      streamedAnswerLength = 0;
      queuedStreamAppend = queuedStreamAppend
        .then(async () => deleteStreamMessages())
        .catch((error: unknown) => {
          console.error('Error clearing Slack answer preamble:', error);
        });
    };

    const dropAttempt = (): void => {
      scheduleActivityUpdate();
      // A table in the failed attempt paused streaming; its retry may have none.
      if (tablePauseHintSent) {
        resetAnswerStream();
        // With no stream open yet, the hint replaced the activity message.
        queuedStreamAppend = queuedStreamAppend
          .then(async () => {
          await updateActivityMessage(activityBuilder.format());
        })
          .catch((error: unknown) => {
            console.error(
              'Error restoring Slack activity after a discard:',
              error,
            );
          });
      }
      tableStreamingDisabled = false;
      streamTableProbeText = '';
      tablePauseHintSent = false;
    };

    const streamCallbacks: SlackAGUICallbacks = {
      ...slackActivityCallbacks(activityBuilder, scheduleActivityUpdate),
      onModelCallDiscarded: () => {
        activityBuilder.dropTrailingReasoning();
        dropAttempt();
      },
      onAnswerTakenBack: () => {
        activityBuilder.clear();
        dropAttempt();
      },
      onAnswerAccumulated: handleAnswerAccumulated,
      onClearAnswerPreamble: resetAnswerStream,
      onAskUserQuestion: handleAskUserQuestion,
      onArtifact: handleArtifact,
      onConversationCreated: (conversationId) => {
        conversationPersistPromise = persistConversationId(conversationId);
      },
      onComplete: (conv) => {
        completionConversation = conv as ConversationData["conversation"];
      },
      onHandOff: (waiting) => {
        handOff = waiting;
      },
      onError: (message) => {
        streamErrorMessage = resolveSlackErrorMessage(message);
      },
    };
    const aguiHandler = createSlackAGUIEventHandler(
      askUserCards.wrap(streamCallbacks),
    );

    const pushTextToSlackStream = async (text: string): Promise<void> => {
      // Bail out early if the stream is already stopped or an error was recorded —
      // prevents the independent-catch queue items from firing redundant API calls.
      if (streamStopped || streamErrorMessage) {
        return;
      }

      if (text.length === 0) {
        return;
      }

      // Raw `[source](refN)` becomes broken `<refN|source>` in Slack mrkdwn.
      text = stripTinyRefCitationLinks(text);
      text = text.replace(INLINE_RECORD_CITATION_LINK_PATTERN, "");
      text = parseArtifactMarkers(text).text;
      if (text.length === 0) {
        return;
      }

      const renderedDeltaText = markdownToSlackMrkdwn(text, {
        preserveTrailingWhitespace: true,
      });
      if (renderedDeltaText.length === 0) {
        return;
      }

      const markdownChunks = splitByLengthPreferringNewlines(
        renderedDeltaText,
        SLACK_STREAM_MARKDOWN_LIMIT,
      );
      if (markdownChunks.length === 0) {
        return;
      }

      for (let chunk of markdownChunks) {
        while (chunk.length > 0) {
          if (streamStopped || streamErrorMessage) {
            return;
          }

          // If this chunk would overflow the current message, split at a clean boundary first
          if (streamTs && streamCharCount + chunk.length > SLACK_STREAM_MESSAGE_CHAR_LIMIT) {
            const spaceLeft = SLACK_STREAM_MESSAGE_CHAR_LIMIT - streamCharCount;

            if (spaceLeft > 0) {
              // Prefer splitting at the last newline within the remaining space
              const candidate = chunk.slice(0, spaceLeft);
              const lastNewline = candidate.lastIndexOf("\n");
              const splitIndex = lastNewline > -1 ? lastNewline + 1 : spaceLeft;
              const fitsInCurrent = chunk.slice(0, splitIndex);

              if (fitsInCurrent.length > 0) {
                await typedClient.apiCall("chat.appendStream", {
                  channel: typedMessage.channel!,
                  ts: streamTs,
                  markdown_text: fitsInCurrent,
                });
                streamCharCount += fitsInCurrent.length;
              }
              chunk = chunk.slice(splitIndex);
            }

            await rolloverSlackStream();
            continue; // re-evaluate the overflow with a fresh streamCharCount = 0
          }

          // No overflow — start a new stream or append to existing
          if (!streamTs) {
            const startStreamResult = (await typedClient.apiCall(
              "chat.startStream",
              {
                channel: typedMessage.channel!,
                thread_ts: threadId,
                markdown_text: chunk,
                ...NO_UNFURL_OPTIONS,
                ...streamRecipientPayload,
              },
            )) as StreamStartResult;

            if (!startStreamResult.ts) {
              throw new Error("Failed to start Slack stream");
            }
            streamTs = startStreamResult.ts;
            streamCharCount = chunk.length;
            // Keep the activity message above the answer stream.
          } else {
            await typedClient.apiCall("chat.appendStream", {
              channel: typedMessage.channel!,
              ts: streamTs,
              markdown_text: chunk,
            });
            streamCharCount += chunk.length;
          }
          break; // chunk fully consumed
        }
      }
    };

    const flushPendingAppend = (): void => {
      clearAnswerFlushTimer();
      const textToAppend = pendingAppendText;
      if (!textToAppend) {
        return;
      }

      pendingAppendText = "";
      queuedStreamAppend = queuedStreamAppend
        .then(async () => pushTextToSlackStream(textToAppend))
        .catch((error) => {
          console.error("Error appending Slack stream text:", error);
          if (!streamErrorMessage) {
            streamErrorMessage = STREAM_FAILURE_MESSAGE;
          }
        });
    };

    const sendTableStreamingPausedHint = async (): Promise<void> => {
      if (tablePauseHintSent) {
        return;
      }
      tablePauseHintSent = true;

      if (streamTs) {
        if (streamStopped || streamErrorMessage) {
          return;
        }

        const renderedHint = markdownToSlackMrkdwn(TABLE_STREAMING_PAUSED_HINT, {
          preserveTrailingWhitespace: true,
        });
        if (!renderedHint) {
          return;
        }

        try {
          await typedClient.apiCall("chat.appendStream", {
            channel: typedMessage.channel!,
            ts: streamTs,
            markdown_text: renderedHint,
          });
        } catch (error) {
          console.error("Error appending Slack table formatting hint:", error);
        }
        return;
      }

      if (!waitingMessageTs) {
        return;
      }

      try {
        await typedClient.chat.update({
          channel: typedMessage.channel!,
          ts: waitingMessageTs,
          text: TABLE_STREAMING_PAUSED_HINT,
          ...NO_UNFURL_OPTIONS,
        });
      } catch (error) {
        console.error("Error updating Slack waiting message with table hint:", error);
      }
    };

    /**
     * The run stopped for an approval (D-SLACK-ASK): the thread says what waits and links the conversation in
     * PipesHub; the activity stays above it and nothing streamed is left half-written. Node posts the answer here
     * once the run goes on.
     */
    const postHandOff = async (waiting: SlackHandOff): Promise<void> => {
      await persistConversationId(waiting.conversationId);
      await conversationPersistPromise;
      if (streamTs) {
        await deleteStreamMessages();
      }
      const words = handOffText(waiting, getFrontendBaseUrl());
      if (activityBuilder.hasTimeline()) {
        activityBuilder.setStatus("");
        await updateActivityMessage(activityBuilder.format());
        await typedClient.chat.postMessage({
          channel: handOffChannel,
          thread_ts: threadId,
          text: truncateForSlack(words),
          ...NO_UNFURL_OPTIONS,
        });
      } else {
        await sendOrUpdateNonStreamMessage(words);
      }
    };

    await new Promise<void>((resolve, reject) => {
      responseStream.setEncoding("utf8");
      let settled = false;

      const cleanupListeners = (): void => {
        responseStream.removeListener("data", onData);
        responseStream.removeListener("end", onEnd);
        responseStream.removeListener("error", onError);
      };

      const resolveOnce = (): void => {
        if (settled) {
          return;
        }
        settled = true;
        cleanupListeners();
        resolve();
      };

      const rejectOnce = (error: unknown): void => {
        if (settled) {
          return;
        }
        settled = true;
        cleanupListeners();
        reject(error);
      };

      const onData = (chunk: string): void => {
        sseBuffer += chunk;
        const { events, remainder } = parseSSEEvents(sseBuffer);
        sseBuffer = remainder;

        for (const evt of events) {
          try {
            aguiHandler(evt);
          } catch (error) {
            console.error("Error handling AG-UI stream event:", error);
            continue;
          }
          if (streamErrorMessage) {
            resolveOnce();
            return;
          }
        }
      };

      const onEnd = (): void => {
        resolveOnce();
      };

      const onError = (error: unknown): void => {
        rejectOnce(error);
      };

      responseStream.on("data", onData);
      responseStream.on("end", onEnd);
      responseStream.on("error", onError);
    }).catch(async (error: unknown) => {
      // A stream that failed before the turn's conversation came still shows its question (neutral names).
      await showHeldRecordCard();
      throw error;
    });

    clearAnswerFlushTimer();
    if (activityFlushTimer) {
      clearTimeout(activityFlushTimer);
      activityFlushTimer = null;
    }
    flushPendingAppend();
    // Never flush activity after ask-user — that would wipe the questions text.
    if (!askUserShown) {
      flushActivityUpdate();
    } else {
      pendingActivityUpdate = false;
    }
    await Promise.all([queuedStreamAppend, queuedActivityUpdate]);
    await showHeldRecordCard();

    if (streamErrorMessage) {
      if (streamTs) {
        const stopStreamSucceeded = await stopSlackStream(streamErrorMessage);
        if (!stopStreamSucceeded) {
          await sendOrUpdateNonStreamMessage(streamErrorMessage);
        }
      } else {
        await sendOrUpdateNonStreamMessage(streamErrorMessage);
      }
      return;
    }

    if (handOff !== null) {
      await postHandOff(handOff);
      return;
    }

    const conversationData =
      completionConversation as ConversationData["conversation"] | null;

    if (conversationData?._id) {
      await persistConversationId(conversationData._id);
    }

    // Ask-user parks the turn on clarification — no bot_response required.
    // Only live SSE ask-user events count (TOOL_CALL_ARGS / CUSTOM). Do not
    // re-read historical ask_user tool_calls from conversation.messages — that
    // re-posts old questions on the next turn instead of the real answer.
    if (askUserShown) {
      if (streamTs) {
        await deleteStreamMessages();
      }
      await conversationPersistPromise;
      if (!conversationData && !conversationPersisted) {
        await sendOrUpdateNonStreamMessage(
          "Received an incomplete response from the backend. Please try again later.",
        );
      }
      return;
    }

    if (!conversationData) {
      const incompleteResponseMessage =
        "Received an incomplete response from the backend. Please try again later.";
      if (streamTs) {
        const stopStreamSucceeded = await stopSlackStream(incompleteResponseMessage);
        if (!stopStreamSucceeded) {
          await sendOrUpdateNonStreamMessage(incompleteResponseMessage);
        }
      } else {
        await sendOrUpdateNonStreamMessage(incompleteResponseMessage);
      }
      return;
    }

    const finalRow = finalTurnRow(conversationData.messages);
    if (finalRow?.messageType === 'error') {
      // A failed turn streams its error text as answer text; replace that copy so it shows once.
      await deleteStreamMessages();
      await sendOrUpdateNonStreamMessage(slackFailureText(finalRow));
      return;
    }
    // The turn's last row is not an error, so the newest answer is this turn's.
    const botResponse = newestBotResponse(conversationData.messages);
    if (!botResponse) {
      const invalidResponseMessage =
        "Received an unexpected response format from the backend. Please try again later.";
      if (streamTs) {
        const stopStreamSucceeded = await stopSlackStream(invalidResponseMessage);
        if (!stopStreamSucceeded) {
          await sendOrUpdateNonStreamMessage(invalidResponseMessage);
        }
      } else {
        await sendOrUpdateNonStreamMessage(invalidResponseMessage);
      }
      return;
    }

    // Closed only as the run ended: nothing said so before.
    if (botResponse.answerHidden != null) activityBuilder.clear();

    await settleActivityMessage();

    if (
      !streamTs &&
      undeletedStreamTs.size === 0 &&
      !tableStreamingDisabled &&
      botResponse.content
    ) {
      await pushTextToSlackStream(botResponse.content);
    }

    // The same composition Node posts when a run ends after its stream handed off (ADR-OWD-09 D-SLACK-ASK).
    const finished = await finishedAnswer(botResponse);
    const finalChunks = finished.answer;

    const [firstFinalChunk, ...remainingFinalChunks] = finalChunks;

    if (firstFinalChunk) {
      let firstChunkSent = false;
      // The finished answer replaces a message that could not be deleted.
      streamTs ??= [...undeletedStreamTs][0] ?? null;

      if (streamTs) {
        await stopSlackStream();

        // Delete any earlier rolled-over stream messages — the final blocks
        // represent the full answer so those partial-text messages are redundant.
        for (const oldTs of rolledOverStreamTs) {
          try {
            await typedClient.apiCall("chat.delete", {
              channel: typedMessage.channel!,
              ts: oldTs,
            });
          } catch (deleteError) {
            const code = (deleteError as { data?: { error?: string } }).data?.error;
            if (code !== "message_not_found") {
              console.error("Error deleting rolled-over stream message:", deleteError);
              undeletedStreamTs.add(oldTs);
            }
          }
        }
        rolledOverStreamTs = [];

        try {
          await typedClient.chat.update({
            channel: typedMessage.channel!,
            ts: streamTs,
            text: "",
            blocks: firstFinalChunk,
            ...NO_UNFURL_OPTIONS,
          });
          undeletedStreamTs.delete(streamTs);
          firstChunkSent = true;
        } catch (updateError) {
          console.error(
            "Error updating final streamed Slack message with blocks, trying delete and repost:",
            updateError,
          );
          try {
            try {
              await typedClient.apiCall("chat.delete", {
                channel: typedMessage.channel!,
                ts: streamTs,
              });
            } catch (deleteError) {
              // If the message is already gone, we can still post a fresh one
              const code = (deleteError as { data?: { error?: string } }).data?.error;
              if (
                code !== 'message_not_found' &&
                !undeletedStreamTs.has(streamTs)
              ) {
                throw deleteError;
              }
            }
            await typedClient.chat.postMessage({
              channel: typedMessage.channel!,
              thread_ts: threadId,
              text: "",
              blocks: firstFinalChunk,
              ...NO_UNFURL_OPTIONS,
            });
            firstChunkSent = true;
          } catch (replacementError) {
            console.error(
              "Error replacing failed streamed Slack message, sending fallback error message:",
              replacementError,
            );
            await typedClient.chat.postMessage({
              channel: typedMessage.channel!,
              thread_ts: threadId,
              text: FAILED_RESPONSE_GENERATION_MESSAGE,
              ...NO_UNFURL_OPTIONS,
            });
          }
        }
      } else {
        // Post answer as a new message so the activity timeline stays above it.
        await typedClient.chat.postMessage({
          channel: typedMessage.channel!,
          thread_ts: threadId,
          text: "",
          blocks: firstFinalChunk,
          ...NO_UNFURL_OPTIONS,
        });
        firstChunkSent = true;
      }

      if (firstChunkSent) {
        for (const remainingChunk of remainingFinalChunks) {
          await postThreadChunkMessage(remainingChunk);
        }
        // A limit's cut-short notice (BUDGETEND), then the sources.
        for (const followUp of finished.followUps) {
          await postThreadChunkMessage(followUp);
        }
      }
    }

    // Post artifact record links after the answer (mirrors frontend Artifacts panel).
    // Markers often use `record:<id>` placeholders rather than signed download URLs.
    for (const artifact of finished.artifacts) {
      if (postedArtifactKeys.has(artifact.key) || postedArtifactKeys.has(artifact.link)) {
        continue;
      }
      postedArtifactKeys.add(artifact.key);
      postedArtifactKeys.add(artifact.link);
      await typedClient.chat.postMessage({
        channel: typedMessage.channel!,
        thread_ts: threadId,
        text: truncateForSlack(artifact.text),
        ...NO_UNFURL_OPTIONS,
      });
    }
  } catch (error) {
    try {
      const errorMessage = await resolveSlackErrorMessageAsync(error);
      if (streamTs) {
        const stopStreamSucceeded = await stopSlackStream(errorMessage);
        if (!stopStreamSucceeded) {
          await sendOrUpdateNonStreamMessage(errorMessage);
        }
      } else {
        await sendOrUpdateNonStreamMessage(errorMessage);
      }
    } catch (handlerError) {
      console.error("Error in Slack message error handler:", handlerError);
    }
  } finally {
    await queuedStreamAppend;
    for (const ts of undeletedStreamTs) {
      // Slack changes no message whose stream is still open.
      try {
        await typedClient.apiCall('chat.stopStream', {
          channel: typedMessage.channel,
          ts,
        });
      } catch (stopError) {
        const code = (stopError as { data?: { error?: string } }).data?.error;
        if (code !== 'message_not_in_streaming_state') {
          console.error('Error stopping Slack stream:', stopError);
        }
      }
      try {
        await typedClient.apiCall('chat.delete', {
          channel: typedMessage.channel,
          ts,
        });
      } catch (deleteError) {
        const code = (deleteError as { data?: { error?: string } }).data?.error;
        if (code === 'message_not_found') {
          continue;
        }
        console.error('Error deleting Slack stream message:', deleteError);
        try {
          await typedClient.chat.update({
            channel: typedMessage.channel,
            ts,
            text: REMOVED_MESSAGE,
            blocks: [],
            ...NO_UNFURL_OPTIONS,
          });
        } catch (updateError) {
          console.error('Error emptying Slack stream message:', updateError);
        }
      }
    }
  }
}

// Handle DMs via message.im events.
app.message(async ({ message, client, context }) => {
  if (!message || typeof message !== "object") {
    return;
  }

  const typedMessage = message as SlackMessagePayload;
  const typedClient = client as unknown as TypedSlackClient;
  const typedContext = context as TypedSlackContext;

  if (isIgnoredSlackMessage(typedMessage, typedContext)) {
    return;
  }

  const isDirectMessage = typedMessage.channel?.startsWith("D") || false;
  if (!isDirectMessage) {
    return;
  }

  const resolvedSlackBot = await resolveSlackBotForEvent(getCurrentMatchedSlackBot);
  let caller: AdmittedSlackCaller | null;
  try {
    caller = await admitSlackCaller(typedClient, typedMessage, typedContext, resolvedSlackBot);
  } catch (error) {
    console.error("Error admitting Slack DM sender:", error instanceof Error ? error.message : String(error));
    await sendUserFacingSlackErrorMessage(typedClient, typedMessage, SLACK_REFUSAL_TEXT.unverified);
    return;
  }
  if (!caller) return;
  const { shouldAnswer, hasSupported } = await handleIncomingAttachments(
    typedClient,
    typedMessage,
    typedContext.botUserId,
  );
  if (!shouldAnswer) return;

  let query = await resolveMentionsInText(typedMessage.text, typedClient);
  if (!query) {
    if (hasSupported) query = "See below attached file(s).";
    else query = "Hi";
  }

  try {
    await processSlackMessage(
      typedMessage,
      typedClient,
      typedContext,
      query,
      resolvedSlackBot,
      caller,
    );
  } catch (error) {
    console.error("Error handling DM message:", error);
    await sendUserFacingSlackErrorMessage(typedClient, typedMessage, error);
  }
});

// Handle @mentions in channels via app_mention events.
app.event("app_mention", async ({ event, client, context }) => {
  const typedMessage = event as unknown as SlackMessagePayload;
  const typedClient = client as unknown as TypedSlackClient;
  const typedContext = context as TypedSlackContext;
  if (isIgnoredSlackMessage(typedMessage, typedContext)) {
    return;
  }

  const resolvedSlackBot = await resolveSlackBotForEvent(getCurrentMatchedSlackBot);
  if (!resolvedSlackBot) return;
  // Asked once for the whole message, of Slack by the bot's own token: Bolt's context can lack it (`authorizeFn`).
  const own = await resolveOwnBotIdentity(
    typedClient,
    `${resolvedSlackBot.botId}:${resolvedSlackBot.botToken}`,
    typedContext.botUserId,
  );
  let caller: AdmittedSlackCaller | null;
  try {
    caller = await admitSlackCaller(typedClient, typedMessage, typedContext, {
      ...resolvedSlackBot,
      teamId: resolvedSlackBot.teamId ?? own.teamId,
    });
  } catch (error) {
    console.error("Error admitting Slack mention sender:", error instanceof Error ? error.message : String(error));
    await sendUserFacingSlackErrorMessage(typedClient, typedMessage, SLACK_REFUSAL_TEXT.unverified);
    return;
  }
  if (!caller) return;
  const { shouldAnswer, hasSupported } = await handleIncomingAttachments(
    typedClient,
    typedMessage,
    own.userId,
  );
  if (!shouldAnswer) return;

  let query = await resolveMentionsInText(typedMessage.text, typedClient);
  if (!query) {
    if (hasSupported) query = "Attached file(s).";
    else query = "Hi";
  }

  try {
    const thread = await fetchThreadContext(typedClient, typedMessage);
    const contextualQuery = await buildQueryWithThreadContext(
      typedClient,
      thread.messages,
      query,
      typedMessage.user,
      own.userId,
    );
    const threadFiles = collectThreadFiles(typedMessage, thread, own);
    await processSlackMessage(
      typedMessage,
      typedClient,
      typedContext,
      contextualQuery,
      resolvedSlackBot,
      caller,
      threadFiles,
    );
  } catch (error) {
    console.error("Error handling app mention:", error);
    await sendUserFacingSlackErrorMessage(typedClient, typedMessage, error);
  }
});

(async () => {
  // Same Redis bootstrap contract as Application.initialize(): this is its
  // own process, so without it ConfigService -> KV store resolves REDIS_MODE
  // against a registry that only knows the OSS modes.
  await RedisConnectionProviderFactory.ensureProviderModuleLoaded();
  await getPreparedRedisProvider();

  // No MongoDB connection (or legacy-index cleanup) when the document store is PostgreSQL.
  if (usesMongo()) await connect();
  // Same document-store wiring as the API: a no-op on Mongo, the PostgreSQL runtime under DOC_STORE=postgres.
  // the bot runs no dispatcher or sweeper, so it needs no jobs login
  await initDocStore(process.env.APP_VERSION ?? 'dev', { jobs: false });

  // Drop legacy threadId + botId index if it exists
  if (usesMongo()) await dropLegacyThreadBotIndex();
  if (usesMongo()) await dropPreOrgSlackUserLinkIndex();

  await app.start(process.env.SLACK_BOT_PORT || 3020);
  console.log("Bolt app is running on 3020.");
})();
