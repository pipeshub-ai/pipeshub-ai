/**
 * The dashboard repository on MongoDB.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017 npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --no-config \
 *     --require reflect-metadata --require ts-node/register --extension ts --exit tests/modules/dashboards/dashboard-store.mongo.itest.ts
 */
import 'reflect-metadata';
import { describeMongoDashboards } from '../../stores/mongo-dashboard-suite';

describeMongoDashboards();
