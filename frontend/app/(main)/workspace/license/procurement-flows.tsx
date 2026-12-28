'use client';

import React, { useEffect, useRef, useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Button, Callout, Flex, RadioGroup, Text, TextField } from '@radix-ui/themes';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SWR_NS } from '@/lib/api/swr-cache';
import { LicenseApi, licenseErrorReason, procurementReason } from './api';
import type { CodeSent, InstallResult, Plan, PlansView, SubscriptionAnswer, SubscriptionView, UnpaidSeats } from './types';
import { installErrorMessage, procurementErrorMessage, SALES_EMAIL } from './license-text';

type Installed = (result: InstallResult, toast: string) => void;

const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
/** What the billing service sells self-serve; larger orders go through sales. */
const MAX_SEATS = 1000;
/** The return page polls every 3 seconds for up to 2 minutes, then offers Check again. */
const POLL_MS = 3000;
const POLL_TRIES = 40;

/** Plain words for a refusal: the billing service's reasons, or a refused key's. */
function useErrorText() {
  const { t } = useTranslation();
  return (error: unknown) => {
    const message = (error as { message?: string })?.message ?? '';
    const keyReason = licenseErrorReason(error);
    return keyReason?.startsWith('LICENSE_')
      ? installErrorMessage(t, keyReason, message)
      : procurementErrorMessage(t, procurementReason(error), message);
  };
}

function ErrorCallout({ text }: { text: string | null }) {
  return text ? (
    <Callout.Root color="red" role="alert">
      <Callout.Text>{text}</Callout.Text>
    </Callout.Root>
  ) : null;
}

/**
 * Runs `reset` when the browser shows this page again from its back-forward cache, as on Back from Stripe: the page
 * comes back exactly as it was left, with a button still busy from sending the browser away.
 */
function usePageRestored(reset: () => void) {
  const latest = useRef(reset);
  useEffect(() => {
    latest.current = reset;
  });
  useEffect(() => {
    const shown = (event: PageTransitionEvent) => {
      if (event.persisted) latest.current();
    };
    window.addEventListener('pageshow', shown);
    return () => window.removeEventListener('pageshow', shown);
  }, []);
}

// shortcut: amounts are in hundredths, true for USD (the only currency sold); zero-decimal currencies need Intl's digits.
const formatMoney = (cents: number, currency: string, language: string) =>
  new Intl.NumberFormat(language, { style: 'currency', currency: currency.toUpperCase() }).format(cents / 100);

const formatDate = (iso: string, language: string) =>
  new Date(iso).toLocaleDateString(language, { dateStyle: 'long', timeZone: 'UTC' });

/**
 * An email, then the 6-digit code sent to it. `verify` runs with the code and does what the flow is for; when it
 * answers `leaving`, the browser is going to another page and the buttons stay busy.
 */
function EmailCode({
  emailLabel,
  start,
  verify,
  verifyLabel,
  onCancel,
  ready = true,
}: {
  emailLabel: string;
  start: (email: string) => Promise<CodeSent>;
  verify: (requestId: string, code: string) => Promise<'leaving' | void>;
  verifyLabel: string;
  onCancel: () => void;
  /** False while what the code is for is not filled in yet: the buttons wait. */
  ready?: boolean;
}) {
  const { t } = useTranslation();
  const errorText = useErrorText();
  const [step, setStep] = useState<'email' | 'code'>('email');
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [requestId, setRequestId] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async (work: () => Promise<'leaving' | void>) => {
    setError(null);
    setBusy(true);
    try {
      if ((await work()) === 'leaving') {
        left.current = true;
        return;
      }
    } catch (failure) {
      setError(errorText(failure));
    }
    setBusy(false);
  };

  // Set once `verify` sent the browser away: its code was used.
  const left = useRef(false);
  // Back from another page: free the buttons; if this flow was the one that left, ask for a new code, keeping the address.
  usePageRestored(() => {
    setBusy(false);
    if (!left.current) return;
    left.current = false;
    setCode('');
    setStep('email');
  });

  const sendCode = () =>
    run(async () => {
      const started = await start(email.trim());
      setRequestId(started.requestId);
      setCode('');
      setStep('code');
    });

  const submit = () => (step === 'email' ? sendCode() : run(() => verify(requestId, code)));

  return (
    <Flex asChild direction="column" gap="3">
      {/* A form, so Enter does what the button does; an answer still on its way disables the button and so Enter. */}
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        {step === 'email' ? (
          <>
            <TextField.Root
              type="email"
              aria-label={emailLabel}
              placeholder={emailLabel}
              value={email}
              // Locked while the code is sent, so the code screen names the address it went to.
              disabled={busy}
              onChange={(e) => {
                setEmail(e.target.value);
                setError(null);
              }}
            />
            <Flex gap="2">
              <Button
                type="submit"
                disabled={!ready || !EMAIL.test(email.trim()) || busy}
                loading={busy}
              >
                {t('workspace.license.procurement.sendCode')}
              </Button>
              {/* Locked while a request runs, so its answer never reopens a flow that was cancelled. */}
              <Button type="button" variant="outline" color="gray" onClick={onCancel} disabled={busy}>
                {t('workspace.license.procurement.cancel')}
              </Button>
            </Flex>
          </>
        ) : (
          <>
            <Text size="2">{t('workspace.license.procurement.codeSent', { email: email.trim() })}</Text>
            <TextField.Root
              autoFocus
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={6}
              aria-label={t('workspace.license.procurement.codeLabel')}
              placeholder="000000"
              value={code}
              onChange={(e) => {
                setCode(e.target.value.replace(/\D/g, ''));
                setError(null);
              }}
            />
            <Flex gap="2">
              <Button
                type="submit"
                disabled={!ready || code.length !== 6 || busy}
                loading={busy}
              >
                {verifyLabel}
              </Button>
              <Button type="button" variant="outline" color="gray" onClick={() => setStep('email')} disabled={busy}>
                {t('workspace.license.procurement.cancel')}
              </Button>
            </Flex>
          </>
        )}
        <ErrorCallout text={error} />
      </form>
    </Flex>
  );
}

/** Email, then the 6-digit code from that email, then the trial key is installed. */
export function TrialFlow({ onInstalled }: { onInstalled: Installed }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <SettingsSection
      title={t('workspace.license.procurement.trialTitle')}
      description={t('workspace.license.procurement.trialDescription')}
    >
      {open ? (
        <EmailCode
          emailLabel={t('workspace.license.procurement.emailLabel')}
          start={(email) => LicenseApi.startTrial(email)}
          verify={async (requestId, code) =>
            onInstalled(
              await LicenseApi.verifyTrial(requestId, code),
              t('workspace.license.procurement.trialInstalled'),
            )
          }
          verifyLabel={t('workspace.license.procurement.verify')}
          onCancel={() => setOpen(false)}
        />
      ) : (
        <Flex>
          <Button onClick={() => setOpen(true)}>{t('workspace.license.procurement.startTrial')}</Button>
        </Flex>
      )}
    </SettingsSection>
  );
}

/** Email, then the code, then the development key is installed: six months, once, never renewed. */
export function DevelopmentFlow({ onInstalled }: { onInstalled: Installed }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <SettingsSection
      title={t('workspace.license.procurement.devTitle')}
      description={t('workspace.license.procurement.devDescription')}
    >
      {open ? (
        <EmailCode
          emailLabel={t('workspace.license.procurement.emailLabel')}
          start={(email) => LicenseApi.startEmailCheck(email)}
          verify={async (requestId, code) => {
            await LicenseApi.verifyEmail(requestId, code);
            onInstalled(await LicenseApi.developmentKey(), t('workspace.license.procurement.devInstalled'));
            setOpen(false);
          }}
          verifyLabel={t('workspace.license.procurement.verify')}
          onCancel={() => setOpen(false)}
        />
      ) : (
        <Flex>
          <Button variant="soft" onClick={() => setOpen(true)}>
            {t('workspace.license.procurement.getDevKey')}
          </Button>
        </Flex>
      )}
    </SettingsSection>
  );
}

/** The prices, with an offer whose end has already passed dropped (this browser's clock may be ahead of billing's). */
async function fetchPlans(): Promise<PlansView> {
  const answer = await LicenseApi.plans();
  const ended = answer.launchOffer && Date.parse(answer.launchOffer.endsAt) <= Date.now();
  return ended ? { ...answer, launchOffer: null } : answer;
}

/** The seats a subscription goes on with: the lower count waiting for its renewal, unless it is cancelled and has none. */
const seatsComing = ({ cancelAtPeriodEnd, renewalSeats, seats }: SubscriptionView): number =>
  cancelAtPeriodEnd ? seats : (renewalSeats ?? seats);

function TooManySeats({ count }: { count: number }) {
  const { t, i18n } = useTranslation();
  return count > MAX_SEATS ? (
    <Text size="2" role="status">
      {t('workspace.license.procurement.seatsTooMany', {
        max: MAX_SEATS.toLocaleString(i18n.language),
        email: SALES_EMAIL,
      })}
    </Text>
  ) : null;
}

/** How many seats are needed at least, while `count` is lower: the server refuses fewer. */
function TooFewSeats({ count, people }: { count: number; people: number }) {
  const { t } = useTranslation();
  return count < people ? (
    <Text size="2" role="status">
      {t('workspace.license.procurement.seatsAtLeast', { people })}
    </Text>
  ) : null;
}

/** Plan and users, then the buyer's email and its code, then the browser goes to the payment page. */
export function BuyFlow({ boughtBefore, people }: { boughtBefore: boolean; people: number }) {
  const { t, i18n } = useTranslation();
  const errorText = useErrorText();
  const [open, setOpen] = useState(false);
  const [plan, setPlan] = useState<Plan>('business_annual');
  // Until the admin types a count, the fewest it can be, so the total shows at once. Read late, or again, it follows.
  const [typed, setTyped] = useState<string | null>(null);
  const seats = typed ?? (people ? String(people) : '');
  // While the address is checked and the checkout opens: the order sent is the one on screen.
  const [submitting, setSubmitting] = useState(false);
  usePageRestored(() => setSubmitting(false));

  const count = Number(seats);
  const validSeats = Number.isInteger(count) && count >= Math.max(1, people) && count <= MAX_SEATS;

  // Read again each time the form opens and every 5 minutes while it is, so an offer that ends drops out.
  // Without prices the form still sells: Stripe's page shows the amount.
  const { data: prices, error: refusal } = useSWR<PlansView>(open ? [SWR_NS.licensePlans] : null, fetchPlans, {
    revalidateOnMount: true,
    refreshInterval: 300_000,
    shouldRetryOnError: false,
  });

  // The server has no web address set, so nothing can be bought yet.
  const noAddress = procurementReason(refusal) === 'no_address';

  const price = prices?.plans.find((p) => p.id === plan);
  // For a first purchase only: billing gives an install that has paid before the full price.
  const offer = boughtBefore ? null : (prices?.launchOffer ?? null);
  const yearly = plan === 'business_annual';
  const money = (cents: number) => (price ? formatMoney(cents, price.currency, i18n.language) : '');

  return (
    <SettingsSection
      title={t('workspace.license.procurement.buyTitle')}
      description={t('workspace.license.procurement.buyDescription')}
    >
      {open ? (
        // One form: the order stays in view, and can still change, while the address is confirmed.
        <Flex direction="column" gap="3">
          <RadioGroup.Root
            value={plan}
            onValueChange={(value) => setPlan(value as Plan)}
            aria-label={t('workspace.license.procurement.planLabel')}
            disabled={submitting}
          >
            <RadioGroup.Item value="business_annual">{t('workspace.license.procurement.planAnnual')}</RadioGroup.Item>
            <RadioGroup.Item value="business_monthly">{t('workspace.license.procurement.planMonthly')}</RadioGroup.Item>
          </RadioGroup.Root>
          <TextField.Root
            type="number"
            min={1}
            max={MAX_SEATS}
            aria-label={t('workspace.license.procurement.seatsLabel')}
            placeholder={t('workspace.license.procurement.seatsLabel')}
            value={seats}
            onChange={(e) => setTyped(e.target.value)}
            disabled={submitting}
          />
          <TooFewSeats count={count} people={people} />
          <TooManySeats count={count} />
          {price && validSeats && (
            <Text size="2" weight="medium" aria-live="polite">
              {t(yearly ? 'workspace.license.procurement.totalYearly' : 'workspace.license.procurement.totalMonthly', {
                price: money(price.unitAmount),
                users: count,
                total: money(price.unitAmount * count),
              })}
            </Text>
          )}
          {offer && (
            <Callout.Root color="green" size="1">
              <Callout.Text>
                {t('workspace.license.procurement.launchOffer', {
                  percent: offer.percentOff,
                  date: formatDate(offer.endsAt, i18n.language),
                })}
                {price && validSeats && (
                  <>
                    {' '}
                    {t(
                      yearly
                        ? 'workspace.license.procurement.launchOfferYearly'
                        : 'workspace.license.procurement.launchOfferMonthly',
                      { total: money(Math.round(price.unitAmount * count * (1 - offer.percentOff / 100))) },
                    )}
                  </>
                )}
              </Callout.Text>
            </Callout.Root>
          )}
          <ErrorCallout text={noAddress ? errorText(refusal) : null} />
          <EmailCode
            emailLabel={t('workspace.license.procurement.billingEmailLabel')}
            start={(email) => LicenseApi.startEmailCheck(email)}
            verify={async (requestId, code) => {
              setSubmitting(true);
              try {
                await LicenseApi.verifyEmail(requestId, code);
                const { url } = await LicenseApi.checkout(plan, count);
                window.location.assign(url);
                return 'leaving';
              } catch (failure) {
                setSubmitting(false);
                throw failure;
              }
            }}
            verifyLabel={t('workspace.license.procurement.continueToPayment')}
            onCancel={() => setOpen(false)}
            ready={validSeats && !noAddress}
          />
        </Flex>
      ) : (
        <Flex>
          <Button onClick={() => setOpen(true)}>{t('workspace.license.procurement.buy')}</Button>
        </Flex>
      )}
    </SettingsSection>
  );
}

type ReturnState = 'none' | 'claiming' | 'pending' | 'processing' | 'closed' | 'refunded' | 'cancelled' | 'failed';

/**
 * The return from Stripe: `?checkout_id=…&result=success` polls the checkout until it is paid and installs the key;
 * `result=cancel` reports the return and says nothing was charged. The query stays until the key is installed, so a
 * reload or Check again can poll again after a pending answer or a failure. `result=success` proves nothing: only
 * the poll's `paid` installs a key.
 */
export function CheckoutReturn({ onInstalled }: { onInstalled: Installed }) {
  const { t } = useTranslation();
  const errorText = useErrorText();
  const [state, setState] = useState<ReturnState>('none');
  const [checkoutId, setCheckoutId] = useState('');
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const live = useRef(true);

  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
      if (timer.current) clearTimeout(timer.current);
    };
  }, []);

  /** Polls up to `tries` times, POLL_MS apart, while the checkout is open or processing. */
  const poll = async (id: string, tries: number) => {
    if (timer.current) clearTimeout(timer.current);
    setState('claiming');
    try {
      for (let left = tries; left > 0; left -= 1) {
        const answer = await LicenseApi.pollCheckout(id);
        if (!live.current) return;
        if (answer.checkout === 'paid') {
          window.history.replaceState(null, '', window.location.pathname);
          setState('none');
          onInstalled(answer, t('workspace.license.procurement.purchaseInstalled'));
          return;
        }
        if (answer.checkout !== 'open' && answer.checkout !== 'processing') {
          window.history.replaceState(null, '', window.location.pathname);
          setState(answer.checkout === 'refunded' ? 'refunded' : 'closed');
          return;
        }
        if (answer.checkout === 'processing' || left === 1) {
          setState(answer.checkout === 'processing' ? 'processing' : 'pending');
        }
        if (left > 1) {
          await new Promise<void>((resolve) => {
            timer.current = setTimeout(resolve, POLL_MS);
          });
          if (!live.current) return;
        }
      }
    } catch (failure) {
      if (!live.current) return;
      setError(errorText(failure));
      setState('failed');
    }
  };

  // Once, on arrival from Stripe.
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const query = new URLSearchParams(window.location.search);
    const id = query.get('checkout_id') ?? '';
    const result = query.get('result');
    if (!id || !result) return;
    if (result === 'cancel') {
      window.history.replaceState(null, '', window.location.pathname);
      setState('cancelled');
      // Only a note for the billing service; nothing here depends on it.
      LicenseApi.reportReturned(id).catch(() => undefined);
    } else if (result === 'success') {
      setCheckoutId(id);
      void poll(id, POLL_TRIES);
    }
    // Once, on arrival: the query is read a single time.
  }, []);

  if (state === 'none') return null;
  const checkAgain = (
    <Flex>
      <Button size="1" variant="soft" onClick={() => void poll(checkoutId, 1)}>
        {t('workspace.license.procurement.checkAgain')}
      </Button>
    </Flex>
  );
  if (state === 'failed') {
    return (
      <Flex direction="column" gap="2">
        <ErrorCallout text={error} />
        {checkAgain}
      </Flex>
    );
  }
  const words: Record<Exclude<ReturnState, 'none' | 'failed'>, string> = {
    claiming: t('workspace.license.procurement.claiming'),
    pending: t('workspace.license.procurement.pending'),
    processing: t('workspace.license.procurement.processing'),
    closed: t('workspace.license.procurement.checkoutClosed'),
    refunded: t('workspace.license.procurement.refunded'),
    cancelled: t('workspace.license.procurement.cancelled'),
  };
  const quiet = state === 'cancelled' || state === 'closed' || state === 'refunded';
  return (
    <Callout.Root color={quiet ? 'gray' : 'blue'} role="status">
      <Callout.Text>{words[state]}</Callout.Text>
      {(state === 'pending' || state === 'processing') && checkAgain}
    </Callout.Root>
  );
}

/** A seat change the billing service refused because the count paid for had changed: what was asked, and the words shown. */
export type RefusedSeats = { seats: string; error: string };

/** What a read says of the key's future: it renews by itself, no subscription renews it, or neither (unpaid, cancelled later, unread). */
export type SubscriptionState = 'renewing' | 'ended' | 'other';

const stateOf = ({ revoked, subscription }: SubscriptionAnswer, keyEndsAt: string): SubscriptionState => {
  if (revoked || !subscription || subscription.status === 'canceled') return 'ended';
  // A key in force that is not the subscription's newest, such as one signed for another order, does not renew with it.
  const itsKey = Date.parse(subscription.licenseExpiresAt) === Date.parse(keyEndsAt);
  return itsKey && subscription.status === 'active' && !subscription.cancelAtPeriodEnd ? 'renewing' : 'other';
};

/**
 * The purchased subscription: when it renews or ends, seat changes and the billing portal. Reading it also installs
 * a newer key the billing service has (a renewal), and `onKeyUpdated` then reloads the licence shown.
 */
export function SubscriptionPanel({
  keyEndsAt,
  keyEnded,
  seatsUsed,
  onInstalled,
  refused,
  unpaid,
  onUnpaid,
  onKeyUpdated,
  onRead,
}: {
  /** The end date of the key the page shows. */
  keyEndsAt: string;
  /** The bought key has ended, at most its grace is left: once the subscription has ended too, Buy is on the page. */
  keyEnded: boolean;
  /** People holding a seat now, when seats are capped. */
  seatsUsed?: number;
  onInstalled: Installed;
  /** What `onKeyUpdated` was given: the newer key opens this panel anew, and the admin still sees what was refused. */
  refused?: RefusedSeats;
  /** More seats whose charge waits to be paid. Held by the page: a newer key opens this panel anew. */
  unpaid: UnpaidSeats | null;
  onUnpaid: (unpaid: UnpaidSeats | null) => void;
  onKeyUpdated: (refused?: RefusedSeats) => void;
  /** Called each time the subscription is read, or could not be. */
  onRead?: (state: SubscriptionState) => void;
}) {
  const { t, i18n } = useTranslation();
  const errorText = useErrorText();
  const [answer, setAnswer] = useState<SubscriptionAnswer | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [seats, setSeats] = useState(refused?.seats ?? '');
  const [busy, setBusy] = useState<'seats' | 'portal' | 'payment' | null>(null);
  const [error, setError] = useState<string | null>(refused?.error ?? null);
  const [confirming, setConfirming] = useState(false);

  const show = (read: SubscriptionAnswer, refusal?: RefusedSeats) => {
    setAnswer(read);
    setLoadFailed(false);
    const { subscription: shown } = read;
    if (shown) setSeats((typed) => typed || String(seatsComing(shown)));
    onRead?.(stateOf(read, keyEndsAt));
    // Paid: the page loads the license again, also when another visit already installed the new key.
    const paid = !!unpaid && (shown?.seats ?? 0) >= unpaid.seats;
    // An older billing service does not say whether a charge waits: the link stays until its seats are paid.
    if (paid || !shown || shown.unpaidSeats !== undefined) onUnpaid(shown?.unpaidSeats ?? null);
    if (read.keyUpdated || paid) onKeyUpdated(refusal);
  };
  const readFailed = (failure: unknown) => {
    if (procurementReason(failure) === 'license_not_found')
      show({ subscription: null, revoked: false, keyUpdated: false });
    else {
      setLoadFailed(true);
      onRead?.('other');
    }
  };

  // Numbers the reads: an answer that comes after a newer one, or once this panel is gone, would bring back old state.
  const asked = useRef(0);
  /** Whether this read was the latest one still when it was answered. */
  const readSubscription = async (refusal?: RefusedSeats): Promise<boolean> => {
    const mine = ++asked.current;
    await LicenseApi.subscription().then(
      (read) => {
        if (mine === asked.current) show(read, refusal);
        // Late, but it installed a newer key all the same.
        else if (read.keyUpdated) onKeyUpdated();
      },
      (failure) => {
        if (mine === asked.current) readFailed(failure);
      },
    );
    return mine === asked.current;
  };

  useEffect(() => {
    void readSubscription(refused);
    return () => {
      asked.current += 1;
    };
  }, []);

  const latest = answer?.subscription ?? null;
  // Over, after a cancellation or a renewal that was never paid: nothing renews, and its seats cannot change.
  const ended = latest?.status === 'canceled' ? latest : null;
  const subscription = ended ? null : latest;
  // A key signed for an order paid another way: billing has no subscription for it, now or later.
  // A renewal that is not paid: its bill is settled in Stripe's portal, and the billing service changes no seats until then.
  const owing = subscription?.status === 'past_due' || subscription?.status === 'unpaid';
  const notBilled = answer !== null && !latest && !answer.revoked;
  const count = Number(seats);
  const seatsChanged =
    !!subscription && Number.isInteger(count) && count >= 1 && count <= MAX_SEATS &&
    count !== seatsComing(subscription) &&
    // A cancelled subscription has no renewal for the lower count to start at.
    !(subscription.cancelAtPeriodEnd && count < subscription.seats);

  const seatsGoDown = ({ renewalSeats, currentPeriodEnd }: SubscriptionView): string | null =>
    renewalSeats !== null && currentPeriodEnd
      ? t('workspace.license.procurement.seatsGoDown', {
          seats: renewalSeats,
          date: formatDate(currentPeriodEnd, i18n.language),
        })
      : null;

  const changeSeats = async (paidSeats: number) => {
    setError(null);
    setBusy('seats');
    try {
      const result = await LicenseApi.changeSeats(count, paidSeats);
      if ('paymentUrl' in result) {
        // A read that started before the change knows nothing of this charge.
        asked.current += 1;
        onUnpaid({ paymentUrl: result.paymentUrl, seats: count });
        return;
      }
      asked.current += 1;
      // A change that went through replaces a charge still open, also when an older billing service does not say so.
      show({ subscription: { unpaidSeats: null, ...result.subscription }, revoked: false, keyUpdated: false });
      onInstalled(result, seatsGoDown(result.subscription) ?? t('workspace.license.procurement.seatsChanged'));
    } catch (failure) {
      const refusal = { seats: String(count), error: errorText(failure) };
      setError(refusal.error);
      // The count shown is out of date, so the admin would confirm against the wrong one again.
      if (procurementReason(failure) === 'paid_seats_changed')
        await readSubscription(refusal);
    } finally {
      setBusy(null);
      setConfirming(false);
    }
  };

  const checkPayment = async () => {
    // The check that starts with the tab's focus leaves a seat change that is running its own state, and one that a later
    // check overtook leaves it to that one.
    setBusy((now) => now ?? 'payment');
    if (await readSubscription()) setBusy((now) => (now === 'payment' ? null : now));
  };
  // Stripe's page does not lead back here, so look again when the admin returns to this tab.
  useEffect(() => {
    if (!unpaid) return;
    const back = () => void checkPayment();
    window.addEventListener('focus', back);
    return () => window.removeEventListener('focus', back);
  }, [unpaid]);

  // Back from Stripe's portal: the page returns with the button still busy, and shows what was true before.
  usePageRestored(() => {
    setBusy(null);
    void readSubscription();
  });

  const openPortal = async () => {
    setError(null);
    setBusy('portal');
    try {
      const { url } = await LicenseApi.portal();
      window.location.assign(url);
    } catch (failure) {
      setError(errorText(failure));
      setBusy(null);
    }
  };

  const planWord = (plan: string) =>
    plan === 'business_monthly'
      ? t('workspace.license.procurement.planMonthly')
      : plan === 'business_annual'
        ? t('workspace.license.procurement.planAnnual')
        : plan;

  return (
    <SettingsSection
      title={t('workspace.license.procurement.subscriptionTitle')}
      description={
        notBilled
          ? t('workspace.license.procurement.subscriptionNotBilled', { email: SALES_EMAIL })
          : t('workspace.license.procurement.subscriptionDescription')
      }
    >
      <Flex direction="column" gap="3">
        {loadFailed && <ErrorCallout text={t('workspace.license.procurement.subscriptionLoadFailed')} />}
        {answer?.revoked && (
          <Callout.Root color="red" role="status">
            <Callout.Text>{t('workspace.license.procurement.revoked')}</Callout.Text>
          </Callout.Root>
        )}
        {ended && (
          <Callout.Root color="red" role="status">
            <Callout.Text>
              {keyEnded
                ? t('workspace.license.procurement.subscriptionEndedBuy')
                : t('workspace.license.procurement.subscriptionEnded', {
                    date: formatDate(ended.licenseExpiresAt, i18n.language),
                  })}
            </Callout.Text>
          </Callout.Root>
        )}
        {subscription && (
          <>
            <Text size="2">
              {t('workspace.license.procurement.subscriptionSeats', {
                seats: subscription.seats,
                plan: planWord(subscription.plan),
              })}
            </Text>
            {owing && (
              <Callout.Root color="amber" role="status">
                <Callout.Text>{t('workspace.license.procurement.pastDue')}</Callout.Text>
              </Callout.Root>
            )}
            {/* Not while a renewal is unpaid: the note above says what to do, and this date would promise another. */}
            {subscription.currentPeriodEnd && !owing && (
              <Text size="2" weight="medium">
                {subscription.cancelAtPeriodEnd
                  ? t('workspace.license.procurement.cancelledEndsOn', {
                      date: formatDate(subscription.currentPeriodEnd, i18n.language),
                    })
                  : t('workspace.license.procurement.renewsOn', {
                      date: formatDate(subscription.currentPeriodEnd, i18n.language),
                    })}
              </Text>
            )}
            {!subscription.cancelAtPeriodEnd && seatsGoDown(subscription) && (
              <Text size="2">{seatsGoDown(subscription)}</Text>
            )}
            {/* Not while already over the seats held now: the banner then gives the date. */}
            {!subscription.cancelAtPeriodEnd &&
              subscription.renewalSeats !== null &&
              subscription.currentPeriodEnd &&
              seatsUsed !== undefined &&
              seatsUsed <= subscription.seats &&
              seatsUsed > subscription.renewalSeats && (
                <Callout.Root color="amber" role="status">
                  <Callout.Text>
                    {t('workspace.license.procurement.seatsRenewalShort', {
                      used: seatsUsed,
                      seats: subscription.renewalSeats,
                      date: formatDate(subscription.currentPeriodEnd, i18n.language),
                    })}
                  </Callout.Text>
                </Callout.Root>
              )}
            {!owing && (
              <>
                <Flex gap="2" align="end" wrap="wrap">
                  <TextField.Root
                    type="number"
                    min={1}
                    max={MAX_SEATS}
                    aria-label={t('workspace.license.procurement.seatsLabel')}
                    aria-describedby="license-seats-hint"
                    value={seats}
                    onChange={(e) => {
                      setSeats(e.target.value);
                      setError(null);
                    }}
                  />
                  {/* More seats are charged at once, so they are confirmed; fewer cost nothing and can be set back. */}
                  <Button
                    onClick={() => (count > subscription.seats ? setConfirming(true) : void changeSeats(subscription.seats))}
                    disabled={!seatsChanged || busy !== null}
                    loading={busy === 'seats'}
                  >
                    {t('workspace.license.procurement.changeSeats')}
                  </Button>
                </Flex>
                <ConfirmationDialog
                  open={confirming}
                  onOpenChange={setConfirming}
                  title={t('workspace.license.procurement.confirmSeatsTitle', { seats: count })}
                  message={t('workspace.license.procurement.confirmSeatsMessage', { paid: subscription.seats })}
                  confirmLabel={t('workspace.license.procurement.confirmSeats')}
                  confirmLoadingLabel={t('workspace.license.procurement.confirmSeatsBusy')}
                  confirmVariant="primary"
                  isLoading={busy === 'seats'}
                  onConfirm={() => void changeSeats(subscription.seats)}
                  returnFocus
                />
                <Text id="license-seats-hint" size="1" style={{ color: 'var(--slate-11)' }}>
                  {subscription.cancelAtPeriodEnd && subscription.currentPeriodEnd
                    ? t('workspace.license.procurement.seatsHintCancelled', {
                        date: formatDate(subscription.currentPeriodEnd, i18n.language),
                      })
                    : t('workspace.license.procurement.seatsHint')}
                </Text>
                {count < subscription.seats && <TooFewSeats count={count} people={seatsUsed ?? 0} />}
                <TooManySeats count={count} />
              </>
            )}
          </>
        )}
        {latest && (
          <Flex>
            <Button variant="soft" onClick={() => void openPortal()} disabled={busy !== null} loading={busy === 'portal'}>
              {t('workspace.license.procurement.manageSubscription')}
            </Button>
          </Flex>
        )}
        <ErrorCallout text={error} />
        {unpaid && subscription && (
          <Callout.Root color="amber" role="alert">
            <Callout.Text>{t('workspace.license.procurement.seatsUnpaid', { seats: unpaid.seats })}</Callout.Text>
            <Flex gap="2" wrap="wrap">
              <Button asChild size="1">
                <a href={unpaid.paymentUrl} target="_blank" rel="noopener noreferrer">
                  {t('workspace.license.procurement.finishPayment')}
                  <MaterialIcon name="open_in_new" size={14} />
                </a>
              </Button>
              <Button size="1" variant="soft" onClick={() => void checkPayment()} disabled={busy !== null} loading={busy === 'payment'}>
                {t('workspace.license.procurement.checkAgain')}
              </Button>
            </Flex>
          </Callout.Root>
        )}
      </Flex>
    </SettingsSection>
  );
}
