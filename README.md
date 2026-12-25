# shengsheng-kernel

生生内核：文件即状态的自反式 agent harness。Freestyle 是环境，这里是心智的身体。

运行环境为 Python 3.11+，本机验收使用 3.12。API 模式使用 Pydantic AI 的 OpenAIChatModel，脚本使用常驻的 QuickJS 工作进程。

```sh
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r pyproject.toml
```

## 运行机制

- **身体**：一个目录保存全部状态。每次读、写、模型调用都记入成本账本 `ledger/costs.jsonl`。
- **经历**：`log/events.jsonl`，只追加，哈希链可校验。
- **上下文组装规则**：`rules/versions/<版本>/assembly.json`（机制）和 `params.json`（数值）分开存放。版本不可改写，改规则就是提交新版本。
- **唤醒**：`wake/triggers.json` 定义收件箱、定时、文件变动三种触发。`tick` 在命中唤醒条件后才调用模型；文件变动可以只打脏位不唤醒。
- **护栏**：`meta/guard.json` 对心智只读。预算熔断在滚动窗口内超限即停止模型调用。脚本故障进入 `sys/pain.jsonl`，修复上下文带上当轮问题。
- **重放**：每次 API 请求发送前，`calls/requests/` 记录实际消息、工具定义和读取内容的快照引用。回合结束时 `calls/<编号>.json` 汇总各步用量及收据。离线 `replay` 校验事件链、文件哈希及上下文，复现当时的脚本故障。

## 使用

```sh
python3 -m shengsheng --body ./body init
python3 -m shengsheng --body ./body say "你好"
python3 -m shengsheng --body ./body tick      # 有触发则唤醒一次，否则输出 asleep
python3 -m shengsheng --body ./body replay    # 重建全部调用的上下文，有不一致则退出码为 1
python3 -m shengsheng --body ./body ledger
python3 -m shengsheng --body ./body set-param recent_events_n 5
```

默认使用不需要密钥的确定性模型 `echo`。设置 `SHENGSHENG_API_KEY`、`SHENGSHENG_MODEL`（可选 `SHENGSHENG_BASE_URL`）后使用 OpenAI 兼容接口。

## 用 ChatGPT 订阅驱动本机工作台

安装官方 Codex CLI（命令行选项按 0.180.0 验证），执行 `codex login` 并选择 ChatGPT 登录。确认 `codex login status` 显示 `Logged in using ChatGPT`。按下一节初始化和配对，把内核启动命令替换成：

```sh
python3 -m shengsheng --model codex desk --link "$HOME/.shengsheng/freestyle.json"
```

每次唤醒启动一个临时只读 Codex 会话，使用订阅额度，默认请求 gpt-6.3-astra。可用 SHENGSHENG_CODEX_MODEL 指定其他订阅型号。调用清单记录请求的型号，失败时不自动降级。仅支持文本。输入包括组装后的消息和本轮 Freestyle 工具定义，发送给 OpenAI。工具请求由 Freestyle 处理。登录由官方客户端管理，API 密钥登录会被拒绝。

重放校验内核交给 CLI 的文本。Codex 内部指令和推理过程由客户端管理。账本按一次 CLI 回合计一次调用，令牌数来自回合用量，订阅剩余额度以官方页面为准。

## 连接 Freestyle

两个终端分别在各自仓库根目录运行。首次使用先在内核仓库执行 `python3 -m shengsheng init`。同一份 body 同时只启动一个内核进程。配对文件放在用户私有目录中，避免进入代码库。

```sh
# shengsheng-kernel
mkdir -p -m 700 ~/.shengsheng
python3 -m shengsheng desk --link "$HOME/.shengsheng/freestyle.json"
```

```sh
# freestyle
BECOMING_DESK=1 BECOMING_LINK_FILE="$HOME/.shengsheng/freestyle.json" bash start.sh --dev
```

第一次连接会绑定本机工作区，每个工作区使用独立 body。控制面板的采集开关作用于整个心智，历史与回合清单按项目隔离。关闭采集影响之后的输入，已有记录保留供重放。开启共享时仅接收默认项目的组件读数。配对模式也会轮询定时和文件触发器，暂停后停止轮询。

在 Freestyle 发一条消息，打开上下文面板查看调用编号、各通道入选条数和字符数。停止 desk 后可执行 `python3 -m shengsheng replay 000001` 查看对应的上下文。Echo 只返回内容摘要。生成交互组件需要支持工具调用的模型，启用远程模型时会向该服务发送组装后的内容和工具定义。每轮完成后一次性返回正文与工具请求。

## 测试

```sh
python3 -m unittest discover -s tests -t .
```

## 双臂评测

`--evolve` 允许模型通过内部工具读写 `index/` 和 `data/`、设置脚本及定时唤醒。每次唤醒至多请求四次。私有操作在回合完成时提交。Freestyle 的界面调用保留原始 ID 和参数并交给前端。脚本返回 `wake: false` 时可直接更新状态和写出 `data/emit.txt`，返回 `wake: true` 时交给调度器。

在环境中配置 `SHENGSHENG_API_KEY`、`SHENGSHENG_BASE_URL` 和 `SHENGSHENG_MODEL`。在仓库根目录执行以下命令。每个模型独立运行一次，先选 `deepseek/deepseek-v4.1-flash-1214`，再选 `openai/gpt-6.3-astra`（Vercel AI Gateway 模型名）。

```sh
uv pip install -r evals/requirements.txt
PLAYWRIGHT_SKIP_BROWSER_GC=1 python3 -m playwright install chromium
python3 evals/check_gates.py
python3 evals/run.py --heldout-only
python3 -m shengsheng pulse --agent
```

每个样本包括 S4 裸对照都执行离线重放。每一步按服务端返回的 `prompt_tokens` 验证 6,000 上限，生成量另计。发送前的文本检查使用 tiktoken 的 o200k_base，图片及各供应商的计量差异以实际用量为准。每次发布都向 `metrics/pulse_history.jsonl` 追加一条记录。只有凑齐 S1–S4 各 5 个 heldout 样本且全部通过重放的实验臂，才会更新 `metrics/runs/<model_slug>-<arm>.json`。文件名沿用评测目录的模型名规则，例如 `openai_gpt-6.3-astra-frozen.json`。单样本或混合队列只追加标记为 `partial` 的历史记录。单样本审计与运行产物、Pulse 输入和最近一条记录分别留在本机的 `.telemetry/model-*/`、`.telemetry/inputs/` 和 `.telemetry/deviation_latest.json`，MLflow 数据留在 `mlruns/`。

跨机器同步前，双方先锁定同一个内核源码提交，并核对评测记录使用相同的 `git_sha`。各自完成两个实验臂的 heldout 发布后，运行 `git pull --rebase --autostash`。历史文件通过 Git 的 `union` 合并保留两端追加。拉取后逐行解析 `metrics/pulse_history.jsonl` 并核对两端的记录是否齐全，再确认每份 `metrics/runs/` 快照对应相同源码版本和最新的完整实验臂。若双方首次生成了同名快照，先把本机未跟踪的快照移到工作树外，拉取后核对并选择最新的完整结果。最后只提交历史和成绩快照，再推送。
