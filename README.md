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
- `world_fetch(url, slug)` 接受公开 HTTPS 文本，原始 UTF-8 字节按 `env` 写入 `data/world/<slug>.md`。默认主机为 `docs.python.org`、`www.rfc-editor.org`、`developer.mozilla.org`、`www.w3.org`。操作者可用 `SHENGSHENG_WORLD_HOSTS` 覆盖为逗号分隔的可信主机全名。仅允许 443 端口与 GET，默认直连已解析的公网地址，不跟随重定向。总超时 8 秒，响应上限 512 KiB。网页原文作为数据保留。

## 收藏与验收

纸面沿用已认证的 Desk 会话。收藏时传作品和对象标识，服务端从作品登记表解析外形、作品来源、规格路径与历史指针。下例省略由宿主填入的项目、心智标识和版本。

```json
{
  "op": "favorite",
  "enabled": true,
  "object": {
    "stageId": "work-a",
    "object_id": "item-1",
    "kind": "item",
    "name": "音叉"
  }
}
```

`state.favorites` 只返回本项目已收藏的对象。用同一对象和 `"enabled": false` 取消收藏。已钉住的常驻项保留自己的位置和记忆。网页、进程输出和收藏变更都由事件链绑定 `calls/requests/` 收据与 `blobs/` 快照。离线 `replay_all(kernel, artifacts)` 在核验成功后将还原的文件字节填入传入的空字典，保留现场文件不变。取消收藏会移除当前实例，历史快照仍用于回放。旧版 v1 计费与撤销迁移已移除。

```sh
python3 -m unittest
python3 scripts/check_growth.py
# 源码提交后，追加本地实测记录
python3 scripts/check_growth.py --publish
python3 -m shengsheng pulse --agent
```

`pulse` 读取最新记录。上述本地检查复用仓库行数和提示词规则，检查冻结文件哈希与 0444 权限，在本机通过 HTTP 发送 12 个前台请求并校验阻塞中的后台任务。它使用本地模型和网页测试服务，不衡量公网延迟。Git 不保存普通文件的只读位，新检出环境需要恢复两份冻结文件的 0444 权限。

## 共同成长环境

新建身体时从包内 `seed/` 复制 JS 和 JSON 到 `data/`，重连已有身体不会覆盖心智演化过的文件。用 `--evolve` 启用本地信号消化、后台工具和调度。双仓请同时切换到 `feat/living-paper-studio`，首次体验使用新建目录。宿主只读权限为 0600 的配对文件。

```sh
export SHENGSHENG_MODEL=主模型名 SHENGSHENG_LISTENER_MODEL=快模型名
# SHENGSHENG_API_KEY 由密钥管理器提供，可另设 SHENGSHENG_BASE_URL
mkdir -p .telemetry/studio
python3 -m shengsheng --body .telemetry/studio/body init
python3 -m shengsheng --body .telemetry/studio/body --model openai --evolve desk --link "$PWD/desk.link"
```

另一个终端从同一仓库目录启动相邻的 Freestyle。请在该终端也配置模型和凭据。工坊优先读取 `STUDIO_MODEL`、`STUDIO_API_KEY` 与 `STUDIO_BASE_URL`，缺省时逐项沿用 `SHENGSHENG_*` 配置。工坊需要 Python Playwright 和 Chromium，可通过 `STUDIO_CHROMIUM` 指定本机浏览器。不要将密钥或配对文件提交到版本库。

```sh
python3 -m pip install -r evals/requirements.txt
python3 -m playwright install chromium
BECOMING_DESK=1 BECOMING_LINK_FILE="$PWD/desk.link" python3 ../freestyle/work/pangye-server.py \
  --dev-work ../freestyle/work --data-dir "$PWD/.telemetry/studio/paper" --host 127.0.0.1 --port 39765 --no-open-browser
```

启动后访问 [本机纸面](http://127.0.0.1:39765/pangye.html)。可以让生生做一件有角色的互动作品，在初稿出现时拖动角色或拨动滑杆，待成品出现后直接追问刚才的动作。重启时复用同一组 `body` 和 `paper` 目录，跳过 `init`。

- 默认项目在上下文面板中明确开启共享后，`signal.component[]` 才接受交互窗口。停采 component 后两类读数均关闭。`signal.stage` 只进本地门控，入队时只保留摘要哈希。请求格式分别见 `reading.schema.json` 和 `stage.schema.json`。
- `data/on_signal.js` 写焦点、冷却窗口和前台行号指针。普通操作不计模型调用。后台按项目读取 `data/assemble.js` 声明的文件快照和成本摘要，使用 `adjust_channel` 修改字符预算。撤销可用 `targetId` 指定日志版本号。
- `stage_work` 默认静默投递，`evolve_resident` 复用锚点并追加版本。作品通过 `LightnessStage.emit` 和 `LightnessStage.touchObject` 报告操作。收藏传 `enabled` 与包含 `stageId/object_id/name/kind` 的 `object`，内核从作品登记表解析引用。对已登记的对象，`control` 的 `pin` 和 `unpin` 分别固定和释放纸边位置，与收藏状态独立。
- 默认直连已检查的资料站点地址。仅在部署者信任网络代理及其 DNS 策略时设置 `SHENGSHENG_WORLD_PROXY`，通过该代理请求允许的 HTTPS 域名。

## 两套评测

```sh
uv pip install -r evals/requirements.txt
python3 evals/mem_health.py --check-data
python3 evals/mem_health.py
python3 -m playwright install chromium
python3 evals/habitat_e2e.py --scripted --run-dir ".telemetry/smoke-$(date +%s)"
python3 evals/habitat_e2e.py --run-dir ".telemetry/live-$(date +%s)"
```

记忆评测使用公开 LongMemEval-S cleaned 的知识更新与未知拒答样本。知识更新的裁判分别检查最新答案、过时信息和无依据的断言。格式无效会重试一次，仍然无法判定则报告失败。答题与裁判的输入量分开记录。可加 `--limit-per-split 1` 检查每个子集的首题。

配对评测默认使用同级目录的 Freestyle，可用 `--freestyle` 指定路径。两种模式都由 Chromium 操作实际纸面，经过 HTTP、Desk、QuickJS 和审计回放。每次完整验收使用新目录，35 个以上交互窗口共用同一身体。目录下的 `paired.log` 记录逐步断言，冒烟和在线验收分别生成 `smoke.json` 与 `gates.json`。仅检查连通性的 `--probe` 不计入验收。

- `--scripted` 用两个确定性模型验证协议路径，无需模型凭据。需要 OpenSSL、o200k_base 分词缓存，以及可解析两个资料域名的 DNS。内核执行正常的白名单和地址校验，测试传输层把两个指定的文档请求路由到回环 HTTPS 服务，材料是标有 Local fixture 的测试文本。`browser-ready` 同步浏览器就绪状态，`world.jsonl` 记录实际 GET 的时间区间。此模式不衡量在线模型推理质量或公网资料抓取能力。
- 默认模式使用配置的真实模型，按实际生成的工具调用和作品验收。不要把两种模式的成绩合并。

旧题库静态校验器及其输入归档于 `scripts/legacy_cases/`。

## 纸面生长与恢复

新 body 在初始化时安装 seed。已有 body 会继续运行自身保存的规则，升级程序不会重写用户的演化记录。可把同一 body 的当前版本、账本和作品目录一起备份，再使用新建的隔离 body 验收。

- 连续手势仍走原有采样窗。离散操作走 Desk 的 `signal.reading`，包含 `source`、`kind`、`target_id`、毫秒时间 `ts` 和结构化 `payload`。组件停采对两条路径均生效。针对此操作的问答从最近一次实际变更读取参数名与前后值。
- 心智用 `stage_work` 和 `evolve_resident` 提交立意、场景、对象及状态。草图随工单下发，工坊经独立的 `jobs` 通道领取任务。宿主先返回可互动的角色初稿，再由模型编排并复核完整场景。Chromium 预检通过后才允许成品上桌。工坊用 `seal` 交回内容及 SHA-256，重试同一封存不会重复发布。停止、解除固定或新工单替换后，迟到的旧工单不会生效。
- 同一作品按 `revision` 原位推进。版本和收据保存在 `data/works/` 和 `calls/requests/`，可从 `blobs/` 恢复当时的精确字节。项目内同一角色的动作、坐标、记忆与谱系保存在 `data/souls/<project>/<entity_id>.json`，新身体优先继承用户操作。旧收藏仍指向收藏时的版本。
- 写入时先提交 `desk/commit.json`，随后生成工作文件和 outbox。服务重启时补完未完成的本地写入。仅恢复明确标为 safe 的待完成 HTTPS 文档抓取，重复启动会跳过已完成任务。离线 replay 全程不访问模型或资料站。
- 纸边和收藏分别持有引用。只有两者都解除，相关舞台才会回到普通的注意力衰减。普通事件保留在账本，窗口触发重试时可重新聚焦。作品 A 的可收藏对象由真实点击写入收藏。新作品读取相同的 object_id 和来源指针。

## 信号演化

对于新信号，QuickJS 限频呈现摘要，每累计三次生成一份字段建议。规则以数据表示，不执行信号中携带的代码。停服后执行下列命令对完整轨迹配对诊断。第二条命令需要浏览器环境，使用离线回放和真实 UI 复测，期间不调用模型。需要保留与 body 同级的 paper/local-workspace.json，原始工作区标识不匹配时停止对照。它为基线和候选各创建一个独立的 body 和纸面副本，各自回放与启动双仓服务，用原始 UI 探针复测。

```sh
PYTHONPATH=. python scripts/evolve_signals.py "$BODY" --project proj-default
PYTHONPATH=. python scripts/evolve_signals.py "$BODY" --project proj-default --contrast
```

审计目录在 `desk/evolution/<project-hash>/`，包含只读 start、candidate、按内容哈希封存的 selected、trials.jsonl 和 lineage.csv。没有足够的对照、针脚和收藏证据，或调用回放、精简前后结果及界面复测有回退时，当前选择保持不变。连续两次没有增益时返回 change_structure。现有工具仅演化信号投影规则，不能发布新的任意组件代码。

三次连续调参、拖动、独立双锁和角色动画现在合并到同一条配对验收路径。旧的 `habitat_gestures.py` 依赖固定作品标识，只适用于旧版样本。验收结束后可执行 `python3 -m shengsheng --body "$RUN/body" replay` 复查账本。

所用的兼容网关支持省略工具调用后的中间推理。设置 `SHENGSHENG_COMPACT_TOOLS=1` 可让 Pydantic AI 在后续请求只保留公开消息、工具调用与结果。若供应商要求传回推理字段，保留默认设置。压缩率仍按供应商回报的全部请求输入计算。
