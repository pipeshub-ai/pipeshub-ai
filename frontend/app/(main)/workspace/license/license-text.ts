import type { Tone } from '@/app/components/ui/design-config';
import type { TFunction } from 'i18next';
import type { LicenseStatus, LicenseStatusView } from './types';

export const STATUS_TONE: Record<LicenseStatus, Tone> = {
  active: 'success',
  expiring: 'warning',
  grace: 'warning',
  expired: 'danger',
  pending: 'neutral',
  none: 'neutral',
};

export function statusLabel(t: TFunction, status: LicenseStatus): string {
  switch (status) {
    case 'active': return t('workspace.license.status.active');
    case 'expiring': return t('workspace.license.status.expiring');
    case 'grace': return t('workspace.license.status.grace');
    case 'expired': return t('workspace.license.status.expired');
    case 'pending': return t('workspace.license.status.pending');
    default: return t('workspace.license.status.none');
  }
}

export function typeLabel(t: TFunction, type: string): string {
  switch (type) {
    case 'trial': return t('workspace.license.type.trial');
    case 'pro': return t('workspace.license.type.pro');
    case 'development': return t('workspace.license.type.development');
    default: return type;
  }
}

/** Plain words for a refused key; the server's own sentence for the rarer reasons. */
export function installErrorMessage(t: TFunction, reason: string | null, serverMessage: string): string {
  switch (reason) {
    case 'LICENSE_BAD_SIGNATURE': return t('workspace.license.errors.badSignature');
    case 'LICENSE_ADDRESS_REQUIRED': return t('workspace.license.errors.addressRequired');
    case 'LICENSE_WRONG_ADDRESS': return t('workspace.license.errors.wrongAddress');
    case 'LICENSE_WRONG_INSTALL': return t('workspace.license.errors.wrongInstall', { email: SALES_EMAIL });
    case 'LICENSE_EXPIRED': return t('workspace.license.errors.expired');
    case 'LICENSE_MALFORMED': return t('workspace.license.errors.malformed');
    default: return serverMessage || t('workspace.license.errors.generic');
  }
}

/** Who sells more time, and more than the page does. */
export const SALES_EMAIL = 'sales@pipeshub.com';

/** Reasons the billing service (or the install on its way there) gives that the page words itself. */
const PROCUREMENT_REASONS = new Set([
  'domain_used',
  'email_used',
  'install_used',
  'install_licensed',
  'already_licensed',
  'development_used',
  'paid_install',
  'wrong_code',
  'code_expired',
  'too_many_tries',
  'not_found',
  'disposable_email',
  'email_not_verified',
  'seats_in_use',
  'paid_seats_changed',
  'payment_failed',
  'subscription_not_active',
  'subscription_cancelled',
  'license_expired',
  'license_revoked',
  'rate_limited',
  'too_many_checkouts',
  'unreachable',
  'no_address',
  'no_checkout',
  'no_subscription',
]);

/** Plain words for a refused trial, key or purchase; the billing service's own sentence for reasons not worded here. */
export function procurementErrorMessage(t: TFunction, reason: string | null, serverMessage: string): string {
  if (reason && PROCUREMENT_REASONS.has(reason)) return t(`workspace.license.procurement.errors.${reason}`);
  return serverMessage || t('workspace.license.procurement.errors.generic');
}

const isFuture = (iso: string | null | undefined): iso is string =>
  !!iso && Date.parse(iso) > Date.now();

/**
 * The upgrade grace while it is what keeps permission sync on: it has not ended, and no key in force that includes
 * permission sync lasts longer (counting that key's own grace). A key only ever extends it.
 */
export function upgradeGraceEnd(view: LicenseStatusView): string | null {
  const endsAt = view.upgradeGrace?.endsAt;
  if (!isFuture(endsAt)) return null;
  const inForce = view.status === 'active' || view.status === 'expiring' || view.status === 'grace';
  const keyUntil =
    inForce && view.license?.features.includes('permissionSync') ? view.license.graceEndsAt : null;
  return keyUntil && Date.parse(keyUntil) >= Date.parse(endsAt) ? null : endsAt;
}
