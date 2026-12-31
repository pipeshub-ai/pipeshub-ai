// ============================================================
// Mail / SMTP Types
// ============================================================

export interface SmtpConfig {
  host: string;
  port: number;
  fromEmail: string;
  username?: string;
  password?: string;
  /**
   * `true` accepts a server without STARTTLS; `false` refuses to send without TLS. Absent: saved before
   * this setting existed: as `false` on the hardened security profile, else STARTTLS is only used when the
   * server offers it.
   */
  allowUnencrypted?: boolean;
  inherited?: boolean;
  /** Absent means on; `false` means an admin turned email off. */
  enabled?: boolean;
}

export type SmtpFormData = {
  host: string;
  port: number | '';
  fromEmail: string;
  username: string;
  password: string;
  allowUnencrypted: boolean;
};

export type SmtpFormErrors = {
  host?: string;
  port?: string;
  fromEmail?: string;
};
