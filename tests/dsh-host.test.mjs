import test from 'node:test';
import assert from 'node:assert/strict';
import {copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {execFileSync, spawnSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {BasicCompactionEngine} from '@deepseek-ai/dsh-compaction-basic';

function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), 'afu-dsh-modules-'));
  t.after(() => rmSync(dir, {recursive:true, force:true}));
  function pkg(name, source) {
    const root = join(dir, 'node_modules/@deepseek-ai', name);
    mkdirSync(root, {recursive:true});
    // No ./package.json export.
    writeFileSync(join(root, 'package.json'), '{"exports":"./main.mjs"}');
    writeFileSync(join(root, 'main.mjs'), source);
  }
  pkg('dsh-compaction-basic', 'export class BasicCompactionEngine { static host = true }');
  pkg('dsh-llm', 'export class BlockAssembler {} export function createUserMessage() {}');
  const bin = join(dir, 'cli.mjs');
  const adapter = join(dir, 'adapter.mjs');
  const provider = join(dir, 'provider.mjs');
  writeFileSync(bin, '');
  writeFileSync(adapter, `
    const host = globalThis.__afuDshHost;
    if (!host.BasicCompactionEngine.host || !host.BlockAssembler || !host.createUserMessage || host.version !== undefined)
      throw Error('incomplete host');
    export default class Adapter extends host.BasicCompactionEngine {}
  `);
  function run() {
    const code = "import Adapter from " + JSON.stringify(pathToFileURL(provider).href) + "; console.log(Adapter.name)";
    const result = spawnSync(process.execPath, ['--input-type=module', '-e', code],
      {encoding:'utf8', env:{...process.env, AFU_STATE_DIR:dir}});
    assert.equal(result.status, 0, result.stderr);
    return result;
  }
  return {dir, bin, adapter, provider, pkg, run};
}

test('overlay loads the host and adapter when package.json is private', t => {
  const {dir, bin, adapter, run} = fixture(t);
  execFileSync(process.execPath, ['scripts/dsh-overlay.mjs', adapter, dir, bin],
    {input:'- id: basic\n  name: "@deepseek-ai/dsh-compaction-basic"\n'});
  assert.equal(run().stdout.trim(), 'Adapter');
});

test('plugin keeps the host with private metadata and distinguishes adapter errors', t => {
  const {dir, adapter, provider, run} = fixture(t);
  copyFileSync('packaging/dsh-plugin/provider.mjs', provider);
  assert.match(run().stderr, /runtime not found/);
  writeFileSync(join(dir, 'dsh-runtime.json'), JSON.stringify({adapter:pathToFileURL(adapter).href}));
  assert.equal(run().stdout.trim(), 'Adapter');
  writeFileSync(adapter, "throw Error('private diagnostics')");
  const failed = run();
  assert.equal(failed.stdout.trim(), 'BasicCompactionEngine');
  assert.match(failed.stderr, /adapter load failed/);
  assert.doesNotMatch(failed.stderr, /runtime not found|private diagnostics/);
  rmSync(adapter);
  assert.match(run().stderr, /adapter load failed/);
});

function hostApi(t, version) {
  const previous = globalThis.__afuDshHost;
  t.after(() => { globalThis.__afuDshHost = previous; });
  class Engine { compactIfNeeded() {} compactRegion() {} summarize() {} }
  globalThis.__afuDshHost = {version, BasicCompactionEngine:Engine,
    BlockAssembler:class { push() {} blocks() {} }, createUserMessage:() => ({})};
  return Engine;
}

for (const version of ['', '0.4.0-rc.1', '1.2.3', 'custom-build']) {
  test('compaction uses the host API with version ' + (version || 'unknown'), async t => {
    const Engine = hostApi(t, version);
    const mod = await import('../src/afu_host_integrations/dsh/dist/index.js?version=' + version);
    assert.equal(mod.default, mod.CompactDshEngine);
    assert.equal(Object.getPrototypeOf(mod.default), Engine);
    assert.equal(mod.dshMessagesToRequest([], 's').metadata.runtime_version, version || 'unknown');
  });
}

for (const [module, hook] of [
  ['BasicCompactionEngine', 'compactIfNeeded'],
  ['BasicCompactionEngine', 'compactRegion'],
  ['BasicCompactionEngine', 'summarize'],
  ['BlockAssembler', 'push'],
  ['BlockAssembler', 'blocks'],
]) {
  test('host without ' + hook + ' keeps its native engine even on a tested release', async t => {
    const Engine = hostApi(t, '0.4.0-rc.1');
    delete globalThis.__afuDshHost[module].prototype[hook];
    const mod = await import('../src/afu_host_integrations/dsh/dist/index.js?hook=' + hook);
    assert.equal(mod.default, Engine);
  });
}

for (const missing of ['BasicCompactionEngine', 'BlockAssembler', 'createUserMessage']) {
  test('adapter falls back as a unit without ' + missing, async t => {
    const previous = globalThis.__afuDshHost;
    t.after(() => { globalThis.__afuDshHost = previous; });
    function unexpected() { throw Error('mixed host API'); }
    globalThis.__afuDshHost = {version:'0.3.0', BasicCompactionEngine:class {},
      BlockAssembler:unexpected, createUserMessage:unexpected, [missing]:undefined};
    const mod = await import('../src/afu_host_integrations/dsh/dist/index.js?missing=' + missing);
    assert.equal(mod.default, globalThis.__afuDshHost.BasicCompactionEngine ?? mod.CompactDshEngine);
    assert.equal(Object.getPrototypeOf(mod.CompactDshEngine), BasicCompactionEngine);
    assert.equal(mod.dshMessagesToRequest([], 's').metadata.runtime_version, '0.2.2-rc.1');
    const ctx = {llm:{
      resolveModelInfo:async () => ({context:{contextWindow:200000}}),
      async *stream() {
        yield {type:'text-delta', index:0, text:'ok'};
        yield {type:'finish', reason:{kind:'stop'}};
      },
    }};
    const agent = {options:{provider:'p', model:'m'}, session:{id:'s', requestHeader:()=>undefined}};
    const binding = await mod.dshHostBinding(ctx, agent, () => 0);
    assert.equal(await binding.complete('prompt', new AbortController().signal), 'ok');
  });
}

for (const [name, modern, legacy, expected] of [
  ['0.3.x', 'watchConfig() {}', '', true],
  ['0.2.2', '', 'registerConfig() {}', true],
  ['unknown', 'registerConfig() {}', 'watchConfig() {}', false],
]) {
  test('probe detects HMR capabilities for ' + name, t => {
    const {dir, bin, pkg} = fixture(t);
    pkg('dsh-app-boot', 'export function loadLayeredEnv() {} export function resolveProfileDir() { return ' + JSON.stringify(dir) + '; }');
    pkg('dsh-hmr', 'export default class {' + modern + '}');
    pkg('cordis-plugin-hmr', 'export default class {' + legacy + '}');
    writeFileSync(join(dir, 'package.json'), '{}');
    const result = execFileSync(process.execPath, ['scripts/dsh-web-probe.mjs', bin, 'web']);
    assert.equal(JSON.parse(result).hmrCompatible, expected);
  });
}
