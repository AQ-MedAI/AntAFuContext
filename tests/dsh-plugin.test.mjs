import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

test('plugin patch stands aside when the profile already uses the AFU bundle', () => {
 const patch=readFileSync('packaging/dsh-plugin/cordis.patch.yml','utf8');
 assert.equal((patch.match(/afu-context-profile-/g)||[]).length,3);
 assert.match(patch,/commands\.mjs/);
 assert.match(patch,/dsh-web-app/);
});

test('preset rewrite replaces only active basic compaction and leaves the input alone', async () => {
 const source=readFileSync('packaging/dsh-plugin/presets.mjs','utf8');
 const body=source.slice(source.indexOf('export function withAfuCompaction'),source.indexOf('const prototype='));
 const {withAfuCompaction}=await import('data:text/javascript,'+encodeURIComponent(body));
 const rows=[{id:'x',name:'other'},{id:'compaction',group:true,config:[{id:'compaction-basic',name:'@deepseek-ai/dsh-compaction-basic'},{id:'off',name:'@deepseek-ai/dsh-compaction-basic',disabled:true}]}];
 const out=withAfuCompaction(rows,'file:///afu.mjs','file:///cmd.mjs');
 assert.equal(out[1].config[0].name,'file:///afu.mjs');
 assert.equal(out[1].config[0].id,'compaction-basic');
 assert.equal(out[1].config[1].name,'file:///cmd.mjs');
 assert.equal(out[1].config[2].name,'@deepseek-ai/dsh-compaction-basic');
 assert.equal(rows[1].config[0].name,'@deepseek-ai/dsh-compaction-basic');
});
