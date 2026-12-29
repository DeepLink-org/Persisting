# Worker 离线模型诊断

入口：`scripts/run_offline_diagnosis.py`。复用 trajectory_audit 的
PiAuditSupervisor、AuditToolService、入库、证据校验、报告编译和导出。
新增离线子类限制允许的工具；ReplayRegistry 为空，服务端也拒绝重放请求。
不修改原始轨迹、离线接入运行或第三方组件。

需要用户指定的 OpenAI-compatible 模型接口（支持流式 tool calling）。
密钥通过环境变量传入，配置文件只记录变量名。

```bash
cd /mnt/shared-storage-gpfs2/persisting/zsq/traj-replay
# 通过已有私有配置设置 AUDIT_MODEL_API_KEY；不要把密钥写进命令历史。
python3 -B scripts/run_offline_diagnosis.py \
  attachments/claude-code-2610180120-liudongrui-0914/incomplete__3ebb4737-d0be-474d-85fd-93da8264761f.json \
  --output-dir runs/incomplete-3ebb4737-diagnosis \
  --pi-bin .runtime/node_modules/.bin/pi \
  --base-url '<MODEL_BASE_URL>' --model '<MODEL_ID>'
```

使用项目独立 Node/Pi 运行时。不会更改系统 Node。
模型按窗口读取规范化轨迹，系统提示词和工具定义不重复发送；动作和观察保留。
证据引用必须是对应步骤中的真实原文；候选位置必须引用已有 boundary_id。
位置字段含 `tested: false`，不得当作已验证恢复点。

产物在独立运行目录中：

- `diagnosis.json`：模型假设、候选位置、源数据状态、最终诊断报告。
- `exports/hypotheses.jsonl`：通过服务校验的假设。
- `exports/audit_reports.jsonl`：audit 原有报告编译器输出。
- `pi_sessions/`：审计模型会话；`audit_state.sqlite`：可恢复状态。

该 incomplete 样本没有有效最终 verifier 基线，原有报告编译器会要求
`causal_status=infra_censored`。此标签表示缺少可作因果判断的证据，
并不证明原任务发生了基础设施故障。`last_recoverable_boundary_id` 必须为空。
离线诊断中的“完成”仅指报告已提交，不代表源任务完成或恢复成功。

运行前契约检查：`python3 -B scripts/test_offline_diagnosis.py`。
检查包括禁止重放、拒绝捏造引用、拒绝不存在的边界、候选保持未测试状态。
