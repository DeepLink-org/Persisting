/* All trace content is untrusted text. Escape it before inserting into markup. */
'use strict';
const $ = (selector) => document.querySelector(selector);
const escapeHTML = (value) => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pretty = value => typeof value === 'string' ? value : JSON.stringify(value, null, 2);
const text = value => escapeHTML(pretty(value ?? ''));
const number = value => Number(value || 0).toLocaleString('zh-CN');
const date = value => value ? new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Hong_Kong', month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value)) : '—';
const fullDate = value => value ? new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Hong_Kong', year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value)) : '—';
const labels = {passed:'验证通过',failed:'验证失败',unverified:'无有效结论',pending:'等待结果',completed:'审计完成',budget_exhausted:'预算耗尽',ready:'等待审计',running:'审计中',waiting_replay:'等待回放',error:'审计错误',not_failed:'原始成功',not_replayable:'不可回放',censored:'无有效结论',cancelled:'已取消',confirmed_causal:'严格因果确认',supported_causal:'因果证据支持',recoverable_not_causal:'可恢复，因果未确认',inconclusive:'证据不足',infra_censored:'验证 / 环境受限',not_testable:'不适用因果检验',neutral_continue:'中性续跑',reconsider:'重新考虑',diagnostic_hint:'诊断提示'};
const colors = {passed:'green',failed:'red',unverified:'amber',pending:'gray',completed:'blue',budget_exhausted:'amber',ready:'gray',running:'blue',waiting_replay:'blue',error:'red',not_failed:'green',not_replayable:'gray',confirmed_causal:'green',supported_causal:'blue',recoverable_not_causal:'blue',inconclusive:'gray',infra_censored:'amber',not_testable:'gray'};
const badge = (key, label) => `<span class="badge ${colors[key] || 'gray'}">${escapeHTML(label || labels[key] || key || '未记录')}</span>`;
const code = (value, dark=false) => `<pre${dark ? ' class="dark-code"' : ''}>${text(value)}</pre>`;
const disclosure = (title, value) => `<details><summary>${escapeHTML(title)}</summary>${code(value)}</details>`;
const state = {runs:[],run:null,case:null,caseId:null,tab:'overview',filter:'all',query:'',followLatest:true,runId:null,trace:null,traceSource:'original',step:0,caseGeneration:0,runGeneration:0,refreshing:false,preferredStep:null};
let traceGeneration=0;
async function api(path) {
  if(window.AUDIT_SNAPSHOT) {
    if(!(path in window.AUDIT_SNAPSHOT))throw new Error('静态快照中没有这条记录。');
    return window.AUDIT_SNAPSHOT[path];
  }
  const response=await fetch(path, {cache:'no-store', signal:AbortSignal.timeout(30000)});
  const data=await response.json();
  if(!response.ok) throw new Error(data.error || `读取失败 (${response.status})`);
  return data;
}
function showError(error) { $('#error').textContent=error.message || String(error); $('#error').hidden=false; }
function route() {
  const params=new URLSearchParams();
  params.set('run',state.followLatest ? 'latest' : state.runId);
  if(state.caseId) params.set('case',state.caseId);
  if(state.tab!=='overview') params.set('tab',state.tab);
  history.replaceState(null,'',`?${params}`);
}
const shortRun = name => name.replace(/^trajectory_audit_/, '').replace(/^mini_/, '');
function renderRuns() {
  $('#run-count').textContent=state.runs.length;
  $('#run-list').innerHTML=state.runs.length ? state.runs.map((run,index)=>`<button class="run-item ${run.id===state.runId?'active':''}" data-run="${escapeHTML(run.id)}" ${run.id===state.runId?'aria-current="true"':''} title="${escapeHTML(run.name)}"><strong>${escapeHTML(shortRun(run.name))}</strong><small><span>${date(run.created_at)}${index===0?' · 最新':''}</span><span>${run.stats.cases} 条</span></small></button>`).join('') : '<div class="side-empty">还没有审计运行记录</div>';
}
function stat(label,value,total,note,icon,tone) {
  return `<article class="stat"><div class="stat-top">${label}<span class="stat-icon ${tone}">${icon}</span></div><div class="stat-value">${number(value)}${total!==null?`<span>/ ${number(total)}</span>`:''}</div><p class="stat-note">${note}</p></article>`;
}
function renderRun() {
  const run=state.run, s=run.stats;
  $('#run-name').textContent=run.name;
  $('#latest-badge').hidden=run.id!==state.runs[0]?.id;
  $('#run-dates').innerHTML=`创建于 ${fullDate(run.created_at)}<br>结果更新 ${fullDate(run.updated_at)}`;
  $('#stats').innerHTML=stat('审计完成',s.audit_completed,s.cases,`${s.budget_exhausted} 条预算耗尽 · ${s.audit_terminal} 条已结束`,'✓','blue')+
    stat('原始轨迹成功',s.baseline_passed,s.cases,`${s.baseline_failed} 条验证失败 · ${s.baseline_unverified} 条未验证`,'↗','green')+
    stat('回放验证通过',s.replay_passed,s.replay_total,`${s.replay_verified} 个已完成验证 · ${s.replay_failed} 个验证失败`,'⌁','green')+
    stat('回放无有效结论',s.replay_unverified,s.replay_total,`${s.replay_pending} 个等待结果 · 不计为测试失败`,'◌','amber');
  $('#findings').innerHTML=`<div class="finding-icon">⌁</div><div class="finding-copy"><strong>${s.replay_verified} 个回放已完成验证：${s.replay_passed} 个通过，${s.replay_failed} 个失败</strong><p>严格因果确认 ${s.confirmed_causal} 条。审计完成不代表任务成功；中性续跑通过不等于干预恢复。</p></div><div class="finding-actions"><button data-filter="verified">查看完成验证的回放 ↗</button><button data-filter="baseline_passed">${s.baseline_passed} 条原始成功轨迹</button></div>`;
  renderCases();
}
function filteredCases() {
  return (state.run?.cases || []).filter(c=>{
    if(state.query && !`${c.task.task_id} ${c.audit_id} ${c.trajectory_id}`.toLowerCase().includes(state.query.toLowerCase()))return false;
    switch(state.filter){
      case 'replay_passed':return c.replays.passed>0;
      case 'baseline_passed':return c.baseline==='passed';
      case 'verified':return (c.replays.passed||0)+(c.replays.failed||0)>0;
      case 'unverified':return c.replays.unverified>0;
      case 'budget':return c.status==='budget_exhausted';
      default:return true;
    }
  });
}
function renderCases() {
  const cases=filteredCases();
  $('#case-count').textContent=`${cases.length} / ${state.run?.stats.cases || 0}`;
  $('#case-list').innerHTML=cases.map(c=>{
    const i=state.run.cases.findIndex(item=>item.audit_id===c.audit_id)+1;
    const replay=c.replays.passed ? '<span class="badge green">回放通过</span>' : c.replays.failed ? '<span class="badge red">回放失败</span>' : '';
    return `<button class="case-item ${state.caseId===c.audit_id?'active':''}" data-case="${escapeHTML(c.audit_id)}" ${state.caseId===c.audit_id?'aria-current="true"':''}><div class="case-title"><span class="case-index">${String(i).padStart(2,'0')}</span><span>${escapeHTML(c.task.task_id || c.trajectory_id)}</span></div><div class="case-meta">${badge(c.baseline,`原始 · ${labels[c.baseline]}`)}<span>${c.step_count || 0} 步 · ${c.replay_count} 回放</span></div><div class="case-detail-meta"><span>${labels[c.status] || c.status}</span>${replay}</div></button>`;
  }).join('') || '<div class="empty">没有符合条件的轨迹。</div>';
}
function summaryCase(){return state.run?.cases.find(c=>c.audit_id===state.caseId);}
function renderDetail() {
  const c=state.case, summary=summaryCase();
  if(!c||!summary)return;
  const tabItems=[['overview','审计结论'],['trace','原始轨迹'],['replays',`回放实验 · ${c.experiments.length}`],['events','审计过程']];
  $('#detail').innerHTML=`<div class="detail-heading"><div class="detail-title"><h2>${escapeHTML(c.task.task_id||c.trajectory_id)}</h2>${badge(c.status)}</div><div class="detail-subtitle">${escapeHTML(c.task.harness || 'agent')}<span> · ${c.steps.length} 步</span> · <span class="mono">${escapeHTML(c.audit_id)}</span></div><div class="detail-labels">${badge(summary.baseline,`原始轨迹 · ${labels[summary.baseline]}`)}${badge(summary.causal_status)}</div></div><div class="tabs" role="tablist" aria-label="轨迹详情">${tabItems.map(([id,label])=>`<button id="tab-${id}" class="tab" data-tab="${id}" role="tab" aria-selected="${state.tab===id}" aria-controls="tab-content" tabindex="${state.tab===id?0:-1}">${label}</button>`).join('')}</div><div class="tab-content" id="tab-content" role="tabpanel" aria-labelledby="tab-${state.tab}"></div>`;
  renderTab();
}
function renderTab() {
  route();
  if(state.tab==='overview') renderOverview();
  else if(state.tab==='replays') renderReplays();
  else if(state.tab==='trace') {loadTrace(state.preferredStep);state.preferredStep=null;}
  else loadEvents();
}
function baselineNote(summary) {
  if(summary.baseline==='passed')return '原始轨迹已通过有效验证，不属于“失败后被干预恢复”的样本。';
  if(summary.baseline==='unverified')return '原始验证无效，无法把它当作已确认的任务失败；请结合验证证据判断。';
  return '原始轨迹验证失败。只有匹配的中性对照失败、有效干预通过且前缀严格一致，才能确认严格因果关系。';
}
function renderOverview() {
  const c=state.case,r=c.report,s=summaryCase();
  const uncertainty=r.uncertainty || r.remaining_uncertainty || [];
  const temporal=[['责任步骤','responsible_step_id'],['错误起点','onset_step_id'],['表现步骤','manifestation_step_id'],['首次可检测','first_detectable_step_id']];
  const b=c.budget,u=c.usage;
  $('#tab-content').innerHTML=`<div class="section-block"><div class="section-title"><h3>证据结论</h3><span>${r.protocol_version?escapeHTML(r.protocol_version):'尚无最终报告'}</span></div><p class="summary-text">${text(r.summary || r.root_cause?.statement || '审计尚未生成最终结论。')}</p><div class="quiet-box">${baselineNote(s)}</div><div class="evidence-strip"><div class="evidence-cell"><small>原始验证</small>${badge(s.baseline)}</div><div class="evidence-cell"><small>回放验证通过</small><strong>${s.replays.passed||0} / ${s.replay_count}</strong></div><div class="evidence-cell"><small>因果判定</small>${badge(s.causal_status)}</div></div>${r.root_cause?.statement&&r.root_cause.statement!==r.summary?`<p class="summary-text">${text(r.root_cause.statement)}</p>`:''}${s.reported_causal_status&&s.reported_causal_status!==s.causal_status?`<div class="quiet-box">存储报告：${escapeHTML(s.reported_causal_status)}；当前证据判定：${escapeHTML(s.causal_status)}。</div>`:''}<dl class="kv"><dt>失败类型</dt><dd>${escapeHTML(r.failure_type||'尚未判定')}</dd><dt>报告置信度</dt><dd>${r.confidence!=null?`${Math.round(r.confidence*100)}%`:'未记录'}</dd>${temporal.map(([label,key])=>`<dt>${label}</dt><dd>${r[key]!=null?stepLink(r[key]):'未定位'}</dd>`).join('')}<dt>最后可恢复边界</dt><dd class="mono">${escapeHTML(r.last_recoverable_boundary_id||'尚未观测到')}</dd></dl>${uncertainty.length?`<h4>剩余不确定性</h4><ul class="reason-list">${uncertainty.map(v=>`<li>${text(v)}</li>`).join('')}</ul>`:''}</div>
  <div class="section-block"><div class="section-title"><h3>验证器证据 · 原始轨迹</h3>${badge(s.baseline)}</div>${verificationView(c.outcome.verification || c.outcome)}</div>
  <div class="section-block"><div class="section-title"><h3>假设与证据</h3><span>${c.hypotheses.length} 个版本</span></div>${c.hypotheses.length?c.hypotheses.map(h=>`<article class="hypothesis"><h4><span class="mono">${escapeHTML(h.hypothesis_id)}</span>${badge(h.active?'passed':'pending',h.active?'当前版本':`历史版本 r${h.revision}`)}<span class="muted">${h.confidence!=null?Math.round(h.confidence*100)+'%':''}</span></h4><p>${text(h.statement || h.description || '')}</p><div>${(h.evidence_step_ids||[]).map(stepLink).join('')}</div>${h.counterevidence?.length?disclosure('反证',h.counterevidence):''}${h.falsification_test?disclosure('可证伪实验',h.falsification_test):''}</article>`).join(''):'<p class="footnote">暂无持久化假设。</p>'}</div>
  <div class="section-block"><h3>审计预算</h3><dl class="kv"><dt>审计轮数</dt><dd>${number(u.auditor_turns)} / ${number(b.max_auditor_turns)}</dd><dt>回放任务</dt><dd>${number(u.replay_jobs)} / ${number(b.max_replay_jobs)}</dd><dt>Token</dt><dd>${u.auditor_tokens_total==null?'未完整上报；已报告下界 '+number(u.auditor_tokens):number(u.auditor_tokens_total)}</dd><dt>环境耗时</dt><dd>${number(Math.round(u.environment_seconds||0))} 秒 / ${number(b.max_environment_seconds)} 秒</dd></dl></div>
  <div class="section-block">${disclosure('查看任务描述',c.prompt || '未记录任务描述')}${disclosure('查看审计报告 JSON',r)}</div>`;
}
function stepLink(id){return `<button class="link-button" data-step-link="${escapeHTML(id)}">步骤 ${escapeHTML(id)} ↗</button>`;}
function verificationView(v) {
  const totals=Object.entries(v.tests_status || {}).map(([name,value])=>`<span>${escapeHTML(name)}：${value.success?.length||0} 通过 / ${value.failure?.length||0} 失败</span>`).join('');
  return `<div class="test-totals">${totals || '<span class="muted">未记录测试用例明细</span>'}</div><dl class="kv"><dt>验证有效</dt><dd>${v.valid===true?'是':v.valid===false?'否':'未记录'}</dd><dt>返回码</dt><dd>${escapeHTML(v.pytest_returncode??v.returncode??'未记录')}</dd><dt>是否超时</dt><dd>${v.timed_out===true?'是':v.timed_out===false?'否':'未记录'}</dd></dl>${v.invalid_reasons?.length?`<div class="quiet-box">无效原因：${text(v.invalid_reasons.join(' · '))}</div>`:''}${v.failure_summary?disclosure('失败摘要',v.failure_summary):''}${v.test_output_tail?disclosure(v.test_output_tail_truncated?'验证日志（末尾截取）':'验证日志',v.test_output_tail):''}${disclosure('验证数据 JSON',v)}`;
}
function renderReplays() {
  const c=state.case,groups=new Map();
  for(const e of c.experiments){
    const s=e.spec;
    const key=JSON.stringify([e.matched_group_id,s.boundary_id,s.seed,s.trial_index,s.execution_budget]);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(e);
  }
  $('#tab-content').innerHTML=`<p class="source-label">每组按边界、seed、trial 与执行预算匹配。无效或缺失的验证不计为失败。</p>${[...groups.values()].map(group=>{
    const s=group[0].spec,b=c.boundaries.find(b=>b.boundary_id===s.boundary_id);
    return `<section class="pair-group"><div class="pair-heading">${b?`步骤 ${escapeHTML(b.step_id)} · `:''}${escapeHTML(b?.phase || '')} · seed ${escapeHTML(s.seed)} · trial ${escapeHTML(s.trial_index)}<br><span class="mono">${escapeHTML(group[0].matched_group_id)}</span></div><div class="pair-grid">${group.sort((a,b)=>a.arm.localeCompare(b.arm)).map(experimentCard).join('')}</div></section>`;
  }).join('') || '<div class="empty">这条轨迹尚未提交回放实验。</div>'}`;
}
function experimentCard(e) {
  const r=e.result,v=r.verification||{},f=r.fidelity||{},intervention=e.spec.intervention||{};
  return `<article class="experiment-card ${e.verdict}"><h4>${e.arm==='control'?'对照组':'处理组'} ${badge(e.verdict)}</h4><div class="mono">${escapeHTML(e.experiment_id)}</div><p>${escapeHTML(labels[intervention.type]||intervention.type||'未记录干预')}</p><dl><dt>运行状态</dt><dd>${escapeHTML(e.status)}</dd><dt>严格前缀一致</dt><dd>${e.strict_fidelity?'是':'未满足'}</dd><dt>观测一致 / 回放</dt><dd>${f.exact_observations??'—'} / ${f.replayed_tool_calls??'—'}</dd><dt>干预实际执行</dt><dd>${r.intervention_applied===true?'是':r.intervention_applied===false?'否':'未记录'}</dd><dt>轨迹步骤</dt><dd>${e.step_count??'未保存'}</dd></dl>${e.step_count?`<button class="button" data-replay-trace="${escapeHTML(e.experiment_id)}">查看回放轨迹 ↗</button>`:''}${r.error?disclosure('运行 / 验证错误',r.error):''}<details><summary>验证器与测试结果</summary>${verificationView(v)}</details>${intervention.payload?disclosure('干预内容',intervention.payload):''}${r.submission?disclosure('提交内容 / Patch',r.submission):''}${disclosure('实验参数与前缀证据',{spec:e.spec,fidelity:f,matching:r.matching,intervention_applied:r.intervention_applied})}</article>`;
}
async function loadTrace(preferredStep) {
  const generation=++traceGeneration, caseGeneration=state.caseGeneration;
  const sources=state.case.experiments.filter(e=>e.step_count);
  $('#tab-content').innerHTML=`<div class="trace-toolbar"><label class="sr-only" for="trace-source">轨迹来源</label><select id="trace-source" class="trace-select"><option value="original">原始轨迹 · ${state.case.steps.length} 步</option>${sources.map(e=>`<option value="${escapeHTML(e.experiment_id)}" ${state.traceSource===e.experiment_id?'selected':''}>${e.arm==='control'?'对照':'处理'} · ${labels[e.verdict]} · ${e.step_count} 步 · ${escapeHTML(e.experiment_id.slice(-8))}</option>`).join('')}</select><span id="trace-count" class="muted">加载步骤…</span></div><div id="trace-body"><div class="empty">正在读取轨迹内容…</div></div>`;
  try {
    const data=await api(`/api/runs/${state.runId}/cases/${state.caseId}/trace${state.traceSource==='original'?'':`?experiment=${encodeURIComponent(state.traceSource)}`}`);
    if(generation!==traceGeneration || caseGeneration!==state.caseGeneration || state.tab!=='trace')return;
    state.trace=data.steps;
    const target=preferredStep!=null ? state.trace.findIndex(s=>String(s.step_id)===String(preferredStep)) : 0;
    state.step=Math.max(0,target);
    $('#trace-count').textContent=`${data.steps.length} 个步骤`;
    if(!data.steps.length){$('#trace-body').innerHTML='<div class="empty">这次回放没有保存轨迹内容。</div>';return;}
    $('#trace-body').innerHTML='<div class="trace-layout"><nav id="step-list" class="step-list" aria-label="步骤"></nav><div id="step-content" class="step-content"></div></div>';
    renderStep();
  } catch(error) { if(generation===traceGeneration&&caseGeneration===state.caseGeneration&&state.tab==='trace')$('#trace-body').innerHTML=`<div class="empty">${text(error.message)}</div>`; }
}
function renderStep(){
  const steps=state.trace,step=steps[state.step],assistant=step.assistant_content||{};
  const marked=new Set((state.case.report.supporting_step_ids||[]).map(String));
  if(state.case.report.responsible_step_id!=null)marked.add(String(state.case.report.responsible_step_id));
  $('#step-list').innerHTML=steps.map((s,i)=>`<button class="step-button ${i===state.step?'active':''} ${state.traceSource==='original'&&marked.has(String(s.step_id))?'marked':''}" data-step="${i}" ${i===state.step?'aria-current="step"':''}>${String(i+1).padStart(2,'0')} <small>${escapeHTML(s.assistant_content?.tool_calls?.[0]?.function?.name || 'assistant')}</small></button>`).join('');
  const boundaries=state.traceSource==='original'?state.case.boundaries.filter(b=>String(b.step_id)===String(step.step_id)):[];
  $('#step-content').innerHTML=`<div class="section-title"><h3>步骤 ${escapeHTML(step.step_id??state.step+1)}</h3><div class="step-navigation"><button class="button" data-step="${state.step-1}" ${state.step===0?'disabled':''} aria-label="上一步">←</button><button class="button" data-step="${state.step+1}" ${state.step===steps.length-1?'disabled':''} aria-label="下一步">→</button></div></div>${boundaries.length?`<p class="footnote">${boundaries.map(b=>`${b.replayable?'可回放':'不可回放'} · ${escapeHTML(b.phase)}`).join(' / ')}</p>`:''}${assistant.reasoning_content?`<h4>推理</h4><p>${text(assistant.reasoning_content)}</p>`:''}${assistant.content?`<h4>回答</h4><p>${text(assistant.content)}</p>`:''}${(assistant.tool_calls||[]).map(call=>`<h4>工具调用 · ${escapeHTML(call.function?.name||call.name||'tool')}</h4>${code(call.function?.arguments??call.arguments??call,true)}`).join('')}${step.observation!=null?`<h4>工具返回</h4>${code(Array.isArray(step.observation)?step.observation.map(o=>o.content??pretty(o)).join('\n\n'):step.observation)}`:''}${disclosure('步骤元数据',{step_id:step.step_id,started_at:step.started_at,finished_at:step.finished_at,metric:step.metric,boundaries})}`;
}
async function loadEvents(){
  const generation=state.caseGeneration;
  $('#tab-content').innerHTML='<div class="empty">正在读取审计事件…</div>';
  try{
    const data=await api(`/api/runs/${state.runId}/cases/${state.caseId}/events`);
    if(generation!==state.caseGeneration||state.tab!=='events')return;
    $('#tab-content').innerHTML=`<p class="source-label">共 ${data.total} 个事件${data.total>500?' · 显示最近 500 个':''} · 新事件在前</p>${data.events.map(e=>`<article class="event"><time>${fullDate(e.created_at)}</time><h4>${escapeHTML(e.type)}</h4>${disclosure('查看事件内容',e.payload)}</article>`).join('') || '<div class="empty">暂无审计事件。</div>'}`;
  }catch(error){if(generation===state.caseGeneration&&state.tab==='events')$('#tab-content').innerHTML=`<div class="empty">${text(error.message)}</div>`;}
}
async function selectCase(id, keepTab=false){
  state.caseId=id;state.case=null;state.trace=null;state.traceSource='original';
  if(!keepTab)state.tab='overview';
  const generation=++state.caseGeneration;
  renderCases();route();$('#detail').innerHTML='<div class="empty" role="status">正在读取轨迹与审计证据…</div>';
  try{
    const data=await api(`/api/runs/${state.runId}/cases/${id}`);
    if(generation!==state.caseGeneration)return;
    state.case=data;renderDetail();
  }catch(error){if(generation===state.caseGeneration)$('#detail').innerHTML=`<div class="empty">${text(error.message)}<br>可点击刷新重试。</div>`;}
}
async function selectRun(id, {initial=false,keepSelection=false}={}) {
  const generation=++state.runGeneration;
  ++state.caseGeneration;
  state.runId=id;
  if(!keepSelection){state.query='';state.filter='all';$('#search').value='';$('#filter').value='all';}
  renderRuns();$('#detail').setAttribute('aria-busy','true');
  try{
    const run=await api(`/api/runs/${id}`);
    if(generation!==state.runGeneration)return;
    state.run=run;renderRun();
    const prior=(keepSelection||initial)&&run.cases.some(c=>c.audit_id===state.caseId)?state.caseId:null;
    const preferred=run.cases.find(c=>c.replays.passed>0)||run.cases.find(c=>c.baseline==='passed')||run.cases[0];
    if(prior||preferred)await selectCase(prior||preferred.audit_id,initial||keepSelection);
    else {state.caseId=null;state.case=null;$('#detail').innerHTML='<div class="empty">这个 run 暂无轨迹。</div>';}
  }catch(error){if(generation===state.runGeneration)showError(error);}
  finally{if(generation===state.runGeneration)$('#detail').removeAttribute('aria-busy');}
}
async function refresh(initial=false,force=false){
  if(state.refreshing)return;
  state.refreshing=true;$('#refresh').disabled=true;
  const generation=state.runGeneration;
  try{
    const data=await api('/api/runs');
    state.runs=data.runs;
    $('#error').hidden=true;
    if(data.errors.length)showError(new Error(`${data.errors.length} 个 run 暂时无法读取：${data.errors.map(e=>e.name).join('、')}`));
    if(!data.runs.length){$('#run-name').textContent='未发现审计运行';$('#case-list').innerHTML='<div class="empty">请把结果放在 outputs 下，或启动时指定 --run-dir。</div>';$('#detail').innerHTML='<div class="empty">运行结果准备好后点击刷新。</div>';renderRuns();return;}
    if(generation!==state.runGeneration){renderRuns();return;}
    const id=state.followLatest?data.latest_id:state.runId;
    if(!data.runs.some(run=>run.id===id))throw new Error('指定的 run 不存在，请选择左侧运行记录。');
    const meta=data.runs.find(r=>r.id===id);
    const changed=!state.run||state.run.id!==id||state.run.updated_at!==meta.updated_at||!state.case;
    if(changed||initial||force)await selectRun(id,{initial,keepSelection:state.run?.id===id});
    else renderRuns();
    $('#sync-state').textContent=`${window.AUDIT_SNAPSHOT?'静态快照':'已同步'} ${date(data.refreshed_at)}`;
  }catch(error){showError(error);$('#sync-state').textContent='同步失败';}
  finally{state.refreshing=false;$('#refresh').disabled=false;}
}
function switchTab(tab){
  if(!state.case)return;
  state.tab=tab;renderDetail();
}
async function chooseFilter(value){
  state.filter=value;$('#filter').value=value;renderCases();
  const cases=filteredCases();
  if(cases.length&&!cases.some(c=>c.audit_id===state.caseId))await selectCase(cases[0].audit_id);
}
document.addEventListener('click', async event=>{
  const button=event.target.closest('button');if(!button||button.disabled)return;
  if(button.dataset.run){state.followLatest=false;await selectRun(button.dataset.run);}
  else if(button.id==='latest-button'){state.followLatest=true;if(state.runs[0])await selectRun(state.runs[0].id);}
  else if(button.id==='refresh'){await refresh(false,true);}
  else if(button.dataset.case){await selectCase(button.dataset.case);}
  else if(button.dataset.filter){await chooseFilter(button.dataset.filter);}
  else if(button.dataset.tab){switchTab(button.dataset.tab);$(`#tab-${state.tab}`).focus({preventScroll:true});}
  else if(button.dataset.stepLink){state.tab='trace';state.traceSource='original';state.preferredStep=button.dataset.stepLink;renderDetail();}
  else if(button.dataset.replayTrace){state.tab='trace';state.traceSource=button.dataset.replayTrace;renderDetail();}
  else if(button.dataset.step!==undefined){state.step=Number(button.dataset.step);renderStep();}
});
document.addEventListener('keydown',event=>{
  if(event.target.getAttribute('role')!=='tab')return;
  const tabs=[...document.querySelectorAll('[role=tab]')];let i=tabs.indexOf(event.target);
  if(event.key==='ArrowRight')i=(i+1)%tabs.length;else if(event.key==='ArrowLeft')i=(i-1+tabs.length)%tabs.length;else if(event.key==='Home')i=0;else if(event.key==='End')i=tabs.length-1;else return;
  event.preventDefault();const tab=tabs[i].dataset.tab;switchTab(tab);$(`#tab-${tab}`).focus({preventScroll:true});
});
$('#search').addEventListener('input',event=>{state.query=event.target.value;renderCases();});
$('#filter').addEventListener('change',event=>chooseFilter(event.target.value));
document.addEventListener('change',event=>{if(event.target.id==='trace-source'){state.traceSource=event.target.value;loadTrace();}});
const params=new URLSearchParams(location.search);
state.followLatest=!params.get('run')||params.get('run')==='latest';state.runId=params.get('run');state.caseId=params.get('case');
if(['overview','trace','replays','events'].includes(params.get('tab')))state.tab=params.get('tab');
refresh(true);
if(window.AUDIT_SNAPSHOT){$('.side-footer').innerHTML='<span class="live-dot"></span> 静态结果快照<br><span>数据截止于快照导出时间</span>';}
else setInterval(()=>{if(!document.hidden)refresh();},30000);
