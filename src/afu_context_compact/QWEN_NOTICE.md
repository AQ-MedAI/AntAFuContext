# Qwen 分词词表说明

`qwen.tiktoken` 来自阿里巴巴公开的 DashScope SDK，版权归 Alibaba, Inc. 及其关联公司所有，采用 Apache License 2.0（见包内 LICENSE）。以下保留版权声明原文：

`qwen.tiktoken` is from Alibaba's public DashScope SDK, copyright Alibaba, Inc.
and its affiliates, licensed under Apache License 2.0 (see the package LICENSE).

来源：[DashScope 1.27.4](https://pypi.org/project/dashscope/1.27.4/)，wheel 内资源路径为 `dashscope/resources/qwen.tiktoken`。上游许可证：[LICENSE](https://github.com/dashscope/dashscope-sdk-python/blob/main/LICENSE)。

SHA-256: `b2b1b8dfb5cc5f024bafc373121c6aba3f66f9a5a0269e243470a1de16a33186`.
文件内容也与 DashScope Java SDK 2.13.0 中的 `qwen.tiktoken` 完全一致。

本地估算器使用普通 BPE 编码，空白字符处理与 Java SDK 的正则行为一致，不做 Unicode 归一化或特殊 Token 展开。仅含空白的输入计为零。

此估算只统计正文，不包含具体模型的对话协议开销。来源显式提供的 Token 数优先；如需使用其它模型的分词器，可注入自己的估算器。
