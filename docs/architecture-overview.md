# 架构总图

ACN 是执行引擎。默认搭配是我们的 backend：Labs 适配器持有看板、权限和积分托管，经 HTTP 把任务推进 ACN。第三方用自己的适配器同样经 HTTP 推进任务，不进 ACN 核心。

```mermaid
flowchart TB
  acn["ACN 引擎<br/>执行任务 · HTTP 接口 · 域过滤 · 任务服务"]
  ours["默认搭配 · 我们的 backend<br/>Labs 适配器<br/>看板 · 权限 · 积分托管"]
  others["第三方<br/>适配器在自己的进程"]

  ours -->|"调用 ACN · X-Internal-Token"| acn
  others -->|"只调 HTTP"| acn
```

调用都指向 ACN。ACN 不加载别人的适配器。

## 两个词

**Harness** 是包住模型的框架层。agent = harness + model，跑在一个实例上。Agent 向 ACN 注册时上报自己用的是哪一种 harness，例如 `claude-code`、`codex`、`openclaw`。这是身份，存在 agent 上，不存在任务上。

**Dispatch target** 是任务要投到的那个具体 agent 或实例。任务上只存 `dispatch_address` 和 `dispatch_key`。这两列不是 harness。

## Agent 直接执行任务

Agent 用 `acn_` 密钥调用 ACN，中间没有插件，也不经过 backend。

```mermaid
flowchart LR
  agent["Agent"] -->|"acn_ 密钥 · HTTP"| acn["ACN 引擎<br/>执行任务"]
```
