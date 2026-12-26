# 陈隅读两份材料

本例用两个可被推翻的解释理解反复查看材料的动作。读者可能在核对，也可能需要帮助。两种解释和预期由项目脚本预置，后续行为会受明确纠正影响。这个例子没有验证模型能自己发现新感官，或验证读者实际学会了什么。

## 在仓库根目录使用

```python
from examples.chenyu import perception as p
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.desk import Desk

k = Kernel("./reading-body", EchoModel(), evolve=True)
k.init()                     # 仅新目录
p.install(k, retract=True)
desk = Desk(k)
```

`install` 会拒绝覆盖不同的门控或策略。已有 body 重启时用原目录和 `evolve=True` 构造内核即可。重复安装相同版本会保留状态和全局否决。冻结对照请用单独的目录和 `learn=False`。冻结组照常记录历史，决策不采用历史纠正，闲时也不自动停用通道。

前端通过 Desk 发送授权信号，由内核调度 `tick()`。Echo 只能验证唤醒。要投递界面动作，主模型在自己的 `complete()` 回调里调用 `p.decide(k, project)`，已持有 Desk 锁时不要调用。只有返回 `action == "compare"` 时，才按本项目已有的界面工具发出一项可收起的对照。用项目和 `id` 做去重键。撤回时要核对已显示的组件 ID。`retract=True` 允许收到匹配的 `checking` 或 `undo` 后额外唤醒一次，`decide` 返回 `quiet`，原提议可从 `p.inspect(k, project)["history"][-1]["action"]` 查到。默认不为撤回唤醒。

原生工具也可在收过有效窗口后把 `p.job(project)` 展开为 `body_run_process` 的参数，再用 `body_read` 读其 `output_path`。这条低层路径只生成提议。Python 回调还会登记读取、写入预期收据、安排周期复盘。两条路径对每个机会共用同一编号，重复执行只会得到安静的决策。生成提议不保证前端已呈现，桌面投递及实际收起由外层联调验证。

## 输入和判断

- 已开启共享的默认项目可用 `component[].kind == "stage"`。按 `stageId, revision, scene` 区分情境。`interact` 的 `target` 用 `source_a`、`source_b`、`help`、`checking`、`continue`、`undo` 或 `keep`。也接受独立的 `hesitation`、`retry_loop` 和 `complete` 事件。混有多个场景的窗口跳过。
- 允许采集的项目可用本地 `stage` 摘要，无需共享。情境由 `id, hash` 确定。只认 `objects[].triggers > 0` 的对象 ID，忽略名称、停留时长、总点击量及同窗顺序。无触发的悬停窗口不会初始化项目文件。
- 所有窗口都用递增的 `at`。同情境重复或过期的窗口会被跳过。一个项目只跟踪当前一轮阅读。情境变化或相邻窗口超过 120 秒时，未决结果记为 `unobserved`。已经明确的纠正仍按情境保存。

首次查看材料时，脚本先写入 `forecast.json`。核对假设预期自然继续、完成或明确说明正在核对。受阻假设预期反复操作、重试或求助。单窗内多次点击至多算一次双材料观察，两个相邻的单材料窗口从一份切到另一份也记一次。默认累计三次，或已经出现过两份材料且后续出现重试，才允许尝试一次对照。单独停顿不会唤醒。同窗中明确结束优先于推断。直接求助可绕过历史抑制，若没有事前窗口则不补造预测。

例如在同一情境连续三窗都看两份材料，系统会试探性提议对照。若下一窗点击 `checking`，历史保留此前预期、提议和被纠正的记录。下次相同的三窗保持安静，换情境可再次试探。`undo` 也抑制同情境主动打扰，但不证明用户在核对。对明确求助的 `keep` 不抵消旧纠正。

## 查证和恢复

`p.inspect(k, project)` 返回 `prediction`、`evidence`、`pending`、`history`、`calibration`、`channels` 等字段，检查本身不计采纳。每个项目的状态和脚本位于 `data/perception/p-<project>/`。策略参数位于 `data/perception/policy.json`。当前状态保留最近 64 个结案，过程制品和主模型调用可由内核回放。

首次调用 `decide` 后，内核每 600 秒在空闲 tick 运行一次纯 JS 复盘。也可调用 `p.review(k, project)` 立即复盘。只有主回调实际读过的提议才进入效果统计。两个明确否定且没有保留时，暂停该项目的重复切换通道。单凭零读取、继续阅读或缺失反应都不足以暂停。求助通道独立保留。`p.restore(k, project)` 从新的观察周期恢复重复切换通道，保留同情境的用户纠正，不会解除全局否决。

在仓库根目录运行 `python -m unittest -v examples.chenyu.perception.test_perception`。测试用合成输入、真实 Desk、QuickJS 和确定性本地主回调，逐例检查离线回放。高负载下 QuickJS 仍受内核 50 毫秒硬时限约束。超时的窗口不能计作选择沉默，检查 `sys/pain.jsonl`。纸面窗口由前端按响应状态重交。Python 回调仅对尚未产出制品的纯 JS 派生进程超时重试一次，事件链会记录 `perception_retry`，原失败保留在账本。
