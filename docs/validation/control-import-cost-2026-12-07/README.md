# 控制面各进程的导入成本（S3 前置测量）

2026-12-07（America/Los_Angeles）。分支 `main`。状态：**开发机一次采样，用于决定 S3 是否值得做；未在生产或 Linux 上测过，未合并任何进程。**

收束计划 `.scratch/ops-simplification/spec.md` 的 S3 规定"合并前先量清楚钱花在哪"，因为 11-24 优化之后订阅 API 仍占约 111 MiB（PSS，生产），原因不明。这里用 [scripts/measure_control_memory.py](../../../scripts/measure_control_memory.py) 测每个常驻进程在**只导入、不启动、不读配置、不开端口**时的成本。

```sh
uv run --locked python scripts/measure_control_memory.py --output PRIVATE/import-cost.json
```

每个目标在各自的新解释器里跑：`-X importtime` 量导入耗时，`tracemalloc` 量导入后仍占着的 Python 块，`resource.getrusage` 量该解释器的峰值 RSS。完整数据见 [import-cost.json](import-cost.json)。

## 结果

| 进程 | 峰值 RSS | 导入后仍占的 Python 块 | 模块数 | 导入耗时 | 最贵的导入 |
| --- | --- | --- | --- | --- | --- |
| 订阅 API（`wayvia.api` + `uvicorn`） | 96.7 MiB | 19.78 MiB | 435 | 122.7 ms | pydantic、pydantic_core、asyncio |
| CLI（`wayvia.cli`） | 98.3 MiB | 20.19 MiB | 434 | 165.4 ms | httpx、click、inspect |
| 恢复监控（`wayvia.agent.recovery`） | 61.3 MiB | 10.42 MiB | 253 | 88.9 ms | pydantic、pydantic_core |
| 日志采集（`wayvia.telemetry.collector`） | 59.2 MiB | 10.09 MiB | 253 | 58.0 ms | pydantic_core、re |
| agent（`wayvia.agent`） | 58.1 MiB | 9.66 MiB | 240 | 78.7 ms | pydantic_core、dataclasses |
| 线路池（`wayvia.provider.route_pool`） | 43.0 MiB | 6.51 MiB | 191 | 50.2 ms | logging、inspect |
| 官方客户端管理（`wayvia.provider.fleet`） | 37.5 MiB | 5.00 MiB | 154 | 21.0 ms | enum、dis、ssl |
| 统计采集（`wayvia.services.usage`） | 19.3 MiB | 0.07 MiB | 77 | 9.5 ms | re、enum |

## 读法

- **订阅 API 的 111 MiB 不是"丢了的内存"，主要是地板价。** 什么都不做、不读规则、不开端口，这个进程就已经 96.7 MiB RSS，而其中只有 19.8 MiB 是 Python 自己分配并留下的块；其余是解释器基线加 pydantic_core、uvicorn 的原生部分。所以 11-24 之后剩下的那部分，靠继续压 Python 对象很难再降多少。
- **要省的是进程数，不是每个进程的对象。** 八个目标各自的地板价合计 81.7 MiB 的 Python 块，加上每个进程一份解释器基线。按上表，去掉一个进程大约省它那一份 37–60 MiB 的 RSS 基线，这正是 S3 把进程并成两个的理由。
- **统计采集几乎没有导入成本**（0.07 MiB），它的占用全在运行时。单看导入不能判断它，S3 的验收仍要测合并前后的 PSS。
- 表里的 CLI 一行不是常驻进程，列出来是为了看清一次 `wayvia` 命令的地板价。

## 未验证

- macOS arm64 开发机的一次采样。Linux 上 RSS 的口径与这里不同，生产量的是 PSS（多进程共享同一份库时更低），两者不能直接相减。真要给 S3 结论，还要在入口主机上跑同一个脚本。
- 导入成本是下限，不含请求时加载的 117,709 项规则，也不含运行中的缓存。
- 没有合并任何进程，没有改生产，也没有启动任何服务或打开任何端口。
