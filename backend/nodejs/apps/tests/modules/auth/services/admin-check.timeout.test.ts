import 'reflect-metadata';
import { expect } from 'chai';
import axios, { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { IamService } from '../../../../src/modules/auth/services/iam.service';

describe('asking whether the caller is an admin', () => {
  const adapter = axios.defaults.adapter;
  afterEach(() => { axios.defaults.adapter = adapter; });

  it('gives up after ten seconds, so a change holding its turn ends', async () => {
    let sent: InternalAxiosRequestConfig | undefined;
    axios.defaults.adapter = async (config) => {
      sent = config;
      throw new AxiosError('timeout of 10000ms exceeded', 'ECONNABORTED', config, {});
    };
    const iam = new IamService({ iamBackend: 'http://iam.invalid' } as never);
    const failed = await iam.checkAdminUser('u', 't').then(() => null, (e: unknown) => e as AxiosError);
    expect(sent?.timeout).to.equal(10_000);
    expect(failed?.code).to.equal('ECONNABORTED');
  });
});
