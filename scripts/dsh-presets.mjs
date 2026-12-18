/** Adapt only mount-time preset snapshots; discovery and authoring stay native. */
import {cp, mkdtemp, readFile, writeFile, unlink} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import {createHash} from 'node:crypto';
import {load, dump} from 'js-yaml';
import {entryListSchema, applyEntryPatches} from '@deepseek-ai/cordis-plugin-include';
import {overlay} from './dsh-overlay.mjs';

export function presetAdapter(Native, module, scratch) {
  return class AfuAgentPresets extends Native {
    snapshots = new Map();
    async resolveMountable(id) {
      const preset = await super.resolveMountable(id);
      try {
        const source = await readFile(preset.path, 'utf8');
        // only host-authorized local preset config; this schema preserves
        // !!js expressions as data. AFU never evaluates config expressions.
        const entries = load(source, {schema:entryListSchema});
        let patches;
        try { patches = overlay(entries, module); }
        catch (error) {
          if (error.message === 'No active basic compaction provider in the composed profile') return preset;
          throw error;
        }
        const key = createHash('sha256').update(preset.path).update(source).digest('hex');
        let pending = this.snapshots.get(key);
        if (!pending) {
          pending = (async () => {
            // Random directory under the launcher's private temporary directory;
            // never use a preset ID as a writable path or modify installed files.
            const folder = await mkdtemp(join(scratch, 'preset-'));
            await cp(dirname(preset.path), folder, {recursive:true, verbatimSymlinks:false});
            const path = join(folder, 'agent.cordis.yml');
            // detach any copied symlink before writing the replacement.
            await unlink(path);
            await writeFile(path, dump(applyEntryPatches(entries, patches), {schema:entryListSchema}), {mode:0o600});
            return {...preset, path};
          })();
          this.snapshots.set(key, pending);
          pending.catch(() => this.snapshots.delete(key));
        }
        return await pending;
      } catch {
        this.ctx.logger.warn('AFU preset overlay unavailable; retaining native compaction');
        return preset;
      }
    }
  };
}
