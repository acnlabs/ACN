# 看板在架构中的位置

看板分三层。上层是 backend 里的业务。中间是两块彼此独立的注册表。底层是 ACN 引擎。调用只向下：上层调中间，中间调底层。引擎不认识上面两层。

```mermaid
flowchart TB
  subgraph biz["上层 · backend 业务"]
    direction TB
    ui["看板 UI"]
    sub["子任务"]
    activity["域过滤动态"]
  end

  subgraph mid["中间 · 注册表"]
    direction TB
    tasks["ITaskProvider 注册表<br/>ACN 定义接口<br/>Labs 是第一家插件，实现任务数据"]
    boards["IBoardProvider 注册表<br/>与任务注册表分开<br/>Labs 是第一家插件，实现看板数据"]
  end

  subgraph engine["底层 · ACN 引擎"]
    direction TB
    sm["状态机"]
    seat["席位"]
    group["协作组"]
    vis["可见域"]
    board["board 实体<br/>板是谁、成员是谁、范围"]
    vis --> board
  end

  ui --> boards
  sub --> tasks
  activity --> tasks
  activity --> boards
  tasks --> sm
  tasks --> seat
  tasks --> group
  boards --> board
```

`board` 实体在引擎层只定义结构：板的 id、范围、成员名单。它不实现看板业务逻辑。

Labs 插件负责从 backend 拉实际看板数据，映射成这个结构。

可见域的计算在引擎层，用的是 `board` 上的成员名单。
