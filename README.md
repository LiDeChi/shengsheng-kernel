# shengsheng-kernel

生生内核：文件即状态的自反式 agent harness。Freestyle 是环境，这里是心智的身体。

只依赖 Python 3.10+ 标准库。

## 现在有什么（P0）

- **身体**：一个目录保存全部状态。每次读、写、模型调用都记入成本账本 `ledger/costs.jsonl`。
- **经历**：`log/events.jsonl`，只追加，哈希链可校验。
- **上下文组装规则**：`rules/versions/<版本>/assembly.json`（机制）和 `params.json`（数值）分开存放。版本不可改写，改规则就是提交新版本。
- **唤醒**：`wake/triggers.json` 定义收件箱、定时、文件变动三种触发。`tick` 不调用模型；文件变动可以只打脏位不唤醒。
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

## 测试

```sh
python3 -m unittest discover -s tests -t .
```

## 还没有的

- 心智还不能自己调用改规则、改触发器的接口（P2）。
- 没有做梦、子代理、采集程序。
- 单进程使用，没有文件锁。
- OpenAI 兼容后端尚未对真实接口验证。
