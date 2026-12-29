# 轨迹审计运行观察台

只读网站，直接读取 `audit_state.sqlite`，默认选中创建时间最新的 run。
支持历史 run、任务筛选、原始轨迹步骤、回放轨迹、对照/处理组证据、验证日志、
假设版本、审计预算和事件记录。运行模式每 30 秒更新，隐藏标签页暂停刷新。

## 启动

在仓库根目录执行（Python >= 3.10，使用项目现有 Python 环境）：

```bash
python -m my_paper1_online_error_blocking.trajectory_audit.dashboard --port 8765
```

浏览器打开 <http://127.0.0.1:8765>。服务默认只监听本机，不需要 Node 或 npm。
安装项目后也可执行 `trajectory-audit-dashboard --port 8765`。

默认读取 `my_paper1_online_error_blocking/outputs/` 下一级目录里的数据库。
可指定其他结果目录或单独的 run；两个参数均可重复：

```bash
python -m my_paper1_online_error_blocking.trajectory_audit.dashboard \
  --root /path/to/outputs \
  --run-dir /path/to/another-run \
  --port 8765
```

在远程服务器启动时，可通过 SSH 转发到自己电脑：

```bash
ssh -N -L 8765:127.0.0.1:8765 user@server
```

`--host` 可以调整监听地址。这个本地观察台不提供身份认证；远程查看优先使用
SSH 转发。服务只提供固定静态资源和只读 API，不暴露数据库文件或任意文件路径。

## 离线网页

```bash
python -m my_paper1_online_error_blocking.trajectory_audit.dashboard \
  --export-html my_paper1_online_error_blocking/trajectory_audit/dashboard/dist/index.html
```

用浏览器直接打开生成的 HTML 即可。样式、脚本和全部轨迹证据均内嵌，不需要网络。
快照页面明确显示导出时间，不会自动同步。`--root` 直接指向某个 run，可只导出该 run。
生成目录已忽略，不把真实运行数据提交到源码仓库。

## 统计口径

| 页面指标 | 含义 |
| --- | --- |
| 审计完成 | `audit_cases.status == completed`，不等于任务验证通过 |
| 原始轨迹成功 | 项目 `baseline_evidence()` 判断原始验证有效且正确 |
| 回放验证通过 | 回放状态为 `completed`，且 `verification.valid` 与 `is_correct` 均为 true |
| 回放验证失败 | 回放状态为 `completed`，且有效验证明确为 false |
| 无有效结论 | censored、运行错误、取消、已完成但验证无效；不计为测试失败 |
| 严格因果确认 | 使用项目现有 `causal_status()`，需要原始失败、严格配对的对照失败与实际干预成功 |

页面不会把 `treatment` 组内的 `neutral_continue` 误判为干预恢复。
最新 run 按数据库内最早的 case 创建时间排序，旧 run 续跑不会改变这个定义。
无法读取的数据库单独提示，不影响其他 run。

截至 2026-09-17 检查，最新 run 为
`trajectory_audit_mini_glm52_32k_ten_replay_23455`：

- 10 条原始轨迹：4 条成功、4 条失败、2 条验证无效。
- 7 条审计完成，3 条预算耗尽。
- 14 个回放：2 个完成有效验证（1 个通过、1 个失败），12 个无有效结论。
- 通过的是 `bokeh__bokeh-13289` 的中性续跑；原始轨迹已经成功，不能算干预恢复。
- 失败的是 `bokeh__bokeh-12779` 的对照回放。严格因果确认数量为 0。

## 实现与验证

- `data.py`：SQLite `mode=ro` / `query_only`，读取 WAL 中已提交结果，复用现有证据判定与导出脱敏。
- `server.py`：标准库 HTTP 服务；只允许固定资源与 API；大型响应支持 gzip。
- `static/`：中文响应式页面，支持键盘导航；轨迹内容按文本转义显示。
- `snapshot.py`：生成包含相同界面与数据的单文件 HTML。

```bash
python -m unittest my_paper1_online_error_blocking.tests.test_trajectory_audit_dashboard -v
node --check my_paper1_online_error_blocking/trajectory_audit/dashboard/static/app.js
```

测试覆盖统计语义、配对错误、原始成功与中性处理、只读/WAL、坏数据库隔离、
HTTP 路由、路径限制、脱敏和静态 HTML 注入转义。

运行中的数据按单次数据库读取事务保持一致；多个 API 请求之间可能观察到新进度。
事件页显示最近 500 个事件。轨迹按步骤懒加载；验证器只保存日志尾部时，页面也明确标注。
