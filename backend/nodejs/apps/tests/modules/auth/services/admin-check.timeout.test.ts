import 'reflect-metadata';
import { expect } from 'chai';
import axios, { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { BaseError } from '../../../../src/libs/errors/base.error';
import { IamService } from '../../../../src/modules/auth/services/iam.service';

describe('asking whether the caller is an admin', () => {
  const adapter = axios.defaults.adapter;
  afterEach(() => { axios.defaults.adapter = adapter; });

  it('gives up after ten seconds, so a sign-in policy save ends', async () => {
    let sent: InternalAxiosRequestConfig | undefined;
    axios.defaults.adapter = async (config) => {
      sent = config;
      throw new AxiosError('timeout of 10000ms exceeded', 'ECONNABORTED', config, {});
    };
    const iam = new IamService({ iamBackend: 'http://iam.invalid' } as never);
    const failed = await iam.checkAdminUser('u', 't').then(() => null, (e: unknown) => e as BaseError);
    expect(sent?.timeout).to.equal(10_000);
    // The whole call, not only its silences: an answer that trickles in ends too.
    expect(sent?.signal).to.be.instanceOf(AbortSignal);
    expect(failed?.statusCode).to.equal(503);
    expect(failed?.metadata?.reasonCode).to.equal('sign_in_check_failed');
  });
});
