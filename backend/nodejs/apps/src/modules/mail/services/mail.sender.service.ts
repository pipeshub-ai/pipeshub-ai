import { inject, injectable, optional } from 'inversify';
import nodemailer from 'nodemailer';
import type { Transporter } from 'nodemailer';
import { Logger } from '../../../libs/services/logger.service';
import { BadRequestError } from '../../../libs/errors/http.errors';
import { AppConfig } from '../../tokens_manager/config/config';
import { MailBody, SmtpConfig } from '../middlewares/types';
import { getMailLogRepository } from '../../../libs/repositories/mail-log';
import { forOrg, getCurrentOrgId } from '../../../libs/context/orgContext';
import { inInstallOrg } from '../../../libs/repositories/identity/install-org';
import { getEmailContent, getEmailText } from '../utils/email-content';
import { classifyError, levelFor } from '../../../libs/utils/error-class';
import { hardenedProfile } from '../../../libs/utils/security-profile';
import {
  smtpEncryptionNeverChosen,
  smtpTransportOptions,
} from '../utils/smtp-transport';
import {
  classifyMailError,
  mailErrorClass,
  MailSendResult,
  SMTP_CONNECTION_ERROR_CODES,
  SMTP_DEADLINE_ERROR_CODE,
  smtpProblemOf,
} from '../types/mail-event.types';

export const SMTP_SEND_DEADLINE_MS = 120_000;
export const SMTP_SYNC_SEND_DEADLINE_MS = 25_000;
const SMTP_POOL_MAX_CONNECTIONS = 5;
const SMTP_POOL_MAX_MESSAGES = 100;
export const SMTP_CIRCUIT_FAILURE_THRESHOLD = 5;
export const SMTP_CIRCUIT_COOLDOWN_MS = 60_000;

/** The stored SMTP settings could not be read; unlike missing settings, worth retrying. */
export class SmtpSettingsUnreadableError extends Error {
  constructor(readonly reason: unknown) {
    super('Could not read the SMTP settings');
    this.name = 'SmtpSettingsUnreadableError';
  }
}

interface PooledTransport {
  key: string;
  transporter: Transporter;
  inFlight: number;
}

function smtpConfigKey(smtpConfig: SmtpConfig): string {
  return JSON.stringify([
    smtpConfig.host,
    smtpConfig.port,
    smtpConfig.username,
    smtpConfig.password,
    smtpConfig.connectAddress,
    smtpConfig.allowUnencrypted,
  ]);
}

function errorCode(error: unknown): string | undefined {
  const code = (error as { code?: unknown } | null)?.code;
  return typeof code === 'string' ? code : undefined;
}

/** SMTP delivery, shared by the HTTP route and the broker consumer. */
/**
 * Headers a caller inside the process may add to one outgoing mail. Anything else is refused, so a value that came from a request can
 * never name an arbitrary header. This is an argument of `send()`, not a field of `MailBody`: it is not part of the HTTP API.
 */
export interface MailSendHeaders {
  'Message-ID'?: string;
  'List-Unsubscribe'?: string;
  'List-Unsubscribe-Post'?: string;
  'Auto-Submitted'?: string;
  /** The message's origination date, for mail sent after the moment it describes. Unset, the transport uses the time of sending. */
  Date?: Date;
}

const ALLOWED_MAIL_HEADERS = [
  'Message-ID',
  'List-Unsubscribe',
  'List-Unsubscribe-Post',
  'Auto-Submitted',
  'Date',
] as const;
/**
 * How far a caller's `Date` may be from the time of sending. Mail clients sort by `Date`, so a date far in the past buries the message and
 * one in the future pins it above newer mail; spam filters also score a `Date` that is days older than its delivery. The past bound
 * covers a send retried for a day; the future bound covers clock skew between hosts.
 */
export const MAX_MESSAGE_DATE_AGE_MS = 48 * 60 * 60 * 1000;
export const MAX_MESSAGE_DATE_AHEAD_MS = 5 * 60 * 1000;
const MAX_HEADER_VALUE_LENGTH = 998;
// `<left@right>`, each side a dot-atom (RFC 5322 3.6.4): one or more nonempty atoms joined by single dots, so `a..b`, `.a` and `a.` are refused.
// The lookaheads keep the length bounds: the left side at most 200 characters, the right side at most 253.
const MESSAGE_ID_PATTERN =
  /^<(?=[^@>]{1,200}@)[A-Za-z0-9_%+=-]+(?:\.[A-Za-z0-9_%+=-]+)*@(?=[^>]{1,253}>$)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*>$/;

/** The nodemailer options for the extra headers, or the reason they are refused. */
export function buildMailHeaders(
  extra?: MailSendHeaders,
  now: number = Date.now(),
):
  | { messageId?: string; date?: Date; headers?: Record<string, string> }
  | { error: string } {
  if (!extra) {
    return {};
  }
  const out: Record<string, string> = {};
  let messageId: string | undefined;
  let date: Date | undefined;
  for (const [name, value] of Object.entries(extra)) {
    if (!(ALLOWED_MAIL_HEADERS as readonly string[]).includes(name)) {
      return { error: 'Mail header is not allowed' };
    }
    if (value === undefined) {
      // An optional header left unset is an omitted header, not an invalid one.
      continue;
    }
    if (name === 'Date') {
      if (!(value instanceof Date) || !Number.isFinite(value.getTime())) {
        return { error: 'Date is not valid' };
      }
      const ahead = value.getTime() - now;
      if (
        ahead < -MAX_MESSAGE_DATE_AGE_MS ||
        ahead > MAX_MESSAGE_DATE_AHEAD_MS
      ) {
        return { error: 'Date is too far from the time of sending' };
      }
      // a copy: the send awaits the stored settings before the transport reads it, and a caller's later change must not reach the message
      date = new Date(value.getTime());
      continue;
    }
    if (
      typeof value !== 'string' ||
      value.length === 0 ||
      value.length > MAX_HEADER_VALUE_LENGTH ||
      /[\r\n]/.test(value)
    ) {
      return { error: 'Mail header value is not valid' };
    }
    if (name === 'Message-ID') {
      if (!MESSAGE_ID_PATTERN.test(value)) {
        return { error: 'Message-ID is not valid' };
      }
      messageId = value;
    } else {
      out[name] = value;
    }
  }
  return {
    ...(messageId ? { messageId } : {}),
    ...(date ? { date } : {}),
    ...(Object.keys(out).length ? { headers: out } : {}),
  };
}

@injectable()
export class MailSenderService {
  private pooled?: PooledTransport;
  // Replaced pools keep running until their in-flight sends settle: closing
  // one mid-DATA looks like a transient failure and the retry duplicates it.
  private readonly draining = new Set<PooledTransport>();
  private circuit = { key: '', failures: 0, openUntil: 0 };
  private encryptionReminderLogged = false;

  constructor(
    // Resolved per call: an SMTP update rebinds AppConfig, and this outlives it.
    @inject('AppConfigProvider')
    private readonly getAppConfig: () => AppConfig,
    @inject('Logger') private readonly logger: Logger,
    // Another replica may have turned email off or deleted it; this process's
    // AppConfig only changes when the reload request reaches it.
    @inject('StoredSmtpConfig')
    @optional()
    private readonly readStoredSmtpConfig?: () => Promise<SmtpConfig | null>,
  ) {}

  /** Resolves the live SMTP config, or null when the org has not set one up. */
  getSmtpConfig(
    _orgId?: string,
  ): SmtpConfig | null | Promise<SmtpConfig | null> {
    const cached = (this.getAppConfig().smtp as SmtpConfig | undefined) ?? null;
    if (!this.readStoredSmtpConfig) {
      return cached;
    }
    // A replica that missed the reload must still see email turned back on.
    // An unreadable store must not look like missing settings, which callers
    // drop without retrying; with a loaded copy, send() re-reads and retries.
    return this.readStoredSmtpConfig().catch((error: unknown) => {
      if (cached) {
        return cached;
      }
      throw new SmtpSettingsUnreadableError(error);
    });
  }

  protected renderContent(
    emailTemplateType: string,
    templateData: Record<string, unknown>,
  ): string {
    return getEmailContent(emailTemplateType, templateData);
  }

  /** Releases pooled SMTP connections so shutdown is not held open. */
  close(): void {
    for (const pool of [this.pooled, ...this.draining]) {
      if (pool) this.closeQuietly(pool.transporter);
    }
    this.draining.clear();
    this.pooled = undefined;
  }

  private getTransporter(smtpConfig: SmtpConfig): PooledTransport {
    const key = smtpConfigKey(smtpConfig);
    if (this.pooled?.key === key) {
      return this.pooled;
    }

    if (this.pooled) {
      this.retire(this.pooled);
    }
    if (
      !this.encryptionReminderLogged &&
      smtpEncryptionNeverChosen(smtpConfig)
    ) {
      this.encryptionReminderLogged = true;
      this.logger.warn(
        hardenedProfile()
          ? 'The SMTP settings do not say whether mail must be encrypted; nothing is sent if the server does not offer STARTTLS, because PIPESHUB_HARDENED is on. Save them again in Workspace settings > Mail, allowing an unencrypted connection only for a relay on a trusted network'
          : 'The SMTP settings do not say whether mail must be encrypted; it is sent unencrypted if the server does not offer STARTTLS. Save them again in Workspace settings > Mail to require it, or set PIPESHUB_HARDENED=true',
      );
    }
    const transporter = nodemailer.createTransport({
      ...smtpTransportOptions(smtpConfig),
      pool: true,
      maxConnections: SMTP_POOL_MAX_CONNECTIONS,
      maxMessages: SMTP_POOL_MAX_MESSAGES,
    });
    this.pooled = { key, transporter, inFlight: 0 };
    return this.pooled;
  }

  private retire(pool: PooledTransport): void {
    if (pool.inFlight === 0) {
      this.closeQuietly(pool.transporter);
    } else {
      this.draining.add(pool);
    }
  }

  private closeQuietly(transporter: Transporter): void {
    try {
      transporter.close();
    } catch {}
  }

  private onSendSettled(pool: PooledTransport): void {
    pool.inFlight -= 1;
    if (pool.inFlight === 0 && this.draining.delete(pool)) {
      this.closeQuietly(pool.transporter);
    }
  }

  private circuitOpenUntil(key: string): number | null {
    if (this.circuit.key !== key) {
      this.circuit = { key, failures: 0, openUntil: 0 };
    }
    return Date.now() < this.circuit.openUntil ? this.circuit.openUntil : null;
  }

  private recordConnectionFailure(key: string): void {
    if (this.circuit.key !== key) return;
    this.circuit.failures += 1;
    // Past the threshold every failure re-opens, so a failed probe after the
    // cooldown trips straight back instead of needing N more failures.
    if (this.circuit.failures >= SMTP_CIRCUIT_FAILURE_THRESHOLD) {
      this.circuit.openUntil = Date.now() + SMTP_CIRCUIT_COOLDOWN_MS;
      // The server's fault, not ours: WARNING (`unavailable`); the jobs it fails report their own outcome.
      this.logger.warn('SMTP server unreachable; pausing sends', {
        error_class: 'unavailable',
        consecutive_failures: this.circuit.failures,
        cooldown_ms: SMTP_CIRCUIT_COOLDOWN_MS,
      });
    }
  }

  private recordSuccess(key: string): void {
    if (this.circuit.key === key) {
      this.circuit.failures = 0;
      this.circuit.openUntil = 0;
    }
  }

  private async sendWithDeadline(
    pool: PooledTransport,
    message: Parameters<Transporter['sendMail']>[0],
    deadlineMs: number,
  ): Promise<void> {
    let timer: NodeJS.Timeout | undefined;
    // Keep a handle: Promise.race does not cancel sendMail, and a consumer
    // retry while it is still running can deliver the same email twice.
    pool.inFlight += 1;
    const sendPromise = pool.transporter
      .sendMail(message)
      .finally(() => this.onSendSettled(pool));
    const deadline = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        reject(
          Object.assign(
            new Error(`SMTP send exceeded ${deadlineMs}ms deadline`),
            { code: SMTP_DEADLINE_ERROR_CODE },
          ),
        );
      }, deadlineMs);
    });

    try {
      await Promise.race([sendPromise, deadline]);
    } catch (error) {
      if (errorCode(error) === SMTP_DEADLINE_ERROR_CODE) {
        void sendPromise.then(
          () =>
            this.logger.warn(
              'SMTP send completed after deadline; skipped retry to avoid duplicate',
            ),
          // The class only: the server's reply quotes the recipient.
          (err) =>
            this.logger.warn('SMTP send failed after deadline', {
              error_class: mailErrorClass(err),
            }),
        );
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Not awaited: the email is already delivered, so the audit write must not
   * spend the send budget or turn a delivery into a failed, retried send.
   */
  private recordAudit(bodyData: MailBody, smtpConfig: SmtpConfig): void {
    // The class and type only: a store's error message can quote the record it refused, recipients included.
    const logFailure = (persistError: unknown) => {
      const errorClass = classifyError(persistError);
      this.logger[levelFor(errorClass)](
        'Mail sent but audit record failed to save',
        {
          error_class: errorClass,
          error_type:
            persistError instanceof Error
              ? persistError.name
              : typeof persistError,
          outcome: 'failure',
        },
      );
    };
    try {
      const write = (): Promise<void> =>
        getMailLogRepository().record({
          orgId: bodyData.orgId,
          subject: bodyData.subject,
          from: smtpConfig.fromEmail,
          to: bodyData.sendEmailTo,
          cc: bodyData.sendCcTo ? bodyData.sendCcTo : [],
          emailTemplateType: bodyData.emailTemplateType,
        });
      // The route is called by a service with only a scoped token, so no org is bound: use the one named on the mail, else (a sign-in code
      // before any user is known) the install's organisation.
      const run =
        getCurrentOrgId() === undefined && bodyData.orgId
          ? forOrg(bodyData.orgId, 'mail.audit', write)
          : inInstallOrg('mail.audit', write, undefined);
      run.catch(logFailure);
    } catch (persistError) {
      logFailure(persistError);
    }
  }

  /** Returns the outcome instead of throwing, so the caller decides on retry. */
  async send(
    bodyData: MailBody,
    requestedConfig: SmtpConfig,
    deadlineMs: number = SMTP_SEND_DEADLINE_MS,
    extraHeaders?: MailSendHeaders,
  ): Promise<MailSendResult> {
    const mailHeaders = buildMailHeaders(extraHeaders);
    if ('error' in mailHeaders) {
      return {
        status: 'permanent',
        error: mailHeaders.error,
        errorClass: 'internal',
      };
    }
    let smtpConfig = requestedConfig;
    if (this.readStoredSmtpConfig) {
      let stored: SmtpConfig | null;
      try {
        stored = await this.readStoredSmtpConfig();
      } catch (error) {
        // DEBUG: every attempt reads the store, and the job's mail.send.end reports the outcome (`unavailable`).
        this.logger.debug(
          'Could not read the stored SMTP settings before sending',
          { error },
        );
        return {
          status: 'transient',
          error: 'Could not read the SMTP settings',
          errorClass: 'unavailable',
        };
      }
      if (!stored) {
        return {
          status: 'permanent',
          error: 'Email is turned off or not configured',
          errorClass: 'misconfigured',
        };
      }
      // The caller's copy can predate a host or credential change saved on another replica.
      smtpConfig = stored;
    }

    if (smtpConfig.connectAddress === null) {
      // Tried again like a server that is down: its name may lead outside the network again, or resolve again.
      return {
        status: 'transient',
        problem: 'unreachable',
        error: 'The SMTP server could not be reached',
        errorClass: 'unavailable',
      };
    }

    let emailContent: string;
    let textContent: string | undefined;
    try {
      emailContent = this.renderContent(
        bodyData.emailTemplateType!,
        bodyData.templateData!,
      );
      textContent = getEmailText(
        bodyData.emailTemplateType,
        bodyData.templateData ?? {},
      );
    } catch (error) {
      const message =
        error instanceof Error
          ? error.message
          : typeof error === 'string'
            ? error
            : 'Failed to render email template';
      // Not logged here: the caller reports the outcome once.
      return {
        status: 'permanent',
        error: message,
        errorClass: 'internal',
        // The template's own check of its data; an unknown template is our bug and stays a 500.
        ...(error instanceof BadRequestError
          ? { invalidTemplateData: true as const }
          : {}),
      };
    }

    const key = smtpConfigKey(smtpConfig);
    const openUntil = this.circuitOpenUntil(key);
    if (openUntil !== null) {
      return {
        status: 'unavailable',
        problem: 'unreachable',
        error: `SMTP server unreachable; sending paused until ${new Date(openUntil).toISOString()}`,
        errorClass: 'unavailable',
      };
    }

    try {
      await this.sendWithDeadline(
        this.getTransporter(smtpConfig),
        {
          from: smtpConfig.fromEmail,
          to: bodyData.sendEmailTo,
          cc: bodyData.sendCcTo,
          replyTo: bodyData.replyTo,
          subject: bodyData.subject,
          html: emailContent,
          ...(textContent === undefined ? {} : { text: textContent }),
          attachments: bodyData.attachments || [],
          ...mailHeaders,
        },
        deadlineMs,
      );
      this.recordSuccess(key);
      this.recordAudit(bodyData, smtpConfig);
      return { status: 'sent' };
    } catch (error) {
      const message =
        error instanceof Error
          ? error.message
          : typeof error === 'string'
            ? error
            : 'Failed to send email';
      const code = errorCode(error);
      if (code && SMTP_CONNECTION_ERROR_CODES.has(code)) {
        this.recordConnectionFailure(key);
      } else if (
        code === 'EAUTH' ||
        typeof (error as { responseCode?: unknown } | null)?.responseCode ===
          'number'
      ) {
        // The server answered, so it is reachable: the streak is not consecutive.
        this.recordSuccess(key);
      }
      // Not logged here: the caller reports the outcome once, and the message (the server's reply) quotes the recipient.
      const errorClass = mailErrorClass(error);
      const replyCode = Number(
        (error as { responseCode?: unknown } | null)?.responseCode,
      );
      const smtpCode =
        Number.isInteger(replyCode) && replyCode >= 200 && replyCode < 600
          ? replyCode
          : undefined;
      if (code === SMTP_DEADLINE_ERROR_CODE) {
        return { status: 'indeterminate', error: message, errorClass };
      }
      // An unknown template is a caller bug; replaying it fails identically.
      const kind =
        typeof error === 'string' ? 'permanent' : classifyMailError(error);
      const problem = smtpProblemOf(error);
      return {
        status: kind,
        error: message,
        errorClass,
        ...(smtpCode !== undefined && { smtpCode }),
        ...(problem && { problem }),
      };
    }
  }
}
