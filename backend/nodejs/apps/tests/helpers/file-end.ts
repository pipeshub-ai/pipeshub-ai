/**
 * Whether no later suite of `suite`'s file will run, for a serial run's `suite end` listener. The next declared suite does
 * not tell: Mocha passes over one that `--grep` leaves without a test, and emits no `suite end` for it.
 */
export function endsItsFile(runner: Mocha.Runner, suite: Mocha.Suite): boolean {
  if (!suite.parent?.root) return false;
  const siblings = suite.parent.suites;
  return !siblings.slice(siblings.indexOf(suite) + 1).some((s) => s.file === suite.file && runner.grepTotal(s) > 0);
}
