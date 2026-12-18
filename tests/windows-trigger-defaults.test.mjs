import test from 'node:test';
import assert from 'node:assert/strict';
import { afuTrigger } from '../src/afu_host_integrations/shared/runtime-client/src/telemetry.ts';

for (const [platform, large, small] of [['win32', 500000, 600000], ['linux', 500000, 600000], ['darwin', 500000, 600000]]) {
  test(`threshold defaults and overrides: ${platform}`, () => {
    assert.equal(afuTrigger(1000000, {}, platform).threshold, large);
    assert.equal(afuTrigger(999999, {}, platform).threshold, Math.floor(999999 * small / 1000000));
    assert.equal(afuTrigger(200000, {}, platform).threshold, small / 5);
    assert.equal(afuTrigger(1000000, {AFU_TRIGGER_RATIO:'0.37'}, platform).threshold, 370000);
    assert.equal(afuTrigger(1000000, {AFU_TRIGGER_RATIO:'auto'}, platform).threshold, large);
    assert.deepEqual(afuTrigger(undefined, {}, platform), {});
  });
}
