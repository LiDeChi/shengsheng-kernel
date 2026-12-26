# shengsheng-kernel

生生内核：文件即状态的自反式 agent harness。Freestyle 是环境，这里是心智的身体。

运行环境为 Python 3.11+，本机验收使用 3.12。API 模式使用 Pydantic AI 的 OpenAIChatModel，脚本使用常驻的 QuickJS 工作进程。

```sh
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r pyproject.toml
```

## 研究与复现

[信息分层和对照实验](research/README.md)记录原文如何进入前台，分开报告检索、动作和失败原因。[陈隅试验](research/chenyu.md)分别考察修稿、纠正后的介入和读者理解。额外评测依赖只安装到独立环境。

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

在 Freestyle 发一条消息，打开上下文面板查看调用编号、各通道入选条数和字符数。停止 desk 后可执行 `python3 -m shengsheng replay 000001` 查看对应的上下文。Echo 只返回内容摘要。生成交互组件需要支持工具调用的模型，启用远程模型时会向该服务发送组装后的内容和工具定义。正文通过 SSE 发送，最终事件附带工具请求。

## 前台与后台

在配对命令的 `desk` 前加 `--evolve`，允许主心智写入简报、设置门控并使用内部工具。HTTP 的 `op="turn"` 总是走前台。OpenAI 兼容接口的前台优先用 `SHENGSHENG_LISTENER_MODEL`，未设置时沿用主模型。前台按 SSE 逐段发送 `content_delta`，最后发送带清单的 `done`。Echo 和订阅 CLI 在拿到完整结果时发一段。用户输入以 `human` 记入事件链，同一项目重复提交同一 `requestId` 和内容可复用结果。只有显式 `op="control", action="veto"` 会取消正在运行的推理并停用自设触发器。

主心智用 `body_write_or_evolve` 写入 `data/listener.json`。以下示例授权读取一段文本。

```json
{"brief":"依据授权资料回复。资料不足时请求后台查阅。","pointers":["data/notes.md#L2-L4"]}
```

行号从 1 起，两端均包含。允许规范的 `data/` 和 `index/` 文件路径。预置简报后，前台只收到简报、解引用的片段和本次用户输入，只能调用 `upward_signal({"request":"…"})`。没有简报时先用当前桌面请求中允许采集的通道与界面工具。直接调用 Python 的 `Desk.turn` 时，评测器可以省略 `op`，在尚未配置前台且后台空闲时直接测试主心智。

`data/on_signal.js` 可以读取 `signal.upward_signal`、`signal.project`、`signal.call_id` 和原始人类事件序号 `signal.event`。返回 `{wake:true}` 立即排队，`{wake:false,next_timer_s:30}` 保留原信号并延时 30 秒，`{wake:false}` 只处理本地状态。没有门控脚本时上行信号直接排队。调度器在后台空闲且到期时处理 `wake/signals.jsonl`，普通发话不会取消前一轮。

后台只可向对应项目投递已提供的界面工具。动作保存在 `desk/outbox.json`。轮询 `op="state"` 时，`outbox` 给出新增的 `{project,callId,actions}`，`cursor` 是该项目的下次起点。客户端可显式传入上次的 `cursor`，用 0 重读，省略则沿用本次服务进程内该项目的轮询进度。`mindStatus` 包含 `residuals`、`channels`、`listener` 指针和 `recentActions`。

## 派生进程、文件账单与外部输入

主心智可调用 `body_run_process(template_path, params, output_path)`。模板和输出是不同的 `data/` 文件，`params` 为有限数值字典。工具返回输出路径，可在同一轮用 `body_read(path)` 读取，也可用行号指针。常规私有写入在回合结束时提交，已成功抓取的网页及已完成的进程输出各自即时归档。

- `.js` 模板是 QuickJS 函数体。常驻工作进程使用独立上下文，提供 `params`、上次 JSON 输出 `state` 和 `read(pointer)`。`interval_s` 大于 0 时每次到期在 tick 执行，按同一输出路径重新运行并设为 0 可停止周期执行。状态解释器返回 `{states:{a:0.4},residual:0.6,pointer:"data/raw#L1-L3"}` 时，每个概率须在 0 到 1 之间，概率之和加残差须为 1。残差从阈值以内升至 `params.threshold` 以上时，内核将原始指针和残差排队。默认阈值为 1。
- JSON 模板如 `{"mode":"model","brief":"整理局部资料","pointers":["data/worlds/a/raw#L1-L2"],"steps":["提取事实","写出结果"]}`。每次执行独立组装上下文，只读授权片段，逐步累积本次对话，最后一条回复写到输出路径。步骤为 1 至 8 个字符串。位于 `data/worlds/<id>/` 的模板只能引用该目录内的文件。子代理没有父级工具。
- 默认组装和定时唤醒附带原始资源消耗及 `files[path].write/read`。自定义组装脚本可调用 `view_counts()`。只有主心智组装或显式读取数据文件计入采纳，前台、派生进程、门控、轮询和离线重放的读取均排除。
- `world_fetch(url, slug)` 接受公开 HTTPS 文本，原始 UTF-8 字节按 `env` 写入 `data/world/<slug>.md`。默认主机为 `docs.python.org`、`www.rfc-editor.org`、`developer.mozilla.org`、`www.w3.org`。操作者可用 `SHENGSHENG_WORLD_HOSTS` 覆盖为逗号分隔的可信主机全名。仅允许 443 端口、直连已解析的公网地址和 GET，不跟随重定向。总超时 8 秒，响应上限 512 KiB。网页原文作为数据保留。

## 收藏与验收

在已有的 Desk 认证、工作区、项目、`mindId` 与版本字段之外，收藏请求增加以下字段。额外的实例属性也会保留。

```json
{
  "op": "favorite",
  "object": {
    "object_id": "item-1",
    "type": "person",
    "appearance": "外形描述",
    "spec_path": "data/worlds/a/agent.json",
    "source_work": "work-1",
    "history_pointer": "data/worlds/a/history.md#L2-L5"
  }
}
```

`state.favorites` 返回本项目的实例。使用 `{"op":"favorite","object_id":"item-1","favorite":false}` 移出持久库。未收藏的对象不会自动入库。网页、进程输出和收藏变更都由事件链绑定 `calls/requests/` 收据与 `blobs/` 快照。离线 `replay_all(kernel, artifacts)` 在核验成功后将还原的文件字节填入传入的空字典，保留现场文件不变。取消收藏会移除当前实例，历史快照仍用于回放。旧版 v1 计费与撤销迁移已移除。

```sh
python3 -m unittest
python3 scripts/check_growth.py
# 源码提交后，追加本地实测记录
python3 scripts/check_growth.py --publish
python3 -m shengsheng pulse --agent
```

`pulse` 读取最新记录。上述本地检查复用仓库行数和提示词规则，检查冻结文件哈希与 0444 权限，在本机通过 HTTP 发送 12 个前台请求并校验阻塞中的后台任务。它使用本地模型和网页测试服务，不衡量公网延迟。Git 不保存普通文件的只读位，新检出环境需要恢复两份冻结文件的 0444 权限。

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

## 陈隅的危机手记

[双仓复跑说明、文章和盲审记录](examples/chenyu/README.md)展示了一次从纸面交互、后台提议、用户纠正到作者修订与回放的完整示例。测试读者由浏览器脚本模拟。

本地纸面摘要通过 `signal.stage` 进入采集已开启的项目。窗口只交给本地门控，需唤醒时入队的是项目标识和摘要哈希。门控可以按所装脚本保存判断和后果。未处理成功的窗口返回 503。共享的 `signal.component` 仍要求默认项目单独授权。纸面收藏从 `data/stages/<project>/<stage>.json` 查规格和历史，缺少依据时标记未关联。`stop` 只停指定投递批次，`pause` 暂停调度，全局 `veto` 还会中断推理并停用自设触发器。
