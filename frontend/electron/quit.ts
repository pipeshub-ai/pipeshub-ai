/**
 * The `before-quit` handler: holds every quit back until `cleanup` is done, then exits. A second Quit while the server is
 * still stopping must be held back too, or Electron exits at once and leaves it running.
 */
export function quitAfter(cleanup: () => Promise<void>, exit: () => void): (event: { preventDefault(): void }) => void {
  let started = false;
  return (event) => {
    event.preventDefault();
    if (started) return;
    started = true;
    void cleanup().finally(exit);
  };
}
