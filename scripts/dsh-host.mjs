import {realpathSync} from 'node:fs';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';

/** Prefer the running CLI's engine, even if a version manager moved the CLI. */
export async function loadDshHost(...entries) {
  for (const entry of new Set(entries)) {
    if (!entry) continue;
    try {
      const host = createRequire(realpathSync(entry));
      const load = async name => import(pathToFileURL(host.resolve(name)).href);
      const basic = await load('@deepseek-ai/dsh-compaction-basic');
      const BasicCompactionEngine = basic.BasicCompactionEngine ?? basic.default;
      if (typeof BasicCompactionEngine !== 'function') continue;
      // A missing LLM helper must not switch an active host to an older
      // installation's session format. The adapter can return this engine as-is.
      const {BlockAssembler, createUserMessage} = await load('@deepseek-ai/dsh-llm').catch(() => ({}));
      let version;
      try { version = host('@deepseek-ai/dsh-compaction-basic/package.json').version; }
      catch { /* A package may hide its manifest via exports. */ }
      return {version, BasicCompactionEngine, BlockAssembler, createUserMessage};
    } catch { /* Try the installation path, then the bundled API. */ }
  }
}
