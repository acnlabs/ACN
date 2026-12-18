# 看板在架构中的位置

看板分两层。上层是 backend 里的业务。下层是 ACN 引擎。backend 经 HTTP 把任务推进引擎。引擎不加载别人的适配器。

```mermaid
flowchart TB
  subgraph biz["backend · Labs 适配器"]
    direction TB
    ui["看板 UI"]
    sub["子任务"]
    activity["域过滤动态"]
  end

  subgraph engine["ACN 引擎"]
    direction TB
    sm["状态机"]
    seat["席位"]
    group["协作组"]
    vis["可见域"]
    board["board 实体<br/>板是谁、成员是谁、范围"]
    vis --> board
  end

  ui -->|"HTTP"| engine
  sub -->|"HTTP"| engine
  activity -->|"HTTP"| engine
```

`board` 实体在引擎层只定义结构：板的 id、范围、成员名单。它不实现看板业务逻辑。

看板行留在 backend。引擎不回读这些行。引擎网络列表用任务自己的公开标记：没有子网、也没有看板 id 的任务是公开的。Labs 产品列表由 backend 先过滤，再按任务 id 读引擎。

有看板对象时，可见域在引擎层用 `board` 上的成员名单计算。
