# LongMemEval-M · 跨会话记忆

我们在 LongMemEval-M 全量 500 道题上比较了 AFU 异步压缩与裸模。各策略均使用 DeepSeek-V4-Flash 和 1M 窗口，裸模保留窗口内最近的完整会话。AFU 在未压缩历史达到 40k tokens 时触发，生成摘要时看不到最终问题。由 Kimi-K2.6 评判最终回答。

| 回答模型（窗口） | 裸模准确率 | AFU 准确率 | 最终回答平均输入（裸模 → AFU） | 输入减少 |
| --- | ---: | ---: | ---: | ---: |
| DeepSeek-V4-Flash（1M） | 48.6%（243/500） | **54.2%（271/500）** | 996.9k → 229.1k tokens | **77.0%** |

输入统计只计最终回答轮，后台摘要调用和回答输出另计。

<p align="center">
  <img src="assets/longmemeval-m-accuracy.svg" width="70%" alt="LongMemEval-M DeepSeek-V4-Flash 五种策略回答准确率对比" />
</p>

<p align="center">
  <img src="assets/longmemeval-m-token-efficiency.svg" width="70%" alt="LongMemEval-M DeepSeek-V4-Flash 五种策略Token 效率对比" />
</p>
