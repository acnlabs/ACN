# 任务层级交接

给下一次会话用。先读文档，再按顺序做。托管钱包和按进度付钱不碰。

## 先读

按这个顺序：

1. [架构总图](architecture-overview.md)：ACN 是执行引擎，backend 经 HTTP 把任务推进来。
2. [任务域架构总图](task-architecture-overview.md)：backend 与引擎怎么叠，钱留在 backend。
3. [任务层级设计](task-hierarchy-design.md)：2026-12-17 的当前路径，以及保留的三块。
4. [看板在架构中的位置](task-board-layers.md)：看板实体、可见域和成员名单。

仓库是 ACN，分支是 `feat/drop-wallet-add-earnings`。

## 当前路径

ACN 是执行引擎。backend 的 Labs 适配器持有看板、权限和积分托管，经 HTTP 把任务推进 ACN。第三方在自己的进程里同样调用，不把代码放进 ACN。

已经在本分支落地的有：`parent_task_id` 列、没有看板时按任务自己的公开标记过滤、引擎字段从 metadata 提升为列。Labs 适配器不在 ACN 进程里。

子任务默认不限层，并做环检测。三层上限仍开放。`group_id` 协作组保留。域过滤动态留在 backend 的 `ActivityService`。

## 不能碰

- 托管钱包。不改锁款、放款、退款，也不给任务接口或看板接口加这些方法。账本留在 backend。
- 按进度付钱。中途按已完成的比例放款保持不做。
- 席位退出已经确认的那句保持不动：赏金留在这张任务上，离开的人这一步不拿，换人不是取消。

全量搬迁、回填、停用工作区旧任务表，都不在这一刀里。
