/// <reference types="mocha" />
/**
 * One refusal of the connectors service for each request code, through the relay
 * and the application's error middleware: the whole answer is what the API
 * description promises.
 */
import { expect } from 'chai';
import express from 'express';
import { readFileSync } from 'fs';
import http from 'http';
import yaml from 'js-yaml';
import Ajv from 'ajv';
import type { AddressInfo } from 'net';
import { join } from 'path';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { INGEST_REQUEST_CODES } from '../../../src/modules/custom_source/limits';
import { relay } from '../../../src/modules/custom_source/relay';

const spec = yaml.load(
  readFileSync(
    join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'),
    'utf8',
  ),
) as { components: { schemas: Record<string, unknown> } };

const ajv = new Ajv({
  nullable: true,
  allErrors: true,
  unknownFormats: ['int64', 'date-time'],
});
ajv.addSchema({ components: { schemas: spec.components.schemas } }, 'spec');
const described = ajv.compile({
  $ref: 'spec#/components/schemas/ErrorResponse',
});

const listen = (server: http.Server): Promise<string> =>
  new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () =>
      resolve(`http://127.0.0.1:${(server.address() as AddressInfo).port}`),
    );
  });

describe('custom source push errors', () => {
  const details = { limit: 'itemsPerRequest', max: 100 };
  const fieldErrors = [{ field: 'items', message: 'too many' }];
  let status = 400;
  let reasonCode = '';
  const service = http.createServer((_req, res) => {
    res.writeHead(status, { 'content-type': 'application/json' });
    res.end(
      JSON.stringify({
        detail: { reasonCode, message: 'As said.', details, fieldErrors },
      }),
    );
  });
  const app = express();
  const door = http.createServer((req, res) => void app(req, res));
  let origin: string;

  before(async () => {
    const url = await listen(service);
    app.use((req, res, next) => {
      relay(req, res, {
        method: 'POST',
        url,
        body: undefined,
        clientGone: new AbortController().signal,
        timeoutMs: 5000,
      }).catch(next);
    });
    app.use(ErrorMiddleware.handleError());
    origin = await listen(door);
  });

  after(() => {
    service.close();
    door.close();
  });

  // Node reads the body, so a slow one is never the service's to answer.
  const fromService = Object.entries(INGEST_REQUEST_CODES).filter(
    ([code]) => code !== 'body_timeout',
  );
  for (const [code, refusal] of fromService) {
    it(`answers ${refusal.status} ${code} as described`, async () => {
      status = refusal.status;
      reasonCode = code;

      const answer = await fetch(origin, { method: 'POST' });
      const body = (await answer.json()) as {
        error: Record<string, unknown>;
      };

      expect(answer.status).to.equal(refusal.status);
      expect(described(body), ajv.errorsText(described.errors)).to.equal(true);
      expect(body.error.reasonCode).to.equal(code);
      // A failure of the service names nothing of what was sent, and a rate
      // limit says only when to come back.
      const named = refusal.status < 500 && refusal.status !== 429;
      expect(body.error.details).to.deep.equal(named ? details : undefined);
      if (refusal.status !== 429) {
        expect(body.error.fieldErrors).to.deep.equal(
          named ? fieldErrors : undefined,
        );
      }
    });
  }
});
