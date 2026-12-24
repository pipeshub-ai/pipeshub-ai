/** Whether a question's words open a turn; `User selections:` and `Tool approval:` answer a card of the turn they are in. */
export const opensTurnText = (content: string | null | undefined): boolean => {
  const text = (content ?? '').trimStart();
  return (
    !text.startsWith('User selections:') && !text.startsWith('Tool approval:')
  );
};
