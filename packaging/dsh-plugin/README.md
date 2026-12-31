# AntAFuContext for DeepSeek Harness

[简体中文](https://unpkg.com/antafucontext-dsh-plugin@0.1.4-beta/README.zh-CN.md) · [AntAFuContext](https://www.npmjs.com/package/antafucontext/v/0.1.4-beta)

This plugin lets DeepSeek Harness (DSH) summarize older messages in the background using the current model. It needs the AntAFuContext runtime. If you installed AFU directly with `install dsh --profile`, skip this plugin for that profile.

## Install

Start with a working DSH installation, npm, Node.js and Python 3.11+. DSH 0.4.0-rc.1 requires Node.js `^24.22.3 || >=26.13.1`. Replace `YOUR_PROFILE` with your profile name, such as `headless` or `web`.

```sh
npx antafucontext@beta install dsh --runtime-only
dsh plugin --profile YOUR_PROFILE add antafucontext-dsh-plugin@beta
```

Restart DSH and check `/afuctx-status` in a new session. AFU checks the compaction API at startup. If required hooks are missing, DSH keeps its native compaction engine.

## Upgrade

Run `afuctx update` to update the runtime. Repeat the `dsh plugin` command above for each profile using this plugin, then restart DSH. If `afuctx` is unavailable, use `npx antafucontext@beta update`.

[Installation notes and tested versions](https://unpkg.com/antafucontext@0.1.4-beta/docs/install-notes.md)
