export interface SmtpConfig {
  username?: string;
  password?: string;
  host: string;
  fromEmail: string;
  port: number;
  /**
   * `false`: nothing is sent, the login included, without TLS. `true`: an admin accepted a server without STARTTLS.
   * Absent: saved before this setting existed; as `false` on the hardened security profile, else STARTTLS is used when
   * the server offers it, as before.
   */
  allowUnencrypted?: boolean;
  /** Connect to this address of the host instead of looking it up again; null: the host may not be reached. Never stored. */
  connectAddress?: string | null;
}

export interface MailBody {
  orgId?: string;
  productName?: string;
  emailTemplateType: string;
  isAutoEmail?: boolean;
  fromEmailDomain?: string;
  sendEmailTo?: string[];
  subject?: string;
  templateData?: Record<string, any>;
  sendCcTo?: string[];
  replyTo?: string;
  attachments?: any[];
}

export enum EmailTemplateType {
  LoginWithOtp = 'loginWithOTP',
  ResetPassword = 'resetPassword',
  ResetEmail = 'resetEmail',
  EmailChangeNotice = 'emailChangeNotice',
  AccountCreation = 'accountCreation',
  OrgEmailVerification = 'orgEmailVerification',
  AppuserInvite = 'appuserInvite',
  SuspiciousLoginAttempt = 'suspiciousLoginAttempt',
  DomainLimitReached = 'domainLimitReached',
  JoinRequestNotify = 'joinRequestNotify',
  JoinRequestDecision = 'joinRequestDecision',
  ScheduledRunEnded = 'scheduledRunEnded',
  SandboxCapacityAlert = 'sandboxCapacityAlert',
  ConnectorAccountConnect = 'connectorAccountConnect',
  LicenseGraceReminder = 'licenseGraceReminder',
  Notification = 'notification',
  SupportRequest = 'supportRequest',
  FeedbackReceived = 'feedbackReceived',
  FeedbackCopy = 'feedbackCopy',
}
