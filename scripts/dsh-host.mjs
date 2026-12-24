import {realpathSync} from 'node:fs';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';

/** Resolve one complete host API, even if a version manager moved the CLI. */
export async function loadDshHost(...entries) {
  for (const entry of new Set(entries)) {
    if (!entry) continue;
    try {
      const host = createRequire(realpathSync(entry));
      const load = name => import(pathToFileURL(host.resolve(name)).href);
      const [{BasicCompactionEngine}, {BlockAssembler, createUserMessage}] = await Promise.all([
        load('@deepseek-ai/dsh-compaction-basic'), load('@deepseek-ai/dsh-llm'),
      ]);
      if (![BasicCompactionEngine, BlockAssembler, createUserMessage].every(fn => typeof fn === 'function')) continue;
      let version;
      try { version = host('@deepseek-ai/dsh-compaction-basic/package.json').version; }
      catch { /* A package may hide its manifest via exports. */ }
      return {version, BasicCompactionEngine, BlockAssembler, createUserMessage};
    } catch { /* Try the installation path, then the bundled API. */ }
  }
}
