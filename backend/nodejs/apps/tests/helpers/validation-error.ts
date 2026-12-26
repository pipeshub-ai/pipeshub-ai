import type mongoose from 'mongoose';

/** The error `doc.validate()` rejects with, or `undefined` for a valid document. */
export const validationErrorOf = (
  doc: mongoose.Document,
): Promise<mongoose.Error.ValidationError | undefined> =>
  doc.validate().then(
    () => undefined,
    (error: mongoose.Error.ValidationError) => error,
  );
