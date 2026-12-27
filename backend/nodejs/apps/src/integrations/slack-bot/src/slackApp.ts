import { App, type Authorize, type Receiver } from '@slack/bolt';
import receiver from './receiver';
import authorizeFn from './authorizeFn';
import { slackClientOptions } from './utils/web-api';

export function createSlackApp(customReceiver: Receiver, customAuthorizeFn: Authorize<boolean>): App {
  const clientOptions = slackClientOptions();
  return new App({
    authorize: customAuthorizeFn,
    receiver: customReceiver,
    socketMode: false,
    // Bolt gives its clients the app's logger, so the app must get ours.
    logger: clientOptions.logger,
    clientOptions,
  });
}

let app: App | undefined;

if (!app) {
  app = createSlackApp(receiver, authorizeFn);
}

export default app!;
