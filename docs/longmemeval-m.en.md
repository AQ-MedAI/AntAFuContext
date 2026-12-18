# LongMemEval-M · Cross-session memory

We evaluated all 500 questions with DeepSeek-V4-Flash and a one-million-token window. The uncompressed baseline retained the most recent complete sessions that fit the window. AFU triggered compaction after 40k tokens of uncompressed history, with the final question hidden during summarization. Kimi-K2.6 judged the final answers.

| Answer model (window) | Baseline accuracy | AFU accuracy | Mean final input (baseline → AFU) | Input reduction |
| --- | ---: | ---: | ---: | ---: |
| DeepSeek-V4-Flash (1M) | 48.6% (243/500) | **54.2% (271/500)** | 996.9k → 229.1k tokens | **77.0%** |

Input figures cover the final answer request. Background summary calls and output tokens are counted separately.

<p align="center">
  <img src="assets/longmemeval-m-accuracy.en.svg" width="70%" alt="Answer accuracy across five strategies on LongMemEval-M" />
</p>

<p align="center">
  <img src="assets/longmemeval-m-token-efficiency.en.svg" width="70%" alt="Final input token efficiency across five strategies on LongMemEval-M" />
</p>
