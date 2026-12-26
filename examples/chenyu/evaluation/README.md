# 陈隅阅读探针的成对复测

从仓库根目录，在装好项目依赖且已缓存 tiktoken 的 `o200k_base` 编码表的环境中执行。

```bash
python -m examples.chenyu.evaluation.run > /tmp/chenyu-eval.json
```

运行器校验 [cases.json](cases.json) 的 SHA-256，按冻结顺序向两个独立临时 body 各发送 12 案、41 个窗口。两组都开 `Kernel(evolve=True)` 和 `retract=True`，共用内核默认预算、模拟时钟与模型实现。唯一实验变量是安装时的 `learn`。同组内保留状态，遇到 `restart` 就在原目录上重建 Kernel、Desk 和模型。完成回放后清理临时目录，JSON 保留各窗输入、调用、提议 ID 和后续结果。

每窗只发一条 `Desk.signal`，时间推进一秒，再调用一次 `tick()`。模拟模型只在内核唤醒时调用 `perception.decide()`。投喂给执行器的序列只有场景、重启标记和窗口，没有案例名和期望值。跑完一组才对照标签评分。模型错误、预算熔断、账本中的失败记录或回放失败都会使本次运行报错。机器繁忙引发沙箱超时时，应在空闲时重跑整对，保留内核原有的时间和预算限制。

## 如何读报告

| 字段 | 统计口径 |
| --- | --- |
| `arms.*.behavior.interruptions` | 应安静却出现过 `compare` 的案例，每案至多计一次 |
| `correction_trials`、`repeated_errors` | 同一场景此前出现与提议绑定的 `undo` 或 `checking`，后续仍应安静的案例，及其中又提议的案例 |
| `explicit_help`、`help_answered` | 出现 `help` 的案例，及在求助当窗发出提议的案例 |
| `missed` | 需要比较却没在结尾反馈前发出提议的案例 |
| `keep`、`undo`、`outcomes` | 仅采信同案先前提议 ID 与后续历史记录匹配的首次去向。单列 `checking`，不并入撤销 |
| `unmatched_buttons` | 脚本里出现了保留或撤销，但当时没有对应的提议去向 |
| `cases[].windows[].action` | `null` 表示没有回调，`quiet` 表示唤醒后不提议，`compare` 表示提议 |

`costs.behavior` 只含信号、调度和决策的账单。读、写和追加按操作分别计次数和字节。输入 token 用内核的 `count_prompt` 估算，输出按动作文本分词。`model` 是本地回调次数，无供应商调用或付费。初始化、重启、观察读数和 `replay_all` 分栏列出。回放核验调用与事件链，不能证明用户看到了提议。

这些脚本只检验行为。保留和撤销来自模拟点击，不能据此推断作品质量或真实接受率。真人复述、迁移和保留都在 `human` 中留空。复核时尤其要对照 `restart-cash` 和 `changed-need`，同样的前几窗可以对应不同需求。
