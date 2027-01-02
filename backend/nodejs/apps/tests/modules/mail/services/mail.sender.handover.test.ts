/**
 * A mail the SMTP server may already have taken is not sent again. Every case goes over a real connection to a small SMTP
 * server here, because what decides it is how far nodemailer got.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import { once } from 'events';
import net, { type AddressInfo } from 'net';
import sinon from 'sinon';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { MailController } from '../../../../src/modules/mail/controller/mail.controller';
import { MailSenderService } from '../../../../src/modules/mail/services/mail.sender.service';

/** What the server does: `drop` ends the connection at that point, `reply` is its answer to the whole message. */
interface Plan {
  drop?: 'RCPT' | 'DATA' | 'in the message' | 'after the message';
  reply?: string;
}

const LOGGER = { info() {}, debug() {}, warn() {}, error() {} } as any;
const MAIL = {
  emailTemplateType: 'loginWithOTP',
  sendEmailTo: ['a@example.com'],
  subject: 'code',
  templateData: { name: 'A', orgName: 'O', otp: '123456' },
} as any;

describe('MailSenderService: a connection lost in the middle of a send', () => {
  let server: net.Server | undefined;
  let sender: MailSenderService | undefined;
  let taken: number;

  const listen = async ({ drop, reply = '250 ok' }: Plan): Promise<any> => {
    taken = 0;
    server = net.createServer((socket) => {
      let text: string | undefined;
      socket.on('error', () => {});
      socket.write('220 test\r\n');
      socket.on('data', (chunk) => {
        if (text !== undefined) {
          text += chunk.toString();
          if (drop === 'in the message') return void socket.destroy();
          if (!text.endsWith('\r\n.\r\n')) return;
          text = undefined;
          if (drop === 'after the message') {
            taken += 1;
            return void socket.destroy();
          }
          if (reply.startsWith('2')) taken += 1;
          return void socket.write(`${reply}\r\n`);
        }
        for (const line of chunk.toString().split('\r\n').filter(Boolean)) {
          const command = line.slice(0, 4).toUpperCase();
          if (command === drop) return void socket.destroy();
          if (command === 'DATA') text = '';
          socket.write(command === 'DATA' ? '354 go on\r\n' : '250 ok\r\n');
        }
      });
    });
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    return {
      host: '127.0.0.1',
      port: (server.address() as AddressInfo).port,
      fromEmail: 'noreply@example.com',
      allowUnencrypted: true,
    };
  };

  const serviceFor = (smtp: any): MailSenderService => {
    const service = new MailSenderService(() => ({ smtp }) as any, LOGGER);
    sinon.stub(service as any, 'recordAudit');
    sender = service;
    return service;
  };

  beforeEach(() => {
    sinon.stub(ErrorMiddleware as any, 'logger').value(LOGGER);
  });

  afterEach(() => {
    sender?.close();
    server?.close();
    sinon.restore();
  });

  const send = async (plan: Plan) => {
    const smtp = await listen(plan);
    return serviceFor(smtp).send(MAIL, smtp);
  };

  for (const drop of ['in the message', 'after the message'] as const) {
    it(`lost ${drop}: it may have been taken, so it is not to be tried again`, async () => {
      const result = await send({ drop });
      expect(result).to.include({ status: 'indeterminate', errorClass: 'unavailable' });
      expect((result as any).error).to.contain('may still arrive');
    });
  }

  for (const drop of ['RCPT', 'DATA'] as const) {
    it(`lost at ${drop}: nothing was handed over, so it is tried again`, async () => {
      expect((await send({ drop })).status).to.equal('transient');
      expect(taken).to.equal(0);
    });
  }

  it('a temporary refusal of the whole message: not taken, so it is tried again', async () => {
    expect(await send({ reply: '451 later' })).to.include({ status: 'transient', smtpCode: 451 });
  });

  it('a mail that was taken is sent, and so is the next one', async () => {
    const smtp = await listen({});
    const service = serviceFor(smtp);
    expect((await service.send(MAIL, smtp)).status).to.equal('sent');
    expect((await service.send(MAIL, smtp)).status).to.equal('sent');
    expect(taken).to.equal(2);
  });

  for (const [drop, status] of [
    ['after the message', 504],
    ['RCPT', 503],
  ] as const) {
    it(`the mail route answers ${status} for a connection lost at: ${drop}`, async () => {
      const route = new MailController({} as any, LOGGER, serviceFor(await listen({ drop })));
      const app = express();
      app.use(express.json());
      app.post('/t', (req, res, next) => void route.sendMail(req, res, next));
      app.use(ErrorMiddleware.handleError());
      const web = app.listen(0, '127.0.0.1');
      await once(web, 'listening');
      try {
        const answer = await fetch(`http://127.0.0.1:${(web.address() as AddressInfo).port}/t`, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify(MAIL),
        });
        expect(answer.status).to.equal(status);
      } finally {
        web.close();
      }
    });
  }
});
