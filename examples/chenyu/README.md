# 陈隅在书案上写危机稿

陈隅在查旧档。他收到一笔稿费，想知道手里有存款，能否给排版师结清工钱。读者反复看两份法令时，系统能否等一等，必要时给出对照，受到纠正后改变下一次行为？同一作者能否把反例写进文章，再把查证方法带到另一笔账？

先读[定稿《阿根廷，第 251 美元怎么付？》](creator/final.md)和[第二篇《同一天，阿根廷的一美元有几个价？》](creator/transfer.md)。两篇都从今天查档的视角出发，人物和账目是假设。[原始材料与摘记](creator/sources.json)保留法令版本、条次和官方链接。

## 从零复跑

内核以 `601f23c` 为基线，Freestyle 以 `f7380e6` 为基线。两个仓库都需要本次改动。以下在内核源码根目录执行，默认前端位于相邻的 `../freestyle`。示例保留在源码树中，单独安装 wheel 不包含示例。使用 Python 3.12 和 Chromium 验收。

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install . playwright
python -m playwright install chromium
python -m examples.chenyu.run --output /tmp/chenyu-first --writer archive
python -m shengsheng --body /tmp/chenyu-first/body --model echo replay
python -m examples.chenyu.evaluation.run > /tmp/chenyu-pairs.json
python -m examples.chenyu.reader /tmp/chenyu.html
```

已有系统 Chromium 时可跳过浏览器下载，必要时指定 `CHROMIUM_PATH`。首次运行 tiktoken 需要联网取得 `o200k_base` 或使用已有的 `TIKTOKEN_CACHE_DIR`。可用 `--freestyle /path/to/freestyle` 指定前端仓库。每轮选一个不存在的输出目录。程序启动本地回环地址的真实网关、Desk 和 Chromium，临时配对文件及前端工作区在退出时清理。输出目录保留新 body、请求、正文、截图、交互和回放结果。不会使用日常工作区。

## 读者看到什么

1. 前台仅获简报、一行授权资料和一次阅读请求，向后台传递请求。后台以工具动作把初稿放上书案。后续不再发聊天消息。
2. Playwright 操作真实 iframe。首次看材料先写下核对与受阻两种解释。反复切换后弹出可收起的法令对照。收藏的档案能回指规格及调查历史。点击“我在核对”撤下对照。
3. 刷新后相同的阅读行为不再唤起主模型。主动求助时对照重新出现，点击“保留对照”与本次提议编号绑定。单凭停留或继续阅读不能算采纳。
4. 调查记录、模拟结果、独立审稿意见经显式指针送入作者的局部世界。陈隅修稿，另写一篇，再根据匹配该版本的复审意见校正原稿。后台用原舞台的版本哈希更新书案，逐段核对全文。两篇都能从同一 body 回放，书案上只替换第一篇。
5. `result.json` 中的 `displayed` 指明实际展示的稿件，`actions` 记录工具，`outcomes` 记录提议去向，`sandbox_failures` 单列脚本失败。`replay` 核对调用和事件链。局部进程的制品另逐字节核对，计数与主回合分开。

[离线试读页生成器](reader.py)嵌入同一份观察和决策脚本。单次点按算一个窗口，交替点开两份材料四次即可试出对照。选“我在核对”后重复，再点“请帮我对照”。试读状态只保存在当前页，刷新清空，不连接内核或采集答题数据。

## 谁在写，谁在判断

- `archive` 用已归档的正文，重跑浏览器、信号处理、进程、投递和回放，无需模型密钥。
- `exchange` 把局部世界消息写到输出目录的 `article.request.json` 和 `transfer.request.json`。独立作者读完各次请求后以临时文件原子改名交回对应的 `article.reply.md`、`transfer.reply.md`。每次最多等待 30 分钟。仅当修订稿与[第二轮盲审](evaluation/second_reviews.json)中的 SHA-256 相符，才会请求 `final.reply.md`。其他新稿直接展示其修订版，不套用旧复审意见。初稿固定为第一轮所审的存档。
- `openai` 可用 `SHENGSHENG_API_KEY`、`SHENGSHENG_MODEL` 和可选的 `SHENGSHENG_BASE_URL` 发送相同局部材料给自选兼容服务。该模式会外发请求，本次未使用。只切换写作，书案调度和感知策略仍是确定性程序。

两位作者、最初两轮审稿及后续定稿复核的每轮四席，均由独立 Codex 会话担任。第一轮主笔现场接收修订和迁移请求。第二轮复核时仅在两份旧请求逐字节一致后回送已有答稿，再由同一位陈隅接收新的复核请求。内核没有外部会话的计费收据。适配器的零 token 字段无法代表写作总成本。没有运行外部 social-operation 仓库或发布内容。

## 证据与反例

[初稿](creator/draft.md)、[对照稿](evaluation/control.md)使用[同一约稿](creator/brief.md)。[第一轮](evaluation/reviews.json)四席都选了对照稿。[修订稿](creator/article.md)再与原对照稿盲评，新四席中三席仍选对照。两次改动可从[调查记录](creator/history.jsonl)和[主笔取舍](creator/journal.jsonl)追溯。作者写第二篇时已见[检验预期](creator/expectations.json)，后续[定稿盲评](../../research/chenyu.md)中两席选陈隅，两席选对照。

[成对评测](evaluation/README.md)把同一批 12 案、每组 41 窗送入两个独立 body。采用历史纠正后，应安静时打扰从 4/8 降为 2/8，纠正后重犯从 2/2 降为 0/2，明确求助都答了 2/2。该帮却沉默从 0/4 升为 1/4。检查 `changed-need`，当需求改变而动作相同时，旧纠正会压住帮助。只用固定案例与模拟点击，无法证明真人理解改善或作者质量提高。

[感知程序](perception/README.md)给出策略、停用和恢复办法。内核保留 50 毫秒沙箱限制。负载高时可发生超时，处理失败的纸面窗口返回 503，页面可重交。严格成对评测遇到故障会报错，整对重跑，不用缺失窗口计沉默。

```sh
python -m unittest
python -m unittest examples.chenyu.perception.test_perception
PYTHONPATH=. python scripts/check_growth.py
```

最后一条沿用仓库的冻结文件检查，在新检出目录需要先将 `shengsheng/contracts.py` 和 `metrics/spec.json` 的权限设为 0444。
