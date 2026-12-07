'use client';

import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Callout, Flex, Text, TextField } from '@radix-ui/themes';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { LicenseApi, licenseErrorReason, procurementReason } from './api';
import type { InstallResult, Quote } from './types';
import { installErrorMessage, procurementErrorMessage } from './license-text';

type Installed = (result: InstallResult, toast: string) => void;

const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** Plain words for a refusal: the licence site's reasons, or a refused key's. */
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

/** Email, then the 6-digit code from that email, then the trial key is installed. */
export function TrialFlow({ onInstalled }: { onInstalled: Installed }) {
  const { t } = useTranslation();
  const errorText = useErrorText();
  const [step, setStep] = useState<'idle' | 'email' | 'code'>('idle');
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [requestId, setRequestId] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async (work: () => Promise<void>) => {
    setError(null);
    setBusy(true);
    try {
      await work();
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  };

  const sendCode = () =>
    run(async () => {
      const started = await LicenseApi.startTrial(email.trim());
      setRequestId(started.requestId);
      setCode('');
      setStep('code');
    });

  const verify = () =>
    run(async () => {
      onInstalled(await LicenseApi.verifyTrial(requestId, code), t('workspace.license.procurement.trialInstalled'));
    });

  return (
    <SettingsSection
      title={t('workspace.license.procurement.trialTitle')}
      description={t('workspace.license.procurement.trialDescription')}
    >
      <Flex direction="column" gap="3">
        {step === 'idle' && (
          <Flex>
            <Button onClick={() => setStep('email')}>{t('workspace.license.procurement.startTrial')}</Button>
          </Flex>
        )}
        {step === 'email' && (
          <>
            <TextField.Root
              type="email"
              aria-label={t('workspace.license.procurement.emailLabel')}
              placeholder={t('workspace.license.procurement.emailLabel')}
              value={email}
              // Locked while the code is sent, so the code screen names the address it went to.
              disabled={busy}
              onChange={(e) => {
                setEmail(e.target.value);
                setError(null);
              }}
            />
            <Flex gap="2">
              <Button onClick={() => void sendCode()} disabled={!EMAIL.test(email.trim()) || busy} loading={busy}>
                {t('workspace.license.procurement.sendCode')}
              </Button>
              {/* Locked while a request runs, so its answer never reopens a flow that was cancelled. */}
              <Button variant="soft" color="gray" onClick={() => setStep('idle')} disabled={busy}>
                {t('workspace.license.procurement.cancel')}
              </Button>
            </Flex>
          </>
        )}
        {step === 'code' && (
          <>
            <Text size="2">{t('workspace.license.procurement.codeSent', { email: email.trim() })}</Text>
            <TextField.Root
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
              <Button onClick={() => void verify()} disabled={code.length !== 6 || busy} loading={busy}>
                {t('workspace.license.procurement.verify')}
              </Button>
              <Button variant="soft" color="gray" onClick={() => setStep('email')} disabled={busy}>
                {t('workspace.license.procurement.cancel')}
              </Button>
            </Flex>
          </>
        )}
        <ErrorCallout text={error} />
      </Flex>
    </SettingsSection>
  );
}

/** Users, then the price, then the browser goes to Stripe; the return is claimed by `CheckoutReturn`. */
export function BuyFlow() {
  const { t, i18n } = useTranslation();
  const errorText = useErrorText();
  const [open, setOpen] = useState(false);
  const [seats, setSeats] = useState('');
  // The price with the user count it was asked for: what checkout buys.
  const [priced, setPriced] = useState<{ seats: number; quote: Quote } | null>(null);
  // Bumped on every edit of the user count, so a price asked for before the edit is dropped.
  const edits = useRef(0);
  const quote = priced?.quote ?? null;
  const [email, setEmail] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const count = Number(seats);
  const validSeats = Number.isInteger(count) && count >= 1 && count <= 100_000;
  const money = (cents: number, currency: string) =>
    new Intl.NumberFormat(i18n.language, { style: 'currency', currency: currency.toUpperCase() }).format(cents / 100);

  const run = async (work: () => Promise<void>) => {
    setError(null);
    setBusy(true);
    try {
      await work();
    } catch (failure) {
      setError(errorText(failure));
      setBusy(false);
    }
  };

  const getQuote = () =>
    run(async () => {
      const asked = edits.current;
      const answer = await LicenseApi.quote(count);
      // The field moved while the price was on its way: that price is for another count.
      if (edits.current === asked) setPriced({ seats: count, quote: answer });
      setBusy(false);
    });

  // Busy stays on while the browser leaves for Stripe.
  const pay = () =>
    run(async () => {
      if (!priced) return;
      const { checkoutUrl } = await LicenseApi.checkout(email.trim(), priced.seats);
      window.location.assign(checkoutUrl);
    });

  return (
    <SettingsSection
      title={t('workspace.license.procurement.buyTitle')}
      description={t('workspace.license.procurement.buyDescription')}
    >
      <Flex direction="column" gap="3">
        {!open ? (
          <Flex>
            <Button onClick={() => setOpen(true)}>{t('workspace.license.procurement.buy')}</Button>
          </Flex>
        ) : (
          <>
            <Flex gap="2" align="end" wrap="wrap">
              <TextField.Root
                type="number"
                min={1}
                aria-label={t('workspace.license.procurement.seatsLabel')}
                placeholder={t('workspace.license.procurement.seatsLabel')}
                value={seats}
                onChange={(e) => {
                  edits.current += 1;
                  setSeats(e.target.value);
                  setPriced(null);
                  setError(null);
                }}
              />
              <Button onClick={() => void getQuote()} disabled={!validSeats || busy} loading={busy && !quote}>
                {t('workspace.license.procurement.getQuote')}
              </Button>
            </Flex>
            {quote && (
              <Flex direction="column" gap="2">
                <Text size="3" weight="medium">
                  {t('workspace.license.procurement.quoteTotal', { total: money(quote.totalCents, quote.currency) })}
                </Text>
                {quote.unlimited ? (
                  <Text size="2">{t('workspace.license.procurement.quoteUnlimited')}</Text>
                ) : (
                  quote.chargedSeats > quote.seats && (
                    <Text size="2">{t('workspace.license.procurement.quoteMinimum', { seats: quote.chargedSeats })}</Text>
                  )
                )}
                {quote.discountCents > 0 && (
                  <Text size="2">
                    {t('workspace.license.procurement.quoteDiscount', {
                      amount: money(quote.discountCents, quote.currency),
                      list: money(quote.listCents, quote.currency),
                    })}
                  </Text>
                )}
                <TextField.Root
                  type="email"
                  aria-label={t('workspace.license.procurement.billingEmailLabel')}
                  placeholder={t('workspace.license.procurement.billingEmailLabel')}
                  value={email}
                  onChange={(e) => {
                    setEmail(e.target.value);
                    setError(null);
                  }}
                />
                <Flex>
                  <Button onClick={() => void pay()} disabled={!EMAIL.test(email.trim()) || busy} loading={busy}>
                    {t('workspace.license.procurement.continueToPayment')}
                  </Button>
                </Flex>
              </Flex>
            )}
          </>
        )}
        <ErrorCallout text={error} />
      </Flex>
    </SettingsSection>
  );
}

/**
 * The return from Stripe: `?checkout=done&session_id=…` claims the key, `?checkout=cancelled` says nothing was charged.
 * The query stays until the key is installed, so a reload or Check again can claim again after a pending answer or a
 * failure; it is cleared then, so a reload does not claim twice.
 */
export function CheckoutReturn({ onInstalled }: { onInstalled: Installed }) {
  const { t } = useTranslation();
  const errorText = useErrorText();
  const [state, setState] = useState<'none' | 'claiming' | 'pending' | 'cancelled' | 'failed'>('none');
  const [sessionId, setSessionId] = useState('');
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  const claim = async (id: string) => {
    setState('claiming');
    try {
      const answer = await LicenseApi.claim(id);
      if (answer.claim === 'pending') {
        setState('pending');
        return;
      }
      window.history.replaceState(null, '', window.location.pathname);
      setState('none');
      onInstalled(answer, t('workspace.license.procurement.purchaseInstalled'));
    } catch (failure) {
      setError(errorText(failure));
      setState('failed');
    }
  };

  // Once, on arrival from Stripe.
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const query = new URLSearchParams(window.location.search);
    const checkout = query.get('checkout');
    if (!checkout) return;
    const id = query.get('session_id') ?? '';
    if (checkout === 'cancelled') {
      window.history.replaceState(null, '', window.location.pathname);
      setState('cancelled');
    } else if (checkout === 'done' && id) {
      setSessionId(id);
      void claim(id);
    }
  }, []);

  if (state === 'none') return null;
  const checkAgain = (
    <Flex>
      <Button size="1" variant="soft" onClick={() => void claim(sessionId)}>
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
  return (
    <Callout.Root color={state === 'cancelled' ? 'gray' : 'blue'} role="status">
      <Callout.Text>
        {state === 'claiming' && t('workspace.license.procurement.claiming')}
        {state === 'cancelled' && t('workspace.license.procurement.cancelled')}
        {state === 'pending' && t('workspace.license.procurement.pending')}
      </Callout.Text>
      {state === 'pending' && checkAgain}
    </Callout.Root>
  );
}
