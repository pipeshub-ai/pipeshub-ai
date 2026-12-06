/** On only when the operator turned it on (DATA_EXPLORER_ENABLED): the explorer shows an admin every stored row of their org. */
export function dataExplorerEnabled(
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean {
  return ['1', 'true', 'yes', 'on'].includes(
    (env.DATA_EXPLORER_ENABLED ?? '').trim().toLowerCase(),
  );
}
