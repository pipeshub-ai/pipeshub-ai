import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { ESLint, RuleTester } from 'eslint';
import tsParser from '@typescript-eslint/parser';
import apiErrors from '../../eslint-rules/api-errors.mjs';

// RuleTester reports through the test framework's globals; vitest runs with globals off.
RuleTester.describe = describe;
RuleTester.it = it;
RuleTester.itOnly = it.only;

const tester = new RuleTester({
  languageOptions: { parser: tsParser, parserOptions: { ecmaFeatures: { jsx: true } } },
});

const { rules } = apiErrors;

describe('api-errors/no-error-message-fallback', () => {
  tester.run('no-error-message-fallback', rules['no-error-message-fallback'], {
    valid: [
      'try { await save(); } catch (err) { setError(getUserFacingErrorMessage(err, t("x"))); }',
      // Not a message read: wrapping or naming the value is fine.
      'try { await save(); } catch (err) { throw err instanceof Error ? err : new Error(String(err)); }',
      'try { await save(); } catch (err) { log(err instanceof Error ? err.name : typeof err); }',
      // Not a caught value.
      'function show(e: unknown) { return e instanceof Error ? e.message : ""; }',
      'const m = value instanceof Error ? value.message : "";',
      'p.then((v) => (v instanceof Error ? v.message : ""));',
      // A nested parameter that shadows the caught name is another value.
      'try { await save(); } catch (err) { setError(err instanceof Error ? items.map((err) => err.message).join() : ""); }',
      // So is a nested catch's own `err`.
      'try { await save(); } catch (err) { set(err instanceof Error ? (() => { try { run(); } catch (err) { return err.message; } })() : "x"); }',
    ],
    invalid: [
      {
        code: 'try { await save(); } catch (err) { setError(err instanceof Error ? err.message : "Failed"); }',
        errors: [{ messageId: 'instanceofMessage' }],
      },
      {
        code: 'try { await save(); } catch (err) { setError((err instanceof Error && err.message) || "Failed"); }',
        errors: [{ messageId: 'instanceofMessage' }],
      },
      {
        code: 'save().catch((e) => setError(e instanceof Error ? e.message : "Failed"));',
        errors: [{ messageId: 'instanceofMessage' }],
      },
      {
        code: 'save().then(ok, (e) => setError(e instanceof Error ? e.message : "Failed"));',
        errors: [{ messageId: 'instanceofMessage' }],
      },
      {
        // A copy of the caught value is still the caught value.
        code: 'try { await save(); } catch (error) { const e = error as Error; setError(e instanceof Error ? `x ${e.message}` : "Failed"); }',
        errors: [{ messageId: 'instanceofMessage' }],
      },
      {
        // The test reads a copy and the message the original: both are the caught value.
        code: 'try { await save(); } catch (err) { const copy = err; setError(copy instanceof Error ? err.message : "Failed"); }',
        errors: [{ messageId: 'instanceofMessage' }],
      },
      {
        code: 'try { await save(); } catch (err) { const copy = err as Error; setError(err instanceof Error ? copy.message : "Failed"); }',
        errors: [{ messageId: 'instanceofMessage' }],
      },
    ],
  });
});

describe('api-errors/no-axios-error-shape', () => {
  tester.run('no-axios-error-shape', rules['no-axios-error-shape'], {
    valid: [
      'try { await save(); } catch (err) { const s = apiErrorStatus(err); const b = apiErrorBody(err); }',
      'try { await save(); } catch (err) { if (isProcessedError(err) && isAxiosError(err.originalError)) use(err.originalError.response?.data); }',
      'try { await save(); } catch (err) { if (isProcessedError(err)) use(err.statusCode, err.details); }',
      'const response = await apiClient.get("/x"); use(response.data);',
      'function read(e: unknown) { return isAxiosError(e); }',
    ],
    invalid: [
      {
        code: 'try { await save(); } catch (err) { if (isAxiosError(err)) use(err); }',
        errors: [{ messageId: 'isAxiosError' }],
      },
      {
        code: 'try { await save(); } catch (err) { if (axios.isAxiosError(err)) use(err); }',
        errors: [{ messageId: 'isAxiosError' }],
      },
      {
        code: 'try { await save(); } catch (err) { if (err instanceof AxiosError) use(err); }',
        errors: [{ messageId: 'isAxiosError' }],
      },
      {
        code: 'try { await save(); } catch (err: any) { use(err.response.data.message); }',
        errors: [{ messageId: 'responseData' }],
      },
      {
        code: 'try { await save(); } catch (err) { use((err as AxiosError).response?.data); }',
        errors: [{ messageId: 'responseData' }],
      },
      {
        code: 'save().catch((e) => use(e?.response?.data));',
        errors: [{ messageId: 'responseData' }],
      },
      {
        code: 'try { await save(); } catch (error) { const err = error as { response?: { data?: unknown } }; use(err.response?.data); }',
        errors: [{ messageId: 'responseData' }],
      },
    ],
  });
});

describe('api-errors/no-toast-without-error', () => {
  tester.run('no-toast-without-error', rules['no-toast-without-error'], {
    valid: [
      'try { await save(); } catch (err) { toastApiFailure(err, t("saveFailed")); }',
      // The error is used, so the toast can carry its reason.
      'try { await save(); } catch (err) { toast.error(t("saveFailed"), { description: getUserFacingErrorMessage(err, t("x")) }); }',
      'save().catch((e) => toastApiFailure(e, t("saveFailed")));',
      // Not an error toast.
      'try { await save(); } catch { toast.info(t("later")); }',
      'try { await save(); } catch { addToast({ variant: "warning", title: t("x") }); }',
      // A toast in a callback the catch hands on is not the catch's own toast.
      'try { await save(); } catch { setRetry(() => () => toast.error(t("x"))); }',
      // Not a rejection handler.
      'items.forEach(() => toast.error(t("x")));',
    ],
    invalid: [
      {
        code: 'try { await save(); } catch { toast.error(t("saveFailed")); }',
        errors: [{ messageId: 'toastWithoutError' }],
      },
      {
        code: 'try { await save(); } catch (err) { setBusy(false); toast.error(t("saveFailed"), { description: t("tryAgain") }); }',
        errors: [{ messageId: 'toastWithoutError' }],
      },
      {
        code: 'try { await save(); } catch (_e) { addToast({ variant: "error", title: t("saveFailed") }); }',
        errors: [{ messageId: 'toastWithoutError' }],
      },
      {
        code: 'try { await save(); } catch { useToastStore.getState().addToast({ variant: "error", title: t("x") }); }',
        errors: [{ messageId: 'toastWithoutError' }],
      },
      {
        code: 'save().catch(() => toast.error(t("saveFailed")));',
        errors: [{ messageId: 'toastWithoutError' }],
      },
      {
        code: 'save().then(done, () => { toast.error(t("saveFailed")); });',
        errors: [{ messageId: 'toastWithoutError' }],
      },
    ],
  });
});

describe('eslint.config.mjs wiring', () => {
  const cwd = path.resolve(__dirname, '../..');
  const code = [
    'export async function f(save: () => Promise<void>, set: (m: string) => void) {',
    '  try { await save(); } catch (err) { set(err instanceof Error ? err.message : "x"); }',
    '}',
    '',
  ].join('\n');

  async function apiErrorRuleHits(filePath: string) {
    const eslint = new ESLint({ cwd });
    const [result] = await eslint.lintText(code, { filePath: path.join(cwd, filePath) });
    return result.messages.filter((m) => m.ruleId?.startsWith('api-errors/'));
  }

  it('reports an error under app/', async () => {
    const hits = await apiErrorRuleHits('app/(main)/example/example.ts');
    expect(hits.map((m) => [m.ruleId, m.severity])).toEqual([['api-errors/no-error-message-fallback', 2]]);
  }, 60_000);

  it('leaves tests alone', async () => {
    expect(await apiErrorRuleHits('app/(main)/example/__tests__/example.test.ts')).toEqual([]);
  }, 60_000);

  // CI lints only the Node backend, so this test is what holds app/ to these rules.
  it('app/ has no finding of these rules', async () => {
    const eslint = new ESLint({ cwd, ruleFilter: ({ ruleId }) => ruleId.startsWith('api-errors/') });
    const results = await eslint.lintFiles(['app/**/*.{ts,tsx}']);
    const findings = results.flatMap((r) =>
      r.messages
        .filter((m) => m.ruleId?.startsWith('api-errors/'))
        .map((m) => `${path.relative(cwd, r.filePath)}:${m.line} ${m.ruleId}`),
    );
    expect(findings).toEqual([]);
  }, 240_000);
});
