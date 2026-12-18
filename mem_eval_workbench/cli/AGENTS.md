# `mem_eval_workbench.cli` — Thin CLI Entrypoints

## 模块地图

面向终端与自动化脚本的统一薄命令行入口层，与 `pyproject.toml` 中的 `[project.scripts]` 严格一一对应：

| 命令 | 模块 | 职责 |
| --- | --- | --- |
| `mem-eval` | `eval_cli.py` | 转发至 `mem_eval.engine.workers.*`、`cache_doctor` 与 `identity.cli` |
| `mem-daily` | `daily_cli.py` | 转发至 `mem_eval_workbench.daily.*`（`run`/`target`/`prune`/`update`）与 `reporting.*`（`diff`/`summary`/`trend`） |
| `mem-perf` | `perf_cli.py` | 性能剖面 `run`/`verify`/`report`/`compare` 及 `gateway`/`sut` 服务入口 |
| `mem-workbench` | `workbench_cli.py` | `serve` 启动 Uvicorn FastAPI 工作台，`worker` 执行单个任务目录 |

## 行为铁律

- 仅做参数解析、终端展示、薄分发与统一退出码映射（`ExitCode`：0 成功、1 运行错误、2 配置/参数错误、3 超时熔断、4 锁冲突），不编写核心业务逻辑。
- 禁止 `sys.path` 注入或硬编码真实主机 IP / 凭据。

## 与其他子目录的边界

- `terminal.py` 统一渲染帮助、诊断和报告路径。颜色只用于交互式终端，遵守 `NO_COLOR` 和 `TERM=dumb`。附加提示只写交互式 stderr，保留 stdout 的 JSON 和字段协议。
- `eval_cli.py` 透传的引擎子命令仍由各自模块解析参数和生成输出。
