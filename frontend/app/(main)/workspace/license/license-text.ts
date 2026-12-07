import type { TFunction } from 'i18next';
import type { LicenseStatus, LicenseStatusView } from './types';

export const STATUS_COLOR: Record<LicenseStatus, 'green' | 'amber' | 'red' | 'gray'> = {
  active: 'green',
  expiring: 'amber',
  grace: 'amber',
  expired: 'red',
  pending: 'gray',
  none: 'gray',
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
    case 'LICENSE_WRONG_ADDRESS': return t('workspace.license.errors.wrongAddress');
    case 'LICENSE_EXPIRED': return t('workspace.license.errors.expired');
    case 'LICENSE_MALFORMED': return t('workspace.license.errors.malformed');
    default: return serverMessage || t('workspace.license.errors.generic');
  }
}

/** Reasons the procurement site (or the install on its way there) gives that the page words itself. */
const PROCUREMENT_REASONS = new Set([
  'domain_used',
  'email_used',
  'install_used',
  'install_licensed',
  'wrong_code',
  'expired',
  'too_many_tries',
  'disposable_email',
  'local_address',
  'invalid_email',
  'return_url_mismatch',
  'other_install',
  'not_self_serve',
  'checkout_closed',
  'unreachable',
  'no_address',
  'no_checkout',
]);

/** Plain words for a refused trial or purchase; the site's own sentence for reasons not worded here. */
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
