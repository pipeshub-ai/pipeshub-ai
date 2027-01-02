export const mailConfigUrl = 'api/v1/configurationManager/smtpConfig';
/** Service-to-service read (FETCH_CONFIG scoped JWT). User JWT + admin check is not required. */
export const mailConfigInternalUrl =
  'api/v1/configurationManager/internal/smtpConfig';
export const ORG_CREATED_EVENT = 'org_created';

/** The app's screen languages; keep in step with frontend/lib/i18n/supported-languages.ts. */
export const SCREEN_LANGUAGES = [
  'en-US',
  'de-DE',
  'es-ES',
  'en-IN',
  'hi-IN',
  'ko-KR',
  'zh-TW',
  'zh-SG',
  'zh-CN',
  'cs-CZ',
  'it-IT',
] as const;
