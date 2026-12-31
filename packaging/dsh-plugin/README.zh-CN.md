# AntAFuContext · DeepSeek Harness 插件

[English](https://unpkg.com/antafucontext-dsh-plugin@0.1.4-beta/README.md) · [AntAFuContext 主包](https://www.npmjs.com/package/antafucontext/v/0.1.4-beta)

插件使用 DeepSeek Harness（DSH）当前的模型在后台整理旧消息，需要配合 AntAFuContext 运行时使用。已通过 `install dsh --profile` 直接安装的 profile 无需再装插件。

## 安装

先确认 DSH 能正常对话，并准备好 npm、Node.js 和 Python 3.11+。DSH 0.4.0-rc.1 需要 Node.js `^24.22.3 || >=26.13.1`。把 `YOUR_PROFILE` 换成实际使用的配置名，例如 `headless` 或 `web`。

```sh
npx antafucontext@beta install dsh --runtime-only
dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta
```

重启 DSH，在新会话里用 `/afuctx-status` 查看状态。AFU 启动时会检查压缩接口，缺少必要接口时保留 DSH 原生压缩。

## 升级

运行 `afuctx update` 更新运行时，再为每个使用插件的 profile 重新执行上面的 `dsh plugin` 命令，最后重启 DSH。若找不到 `afuctx`，可以用 `npx antafucontext@beta update`。

[查看安装说明和实测版本](https://unpkg.com/antafucontext@0.1.4-beta/docs/install-notes.zh-CN.md)
