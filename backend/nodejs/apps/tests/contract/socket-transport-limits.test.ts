import 'reflect-metadata';
import { expect } from 'chai';
import http from 'http';
import net from 'net';
import type { AddressInfo } from 'net';
import { NotificationService } from '../../src/modules/notification/service/notification.service';
import { DesktopProxySocketGateway } from '../../src/modules/desktop_proxy/socket/desktop-proxy.gateway';
import { AuthTokenService } from '../../src/libs/services/authtoken.service';
import { createFakeRedisProvider } from '../helpers/fake-redis-provider';

/**
 * Transport limits of the API's socket servers, checked on the real gateways attached to one HTTP server as the
 * API does. None of these requests carries a token: they all run before the handshake middleware.
 */
describe('socket transport limits', function () {
  this.timeout(15000);
  let server: http.Server;
  let port: number;
  let notification: NotificationService;
  let desktop: DesktopProxySocketGateway;

  beforeEach(async () => {
    server = http.createServer();
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    port = (server.address() as AddressInfo).port;
    notification = new NotificationService(new AuthTokenService('limits-secret', 'scoped-secret'), createFakeRedisProvider());
    desktop = new DesktopProxySocketGateway({ verifyToken: async () => null } as never, {} as never);
    const mode = process.env.REDIS_MODE;
    process.env.REDIS_MODE = 'inprocess';
    try {
      notification.initialize(server);
      desktop.initialize(server);
    } finally {
      if (mode === undefined) delete process.env.REDIS_MODE;
      else process.env.REDIS_MODE = mode;
    }
  });

  afterEach(async () => {
    notification.shutdown();
    desktop.shutdown();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });

  const openSession = async (): Promise<string> => {
    const open = await (await fetch(`http://127.0.0.1:${port}/socket.io/?EIO=4&transport=polling`)).text();
    return JSON.parse(open.slice(1)).sid as string;
  };

  it('keeps serving after an upgrade on another path is reset', async () => {
    const errors: unknown[] = [];
    const record = (e: unknown) => errors.push(e);
    process.prependListener('uncaughtException', record);
    try {
      await new Promise<void>((resolve) => {
        const socket = net.connect(port, '127.0.0.1', () => {
          socket.write('GET /not-a-socket HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n');
          setTimeout(() => socket.resetAndDestroy(), 10);
        });
        socket.on('error', () => undefined);
        socket.on('close', () => resolve());
      });
      await new Promise((resolve) => setTimeout(resolve, 300));
    } finally {
      process.removeListener('uncaughtException', record);
    }
    expect(errors).to.deep.equal([]);
    expect(await openSession()).to.be.a('string');
  });

  it('closes a websocket peer that sends pings and never reads the pongs', async () => {
    const socket = net.connect(port, '127.0.0.1');
    const upgraded = await new Promise<boolean>((resolve) => {
      socket.once('connect', () =>
        socket.write(
          'GET /socket.io/?EIO=4&transport=websocket HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n' +
            'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n',
        ),
      );
      socket.once('data', (head) => resolve(head.toString().startsWith('HTTP/1.1 101')));
    });
    expect(upgraded).to.equal(true);
    socket.pause();
    // A masked client ping frame with a 125-byte payload (the largest a control frame may carry).
    const ping = Buffer.concat([Buffer.from([0x89, 0x80 | 125, 0, 0, 0, 0]), Buffer.alloc(125)]);
    const closed = new Promise<void>((resolve) => socket.once('close', () => resolve()));
    socket.on('error', () => undefined);
    let sent = 0;
    const limit = 50000;
    await new Promise<void>((resolve) => {
      const write = (): void => {
        while (sent < limit && !socket.destroyed) {
          sent += 1;
          if (!socket.write(ping)) {
            socket.once('drain', write);
            return;
          }
        }
        resolve();
      };
      socket.once('close', () => resolve());
      write();
    });
    const outcome = await Promise.race([
      closed.then(() => 'closed'),
      new Promise((resolve) => setTimeout(() => resolve('still open'), 2000)),
    ]);
    socket.destroy();
    expect(outcome, `${sent} pings sent`).to.equal('closed');
    expect(sent).to.be.below(limit);
  });

  it('refuses a polling body sent in more chunks than the limit', async () => {
    const sid = await openSession();
    let n = 0;
    const status = await new Promise<number | 'reset'>((resolve) => {
      const req = http.request(
        {
          host: '127.0.0.1',
          port,
          method: 'POST',
          path: `/socket.io/?EIO=4&transport=polling&sid=${sid}`,
          headers: { 'Content-Type': 'text/plain', 'Transfer-Encoding': 'chunked' },
        },
        (res) => {
          res.resume();
          resolve(res.statusCode ?? 0);
        },
      );
      req.on('error', () => resolve('reset'));
      const write = (): void => {
        while (n < 20000) {
          n += 1;
          if (!req.write('a')) {
            req.once('drain', write);
            return;
          }
        }
        req.end();
      };
      write();
    });
    // A reset only counts when it cut the body short: the refusal came before the body ended.
    if (status === 'reset') expect(n, 'chunks written before the reset').to.be.below(20000);
    else expect(status).to.equal(413);
    expect(await openSession()).to.be.a('string');
  });
});
