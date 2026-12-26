# 生生信息传递实验

先看[这轮实测](results.md)、[冻结口径](protocol.md)和[陈隅三项评测](chenyu.md)。这里把检索、有效依据到达、动作选择、读者理解分开。一次选择不等同于执行外部任务。研究工具和额外依赖均在内核包之外。

## 先试一个问题

在内核源码根目录，使用项目现有 Python 环境。下面三条命令不发网络请求。

```sh
python -m examples.layers examples/layers/reading.jsonl '核对法令时要不要显示对照？' --scope 陈隅
python -m examples.layers examples/layers/reading.jsonl '这次呢？' --scope 陈隅 --key 对照偏好
python -m examples.layers examples/layers/reading.jsonl '查历史' --scope 陈隅 --ref P02
```

- 先限定授权范围。只读该范围的原始记录，一条占一个物理行，版本和来源随行保存。输入方负责给出可信的对象键、范围和版本，不能靠编号推断用户此刻的意图。
- 对相同范围和键，最新版本用于决策，旧版仍可按引用展开。有明确键时直接查表，其余问题按词项排序。示例命令会把同一键的并列最高版本一起显示。超过预算会报告冲突无法完整送达。无匹配时返回空列表。
- 附加 `--ask 新目录` 才会发送授权行和问题到内核的 OpenAI 兼容模型，使用项目已有的 `SHENGSHENG_MODEL` 等配置。每个委托使用新的独立 body，复用 Desk 的行指针和回放。此处的“分层”没有引入新的常驻 agent，也没有替换用户正在运行的前台。主试验不用该命令的显式键捷径。

## 复现实验 1

命令均从源码根目录运行。参考环境为 Linux x86-64、Python 3.12 和 Node 24。初次准备从 PyPI、npm 和 GitHub 下载公开依赖、数据与模型。推理本身只走本机。请保留原始输出目录，新实验用新目录。包内不再分发数据集或权重。

```sh
D="$PWD/.telemetry/bench-1"
mkdir -p "$D/pi" "$D/llama"
python3.12 -m venv "$D/venv"
. "$D/venv/bin/activate"
python -m pip install -r research/requirements.lock
cp research/pi/package*.json research/pi.mjs "$D/pi/"
(cd "$D/pi" && npm ci --ignore-scripts --no-audit --no-fund)
python -m research.prepare "$D" --model --tokenizer
curl -fsSL https://github.com/ggml-org/llama.cpp/releases/download/b13718/llama-b13718-bin-ubuntu-x64.tar.gz -o "$D/llama.tar.gz"
echo "0aeb71e7a2227da4e52ce64b9af50a5eb7d232730f846cd3d586392cbd50e0ff  $D/llama.tar.gz" | sha256sum -c - && tar xzf "$D/llama.tar.gz" --strip-components=1 -C "$D/llama"
sh research/serve.sh "$D"
```

另一终端运行下面的命令。若要先看检索实验，可在推理前运行 memory、depth 和 ablate。主推理串行 528 次，额外两项对照各新调用 64 次。首轮 Pi 适配器的输出上限被 SDK 减为 1，故另有 148 次修正预算后的单独复跑。中断后在相同目录重启会从已写完的行继续。禁止手改记录或混用模型。若最后一行截断需保留原件，按日志排查后重新开一轮。

```sh
D="$PWD/.telemetry/bench-1"
. "$D/venv/bin/activate"
export TIKTOKEN_CACHE_DIR="$D/tokens" PYTHONHASHSEED=0 OPENBLAS_NUM_THREADS=1
export LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false
python -m unittest research.checks
python -m research.run "$D/public" "$D/pi/pi.mjs" "$D/study"
python -m research.memory "$D/public" "$D/study"
python -m research.depth "$D/public" "$D/study"
python -m research.ablate "$D/study/ablation.json"
python -m research.score "$D/public" "$D/pi/pi.mjs" "$D/study"
python -m research.balanced "$D/public" "$D/pi/pi.mjs" "$D/study"
python -m research.lookup "$D/public" "$D/pi/pi.mjs" "$D/study"
python -m research.audit "$D/public" "$D/study"
python -m research.direct "$D/study"
python -m research.repair "$D/public" "$D/pi/pi.mjs" "$D/study"
python -m research.diagnosis "$D/public" "$D/study"
python -m research.report "$D/study" "$D/output"
```

`score` 核对样本、代码摘要、响应次序、成本、授权指针和回放收据。临时 body 在逐案验完后清除，留存收据与 IDs，复跑可生成新 body。`audit` 另核对 LoCoMo 的证据 ID 与排除项。`report` 生成独立 HTML 与 CSV。`balanced` 是候选数量复核，替换正例来源，同时沿用 16 道原负例。`lookup` 是强结构对照。两者均在主实验启动后新增，不改变冻结分数。合成样本由同一作者设计并检查，无保密性，不能视为独立认证。

首轮归档适配器仍为 `pi.mjs`。在 Pi 1.12.0 的 `simple-options.js` 中，`streamSimple` 为上下文预留 4,096 个 token。本机每槽上下文也是 4,096，实际最多只生成 1 个 token。`repair` 从已核对的适配器生成 `pi-controlled.mjs`，改走同包的 `stream`，发出前断言上限，按原顺序复跑 Pi 的 132 道主任务和 16 道追加正例。`diagnosis` 要求输入摘要、记录 ID 和提示 token 数一致，报告修正后的严格分及额外选项诊断。只有答复开头出现一个明确选项才计入后者，允许 Markdown 加粗与附带文字，缺失、截断或多选判错。该项在看过失败样本后加入，不能作为预设目标的验收分。

## 用另一底模检验结论

将另一款模型以本地 OpenAI Chat Completions 服务启动，并以 `/v1/models` 中的真实标识运行。支持按各自前台适配器使用同一底模。服务应支持温度 0、流式输出和用量报告，并能容纳输入与输出。思考开关、权重校验值和启动参数须随运行保存。为避免把一种模型的格式习惯误当作架构收益，主表保留严格判分，另列允许选项后附文字的分数。若希望只改变底模，保持 `--cap 5`，若要考察更充足的推理预算，另开目录且让各方使用同一上限。

```sh
python -m research.replicate "$D/public" "$D/pi/pi.mjs" "$D/study" "$D/replica" --port 18091 --model "$MODEL_ID" --cap 128 --check-only
python -m research.replicate "$D/public" "$D/pi/pi.mjs" "$D/study" "$D/replica" --port 18091 --model "$MODEL_ID" --cap 128
```

预检只读取服务模型清单和任务摘要。实跑后独立写入 `replication.json`、`lock.json`、`results.json`、`lookup.json` 和 `balanced.json`。非生成式检索记录沿用首轮，不增加样本。更换底模后的结果不能直接称为同底模架构收益。此入口未用于生成本次强模型成绩。

### 接入另一个独立产品

```sh
python -m research.exchange "$D/public" "$D/blind.jsonl"
python -m research.exchange "$D/public" "$D/responses.jsonl" --compare-against "$D/study"
```

导出文件只含任务输入、预算和不可读的 ID。没有答案、案例类别、有效依据标签或任何个人文件。对方读输入，独立决定哪些记录进入模型。每题一条 JSON，保留原始回复，`id` 原样返回。每行需要 `id, agent, model, refs, text, input_tokens, output_tokens`。`refs` 是实际展示的记录 ID 列表，无记录时为空。只接受完整且不重复的同一配置、最多 3 条合法引用、输入 1–4096 和输出 0–5 token。对方的用量和引用为自报，正式对赛还需核验调用收据、工具权限、版本和预算。该工具不会自行向外发送数据。

## 陈隅复核

```sh
python -m examples.chenyu.evaluation.run > "$D/interaction.json"
python -m research.reading prepare "$D/blind-read"
# 四个评审各自只收一份 packet-N.json，独立写 review-N.json。
# 每份评审含“选择”（甲、乙或平）、“甲”、“乙”、“检验”、“理由”五个字段。
python -m research.reading score "$D/blind-read"
python -m research.reader --render "$D/匿名试读.html"
# 仅在取得参与者自愿提交的 JSON 后汇总。
python -m research.reader --score "$D"/returned/reading-*.json
```

留档的匿名审稿包放在交付目录的“陈隅盲评”中，可直接传给 `research.reading score`。试读答卷不含姓名，汇总器校验版本、题数、选项、随机编号和原文哈希，拒绝重复文件。代码测试用答卷没有计入。

## 版本与局限

[Qwen3-0.6B](https://huggingface.co/Qwen/Qwen3-0.6B) 的 GGUF 经 npm 数据分片拼合，最终 SHA-256 必须为 `ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a`。[llama.cpp b13718](https://github.com/ggml-org/llama.cpp/releases/tag/b13718) 在 CPU 上运行。保留 Python 与 npm 锁文件。[LangChain](https://docs.langchain.com/oss/python/langchain/agents) 用 BM25，[OpenAI Agents SDK](https://openai.github.io/openai-agents-python/models/) 取最近记录，[Pi Agent Core](https://github.com/earendil-works/pi/tree/main/packages/agent) 用 Jaccard。三种策略均为本实验设定，框架没有替这些配置背书。

主试验启动时未固定 Python 哈希种子。极接近的浮点词项得分可能改变并列顺序。逐题保留本轮原始引用，扩展时保留原先前五条。消融复测和本说明的新运行固定种子为 0。初轮调整过 CPU 线程设置，在第 41、76、102 条响应之后切换，沿用已收集的完整前缀，不重选答案。后续使用 `-t 1 -tb 2`。不同 SDK 对结束标记的计数、模型服务缓存及主机负载可能不同，不用耗时或相差一个 token 的数字排名。
