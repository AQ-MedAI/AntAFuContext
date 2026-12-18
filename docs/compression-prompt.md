# Shared compression instructions

The four default host integrations share `COMPRESSION_PROMPT` in
`src/afu_context_compact/compression_prompt.py`. The legacy
`CC_NATIVE_COMPACT_PROMPT` name is an alias, not a prompt extracted from a host.

- Native Claude/Codex keep the original system/instructions, tools and covered
  history prefix, then append the common instructions.
- Pi/DSH retain host-native messages and append the same instructions, plus the
  previous artifact when supplied. Source-range guidance limits which messages
  contribute new evidence without discarding the previous summary.
- Independent transcript requests and artifact-only consolidation use the same
  policy with labeled historical-query, previous-artifact and new-source inputs.
- The legacy coding and CC builder entry points delegate to the shared builder.
  Structured checkpoint/JSON-repair APIs remain separate opt-in SDK contracts;
  they are not used by the default four-platform plugin paths.

A replacement summary should preserve current goals, constraints, state,
verification evidence and remaining work; newer explicit corrections supersede
older state. It must not infer progress during artifact-only consolidation.
Historical user-query retention is unchanged. Credentials are excluded by the
instructions, which are not a substitute for deterministic security boundaries.

The summary envelope parser accepts complete summaries and rejects incomplete
structural output. Callers with explicit custom prompt/formatter overrides retain
those extension points. Prefix preservation tests verify request structure; they
cannot guarantee a provider cache hit. Model quality and compression ratio require
separate real-task evaluation.
