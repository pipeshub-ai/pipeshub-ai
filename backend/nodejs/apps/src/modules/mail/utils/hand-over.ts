import type { Readable } from 'node:stream';
import type { Transporter } from 'nodemailer';

/** What one send has done so far, filled by {@link watchHandOver}. */
export class HandOver {
  readonly bodies: Readable[] = [];

  /** Whether the server was sent any of the message itself: from then on it may have taken the mail. */
  get started(): boolean {
    return this.bodies.some((body) => body.readableDidRead);
  }
}

/**
 * Lets a send that carries a `handOver` ({@link HandOver}) say whether the message was handed to the server. Nodemailer
 * reports a lost connection the same way at every stage, but it reads the message only once the server accepted DATA.
 */
export function watchHandOver(
  transporter: Partial<Pick<Transporter, 'use'>>,
): void {
  // A stand-in transport without plugins says nothing, and its send counts as not handed over.
  transporter.use?.('stream', (mail, done) => {
    const { handOver } = mail.data as { handOver?: HandOver };
    const { message } = mail;
    if (handOver) {
      const createReadStream = message.createReadStream.bind(message);
      message.createReadStream = (options) => {
        const body = createReadStream(options);
        handOver.bodies.push(body);
        return body;
      };
    }
    done();
  });
}
