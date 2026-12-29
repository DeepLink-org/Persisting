# 实验协议 v1：评测与接口细则（冻结日期：2026-09-15）

协议标识 `trajectory-audit-protocol/v1`；报告 `audit-report/v2`。先固定定义与分析代码，再扩量。任何修改必须另起版本并记录原因；旧结果不得覆盖。以下是待检验命题，不预设实验结论。

**研究问题与输入。** 分析自然产生的失败轨迹，输入为任务描述、完整原始轨迹（含原始 step/agent 映射）、原始 outcome 与独立 verifier 证据、可选 replay 环境、boundary 清单。保留清单：每个 boundary 标明关联步骤、执行前/后位置、可回放性、环境/快照标识与 fidelity tier；不可回放时为空。边界是合法干预位置，不是失败责任标签。只有有效 verifier-negative 原始运行进入恢复/因果主分母；无效基线单列 `infra_censored`，成功原始运行仅作额外负对照；不伪装自然失败或替换抽样样本。

**固定输出。** 每份报告必须含 `failure_type, responsible_step_id, onset_step_id, manifestation_step_id, last_recoverable_boundary_id, causal_status, confidence, supporting_step_ids, supporting_experiment_ids, control_result, treatment_result, prefix_fidelity, verifier_evidence, uncertainty`。未知定位用 JSON null，支持证据用数组，control/treatment/fidelity 以 experiment ID 为键保存全部记录。`responsible_step_id` 是审计者判断有错的决策/行动；`onset` 是错误开始影响后续状态的最早步骤；`manifestation` 是失败实际表现的步骤，不能相互替代。责任步骤和来源 agent/raw_event_refs 一并导出；可保留静态定位判断，即使因果状态为 inconclusive/not_testable。`last_recoverable_boundary_id` 只表示**已测试边界中最晚出现有效 treatment 成功的位置**；不宣称是全局最后可恢复点。confidence 是审计者对定位判断的自报置信度，不是因果概率或统计显著性。failure_type 保留自由分类与 UNKNOWN，不作为 v1 主指标；各 benchmark 的封闭类别映射必须在独立开发集冻结。

| 固定状态 | 执行证据与含义 |
|---|---|
| confirmed_causal | 有效失败基线；同一任务、boundary、seed、trial、执行预算、运行配置与 verifier 的 neutral control 失败，active treatment 成功；双臂严格前缀复现；干预已传输并应用。是该干预/边界下的操作性因果证据，不自动证明文字根因或统计总体效应。 |
| supported_causal | 同上有效匹配结果与干预应用证据，但至少一臂不满足严格 fidelity；保留混杂风险，不进入主因果训练集。 |
| recoverable_not_causal | 有效失败基线及有效 active treatment 成功，但缺少有效匹配的失败 control 或应用证据；没有 control 的成功属于此类；control/treatment 均成功也属于此类。 |
| inconclusive | 双臂有效但均失败，或预算内没有取得足够证据；失败干预不能证明原步骤无因果作用。 |
| infra_censored | 原始 verifier 无效，或关键实验因超时、环境/执行错误、传输错误、无效 verifier 而缺失；不是任务失败。若另有完整有效配对，按完整配对定级，但保留所有删失记录和 uncertainty。 |
| not_testable | 无可执行实验条件且未获得执行证据；原始成功样本也使用此状态，并另记 operational status=not_failed。 |

预算耗尽是 operational status，**不是第七个 causal_status**。主机依据持久化记录确定状态；审计者不能自行升级或省略冲突实验。无效基线优先；完整严格配对 > 完整非严格配对 > 关键实验删失 > 无配对恢复 > inconclusive/not_testable。所有尝试必须报告；单 seed 配对只能支持实例级操作定义，不能代替重复随机试验。当前 Mini-SWE launcher 不回执模型 RNG seed；seed 仅是配对标识，结果 matching 与 uncertainty 必须注明，不能宣称随机性精确配对。

**科学接口。** 基线与 fresh verifier 使用同一有效性判定。`returncode=-1`、timeout、环境错误、completed=false、缺少测试清单/输出/任一目标测试状态均无效，`is_correct=null`。pytest 1 在测试结果完整时是有效失败，0 不自动代表正确。Agent 可见 FAIL_TO_PASS/PASS_TO_PASS 名称、实际测试状态、失败摘要、返回码、超时、verifier 工作区修改文件、patch apply 状态；不暴露参考解/参考补丁。旧产物未知字段保留 null；提交 patch 文件列表与实际修改文件分开。fidelity 保存 replayed_tool_calls、exact_observations、different_observations、strict_fidelity；tier 自报不能代替 exact 证据。干预四字段为 bool/null：requested=已提出，transported=数量/hash 接收回执匹配，applied=进入 continued transcript 的证据，effective=独立测量的行为遵循情况；未知为 null，verifier 成功不能代填 effective=true。

**三个主实验与预注册比较。** (1) 同一 held-out 自然失败集合、同一 auditor 模型/提示格式/任务与原始 verifier 信息，对比静态 full-trace judge、主动读取证据但无 replay、固定边界 matched replay、主动选择证据与 matched replay。统一 trace 截断规则；全量及共同可回放子集均报告。主定位指标为责任 agent accuracy、责任 step exact accuracy、joint accuracy，辅以 step 距离、预设 ±1 容差、coverage 和校准；null 在全量 accuracy 计错，单报非弃权准确率。Who&When 的预测必须经冻结 source-step 映射回其原始索引/agent，不能把 onset 或 replay boundary 当责任步，也不自行声称复现官方评分。(2) 固定相同 treatment 结果，比较只看 treatment 与加入 matched control，再消融 strict fidelity；报告 recovery rate、confirmed/supported 比例、双方成功/失败、删失率和 valid matched coverage。不得把删失视为失败；在全体与有效配对两个分母报告。干预策略/模型/预算/seed 列表在开发集冻结，测试集不能按成功结果调整重试数。(3) 使用同一 monitor/recovery 模型、训练配置与 held-out 任务，对比普通 LLM 标签、audit 未门控标签、audit+verifier 门控标签。主训练集仅保留有效失败基线、严格配对、干预应用证据；monitor 还需责任定位，policy 还需真实 continuation；recoverable_not_causal 不作因果标签。比较等样本量与全产量两种设置，报告有效样本数、标签噪声、monitor 精确率/召回率及定位、实际 recovery 成功率/回归率。monitor 输入仅用部署时可见前缀，禁止把最终 outcome/verifier 当特征；现有全轨迹 monitor 导出是标签中间数据，需按冻结窗口编译后训练。

**隔离、统计与成本。** 按原始 task/repository 分 train/dev/test，同一 task 的所有 attempts、replay、标签仅在一个 split；gold blame/答案只在评分端，verifier 测试反馈对各审计方法可见权限一致。固定来源 manifest+SHA、提交/模型版本、verifier revision、边界映射、提示与 seeds；新运行使用新输出目录，旧结果只读。报告 task 级配对差值与按 task 聚类 bootstrap 95% CI（10,000 次，seed=0）；样本量/功效、重复数与预算表须在首轮主实验前用独立 pilot 冻结，当前阶段不填造数字。成本按案例记录 auditor_turns、replay_jobs、verifier_calls、sandbox_seconds、wall_seconds；并行 sandbox 秒求和，wall 秒按真实耗时。现阶段 sandbox_seconds 是 adapter 执行墙钟上界，包含启动/排队，标记来源，不能冒称精确容器计费时长。GLM 0/missing usage 记 unreported，总 token=null，同时保留已报告下界；质量-成本曲线至少使用 replay jobs、auditor turns、verifier calls 与 wall 时间。
