# shengsheng-kernel

生生内核：文件即状态的自反式 agent harness。Freestyle 是环境，这里是心智的身体。

只依赖 Python 3.10+ 标准库。

## 现在有什么（P0）

- **身体**：一个目录保存全部状态。每次读、写、模型调用都记入成本账本 `ledger/costs.jsonl`。
- **经历**：`log/events.jsonl`，只追加，哈希链可校验。
- **上下文组装规则**：`rules/versions/<版本>/assembly.json`（机制）和 `params.json`（数值）分开存放。版本不可改写，改规则就是提交新版本。
- **唤醒**：`wake/triggers.json` 定义收件箱、定时、文件变动三种触发。`tick` 在命中唤醒条件后才调用模型；文件变动可以只打脏位不唤醒。
- **护栏**：`meta/guard.json` 对心智只读。预算熔断在滚动窗口内超限即停止模型调用；新规则在试用期内若组装失败，自动回滚到上一版本。
- **重放**：每次模型调用在 `calls/<编号>.json` 记下规则版本、日志与账本位置、读过的每个文件的内容哈希。`replay` 只凭这些文件重建上下文，并与当时发送的哈希比对。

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

第一次连接会绑定本机工作区，每个工作区使用独立 body。控制面板的采集开关作用于整个心智，历史与回合清单按项目隔离。关闭采集影响之后的输入，已有记录保留供重放。开启共享时仅接收默认项目的组件读数。配对模式按请求唤醒，定时与文件轮询由独立的 run 模式负责。

在 Freestyle 发一条消息，打开上下文面板查看调用编号、各通道入选条数和字符数。停止 desk 后可执行 `python3 -m shengsheng replay 000001` 查看对应的上下文。Echo 只返回内容摘要。生成交互组件需要支持工具调用的模型，启用远程模型时会向该服务发送组装后的内容和工具定义。每轮完成后一次性返回正文与工具请求。

## 测试

```sh
python3 -m unittest discover -s tests -t .
```

## 还没有的

- 心智还不能自己调用改规则、改触发器的接口（P2）。
- 没有做梦、子代理、采集程序。
- 单进程使用，没有文件锁。
- OpenAI 兼容接口已用本机 Qwen 验证。
