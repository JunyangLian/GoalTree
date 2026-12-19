"use strict";
/* Evidence-derived activity, not generated or private model reasoning. */
(function(root){
  'use strict';
  const tools={goal_action:'更新目标',plan_tasks:'保存任务树',run_task:'执行子任务',read_file:'读取文件',list_files:'查看工作区',code_search:'检索代码',symbol_info:'查找符号',write_file:'写入文件',patch_file:'修改文件',apply_changes:'应用修改',run_shell:'运行命令',confirm_task:'申请人工验收',recall_evidence:'查回证据',find_evidence:'查找证据',load_skill:'读取技能说明'};
  const stages={connected:'已连接模型服务',analysis:'模型正在分析',answer:'正在生成回复',tool_arguments:'正在准备工具操作',reference_check:'正在核对记忆来源'};
  function target(e){
    if(e.target)return String(e.target).slice(0,180);
    const args=e.args||{};
    if(typeof args.path==='string')return args.path.slice(0,180);
    if(e.name==='web_search')return '['+String(args.source||'auto')+'] '+String(args.query||'').slice(0,160);
    if(e.name==='web_read')return String(args.url||'').slice(0,180);
    if(e.name==='web_find')return String(args.pattern||'').slice(0,120);
    try {if(e.name==='goal_action')return String(JSON.parse(args.proposal||'{}').title||'').slice(0,160);}catch{}
    return '';
  }
  function toolLabel(e){
    if(e.name==='plan_tasks') {
      let count=e.task_count;
      try {count??=JSON.parse(e.args?.steps||'[]').length;}catch{}
      return '任务树'+(count?'（'+count+'项）':'');
    }
    return (tools[e.name]||({web_search:'搜索网页',web_read:'读取网页',web_find:'页内查找'}[e.name])||'工具操作')+(target(e)?'：'+target(e):'');
  }
  function describe(job){
    const done=['completed','failed','stopped'].includes(job.status),entries=[];
    let phase='waiting',label=job.status==='queued'?'请求已提交，正在准备':'等待模型响应',detail='请求准备中，收到响应后将更新进度。';
    let errors=0;
    const push=(text,kind='info')=>{if(entries.at(-1)?.text!==text)entries.push({text,kind});};
    for(const e of job.events||[]) {
      const child=e.delegated_run_id?'子任务 · ':'';
      if(e.event==='model_requested') {phase='waiting';label=child+'等待模型响应';detail='模型请求已发出，等待服务返回。';push(child+'已发送模型请求');}
      if(e.event==='model_progress'&&stages[e.phase]) {phase=e.phase;label=child+stages[e.phase];detail=e.phase==='tool_arguments'?'正在接收操作参数，尚未执行。':e.phase==='analysis'?'模型正在处理请求，尚未返回完整结果。':e.phase==='answer'?'正文会逐步显示，最终结果以本轮结束后的记录为准。':'服务已开始返回数据。';push(child+stages[e.phase]);}
      if(e.event==='tool_started') {phase='tool';label=child+'准备'+toolLabel(e);detail='通过校验与所需确认后才会执行。';}
      if(e.event==='tool_executed') {
        const ok=e.tool_status==='ok';if(!ok)errors++;
        phase='tool';label=child+(ok?'已完成操作：':'操作未完成：')+toolLabel(e);
        detail=ok?'工具已返回，正在处理结果。':'已保留失败或拒绝记录，后续动作仍需遵守原约束。';push(label,ok?'success':'warning');
        if(e.name==='web_search'&&e.search_sources){
          const names={glm:'GLM search_pro',duckduckgo:'DuckDuckGo Lite','bing-intl':'国际版 Bing',exa_mcp:'Exa Search MCP',bing:'Bing',baidu:'百度',wechat:'微信·搜狗索引',crossref:'Crossref',pubmed:'PubMed'};
          label='搜索来源：'+e.search_sources.map(s=>(names[s.source]||s.source)+(s.status==='error'?(s.failure_type==='verification_required'?'需验证':'不可用'):s.status==='empty'?'无结果':' '+s.count+'条')+(s.low_query_overlap?'（关键词匹配不足）':'')).join(' · ');
          detail=e.search_status==='partial'?'部分来源未返回，已保留错误和可用结果。':'各来源结果已记录；检索摘要不等于正文核验。';
          push(label,e.search_status==='ok'||e.search_status==='empty'?'success':'warning');
        }
        if(e.web_cache==='hit'||e.web_cache==='snapshot')push(child+'复用本会话网页快照（未重新联网）','success');
        if(e.web_citation)push(child+'已保留原文片段位置','success');
        if(e.document_type==='pdf'){
          push(child+'PDF · 共'+e.pdf_page_count+'页'+(e.pdf_start_page?' · 本次第'+e.pdf_start_page+(e.pdf_end_page!==e.pdf_start_page?'–'+e.pdf_end_page:'')+'页':''),'info');
          if(e.pdf_text_status!=='text_extracted')push(child+'PDF存在无可提取文字的页面，尚未进行OCR','warning');
        }
        if(e.web_budget_stop)push(child+'检索预算已用尽，使用已有证据回答','warning');
      }
      if(e.event==='approval_requested')push(child+'等待你的确认');
      if(e.event==='approval_resolved')push(child+(e.allowed?'已收到确认':'本项操作已被拒绝'),e.allowed?'success':'warning');
      if(e.event==='model_transport'&&e.ok===false) {phase='network';label=e.will_retry?'连接异常，正在重试':'模型连接未成功';detail='可以查看最近记录，或停止后重试。';push(label,'warning');}
    }
    if(job.status==='waiting_approval'){phase='approval';label='等待你确认下一步';detail='确认前不会继续该项操作。';}
    if(job.status==='cancelling'){phase='cancelling';label='正在停止';detail='已完成的操作会保留，尚未执行的操作不会自动重放。';}
    if(done){phase=job.status;label=job.status==='failed'?'本轮发生异常':job.status==='stopped'?'本轮已停止':'本轮回复已结束';detail=errors?'包含'+errors+'项未完成操作，可展开查看；回复结束不等于任务验收通过。':'执行摘要来自真实记录；任务验收状态以右侧任务树为准。';}
    if(done&&isPrivacyDenied(job)) {
      label='隐私策略已阻止外发';detail=job.outcome?.action||'已保留任务状态，没有自动切换模型。敏感任务需要符合要求的本地处理环境。';
      for(const entry of entries)entry.text=entry.text.replace('已发送模型请求','已准备模型请求');
    }
    return {phase,label,detail,done,elapsedSeconds:Math.max(0,Math.floor((Number(job.elapsed_ms)||0)/1000)),entries:entries.slice(-8)};
  }
  root.GoalTreeProgress=Object.freeze({describe});
})(globalThis);

const $ = id => document.getElementById(id);
const welcome = $('welcome').cloneNode(true);
const state = {config:null, tree:null, goalId:'', nodeId:'', focusId:'', mode:'assistant', sessionId:'', taskId:'', messages:[], base:[], busy:false, switching:false, initializing:false, scopeEpoch:0, latestJob:null, job:null, repeatHubCandidate:null, repeatHubTeachingCase:'', repeatInputDir:'', repeatHubMessage:'', repeatWorkflowKey:'', repeatAdaptive:false};
state.cooperation={planning:'balanced',implementation:'balanced'}; state.drafts=new Map(); state.uploading=0; state.savingCooperation=false;
state.memorySharing={enabled:false,revision:0};state.savingSharing=false;
state.activityOpen=new Map();
state.workspaceId='';state.switchingWorkspace=false;
const extensionView=globalThis.GoalTreeExtensions?.install({api,scope:()=>({workspaceId:state.workspaceId,goalId:state.goalId,sessionId:state.sessionId,csrf:state.config?.csrf,busy:state.busy||state.initializing||state.switchingWorkspace})});
function draftKey(session=state.sessionId,workspace=state.workspaceId){return workspace?workspace+'|'+session:session;}
let toastTimer;
function node(tag, className='', text) { const e=document.createElement(tag); if(className)e.className=className; if(text!==undefined)e.textContent=text; return e; }
function toast(text) { $('toast').textContent=text; $('toast').classList.remove('hidden'); clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),5000); }
async function api(path,data,scope) {
  const headers={};const workspace=scope?.workspaceId??state.workspaceId;
  if(workspace)headers['X-GoalTree-Workspace']=workspace;
  if(data!==undefined){headers['Content-Type']='application/json';headers['X-Kernel-Token']=scope?.csrf??state.config.csrf;}
  const response=await fetch(path,data===undefined?{headers}:{method:'POST',headers,body:JSON.stringify(data)});
  const value=await response.json(); if(!response.ok)throw new Error(value.error||'请求失败'); return value;
}
function setBusy(value) {
  state.busy=value; $('send').disabled=value||state.switching||state.initializing; $('new-session').disabled=value||state.switching||state.initializing;
  $('cancel-task').classList.toggle('hidden',!value); $('cancel-task').disabled=!value;
  $('session-badge').textContent=value?(state.latestJob&&globalThis.GoalTreeProgress?GoalTreeProgress.describe(state.latestJob).label:'请求已提交'):'';
  $('composer-state').textContent=value?'进度会随真实记录更新':'Enter 发送 · Shift + Enter 换行';
  renderTree();
  renderComposerTools();
}
function showMessages(messages) {
  const container=$('conversation'); const follow=container.scrollHeight-container.scrollTop-container.clientHeight<100;
  const fragment=document.createDocumentFragment(); if(!messages.length)fragment.append(welcome.cloneNode(true));
  for(const m of messages) {
    const article=node('article',`message ${m.role}${m.pending?' pending':''}${m.error?' error':''}`);
    const body=node('div','message-body');
    if(m.role==='assistant'&&!m.error&&globalThis.GoalTreeMarkdown) {
      body.classList.add('markdown-body');
      // Only this local renderer's HTML is accepted, never raw model HTML.
      body.innerHTML=GoalTreeMarkdown.render(m.content);
    } else body.textContent=m.content;
    if(m.attachments?.length) {
      const attachments=node('div','message-attachments');
      for(const file of m.attachments)attachments.append(node('span','attachment-chip',`${file.mime?.startsWith('image/')?'图片':'文件'} · ${file.name}`));
      body.append(attachments);
    }
    article.append(node('div','message-label',m.role==='user'?'你':'PauperAgent'));
    if(m.activity&&globalThis.GoalTreeProgress)article.append(activityCard(m.activity));
    if(m.content||m.attachments?.length)article.append(body);
    fragment.append(article);
  }
  container.replaceChildren(fragment); if(follow)container.scrollTop=container.scrollHeight;
}
function renderConnection() {
  const offline=/offline|scripted/i.test(state.config.model);
  $('model-name').textContent=offline?'离线脚本 · 不支持自由规划':state.config.model;
  $('model-name').title=state.config.model;
  if(offline) {
    welcome.textContent='当前为固定脚本演示；自由对话与目标规划需要接入真实模型。';
    $('prompt').placeholder='离线模式仅支持预设的资料整理演示…';
    if(state.config.retail_demo) {
      $('prompt').placeholder='请从右侧「售后教学」开始，离线演示不支持自由对话';
      const guide=node('div','retail-guide');
      guide.append(node('small','','GOALTREE   /   售后复跑     ·     离线模拟'),
        node('h2','','同一件商品出现两次，能直接退款吗？'),
        node('p','','Teacher 在示范订单上整理规则，Student 在新订单上提取退款请求。系统核对订单行、数量和金额，再请你批准写入。'));
      for(const [number,title,detail] of [
        ['01','先看一条错误规则','在右侧选择「教师规则导致同 SKU 误暂缓」，生成候选，查看第 2 题为什么失败。'],
        ['02','发布通过回放的版本','切换到「窗口内退款」，重新生成候选。核对两条回放结果后点击发布。'],
        ['03','换一张订单复跑','选中 verified 开头的新版本，运行当前批次。检查红杯和蓝杯的处理结果，再决定是否允许写入。']
      ]) {
        const step=node('div','retail-step');
        step.append(node('span','',number),node('strong','',title),node('p','',detail));
        guide.append(step);
      }
      guide.append(node('p','retail-note','本次使用公开样例和模拟回复，仅写入本地审核草案，不会发起退款。'));
      welcome.replaceChildren(guide);
    }
  }
  $('connection').textContent=(state.config.shell_backend==='appcontainer'?'本地 · 隔离执行':'本地 · 宿主执行')+(state.config.web_access?' · 可联网':'')+(state.config.search_backend==='glm-free'?' · GLM + 国际搜索':state.config.search_backend==='exa-mcp'?(state.config.search_mcp?.ready?' · Exa MCP':' · MCP待连接'):'');
  if(state.config.privacy?.enabled) {
    $('connection').textContent+=' · 隐私保护';
    $('connection').title='隐私策略'+(state.config.privacy.mode==='observe'?'观察中':'已启用')+'；核心数据禁止外发，敏感数据按目的地权限检查；无法检查的图片不外发。';
  }
}
async function refreshSessions() { /* Goal conversations replace the old session list. */ }
async function refreshTree() { state.tree=await api('/api/tree'); renderTree(); }
function renderCandidate(candidate, onPublished) {
  const card=node('div','repeat-run'), acceptance=candidate.acceptance||{}, base=candidate.base_workflow||{};
  const status=candidate.status==='published'?'已发布':candidate.status==='blocked'?'已拦截':'待发布';
  card.append(node('strong','',`候选规则 · ${status}`));
  card.append(node('p','muted',`规则 ${String(candidate.rules_sha256||'').slice(0,12)} · 基础流程 ${base.name||''} v${base.version??'?'} · 验收 ${acceptance.classification||''}`));
  if(candidate.source_demonstration_sha256)card.append(node('p','muted',`来源示范 SHA ${String(candidate.source_demonstration_sha256).slice(0,16)}… · 候选 ${String(candidate.candidate_sha256||'').slice(0,12)} · 验收 ${String(candidate.acceptance_sha256||'').slice(0,12)}`));
  for(const item of acceptance.cases||[])
    card.append(node('p','progress-detail',`${item.case} · 基线 ${item.baseline} · 候选 ${item.candidate}`));
  const failure=acceptance.failure;
  if(failure)card.append(node('p','progress-detail',`失败 ${failure.case} · ${failure.item||''} · 行 ${failure.expected_line_no??'—'}→${failure.line_no??'—'} · 预期 ${failure.expected_decision||''} / 实际 ${failure.actual_decision||''} · ${failure.actual_reason||failure.reason||''}`));
  const publish=node('button','primary-button','发布候选规则');
  publish.disabled=candidate.status!=='candidate'||!acceptance.passed;
  publish.title=publish.disabled?'拦截或未通过的候选禁止发布；基础流程仍可运行。':'手动发布后可在流程列表选择新版本。';
  publish.addEventListener('click',async()=>{
    publish.disabled=true;
    try{
      const result=await api(`/api/workflows/candidates/${candidate.id}/publish`,
        {candidate_sha256:candidate.candidate_sha256,acceptance_sha256:candidate.acceptance_sha256});
      toast(`已发布 ${result.workflow.name} v${result.workflow.version}。`);
      state.repeatCandidate=null;
      state.config=await api('/api/config').catch(()=>state.config);
      const published=state.config.workflow_candidates?.find(item=>item.id===candidate.id);
      if(onPublished)onPublished(result,published||{...candidate,status:'published'});
      else renderRepeatable(published||{...candidate,status:'published'});
    }catch(error){toast(error.message);}
    finally{publish.disabled=false;}
  });
  card.append(publish);
  return card;
}
function retailDemoControls(demos,selected) {
  const card=node('div','repeat-run retail-demo'), select=node('select');
  select.setAttribute('aria-label','售后教学样例');
  for(const demo of demos) {
    const option=node('option','',demo.title);
    option.value=demo.id;
    option.selected=demo.id===selected;
    select.append(option);
  }
  const teach=node('button','primary-button','生成候选规则');
  teach.type='button';
  teach.addEventListener('click',async()=>{
    const epoch=state.scopeEpoch;
    teach.disabled=select.disabled=true;
    try {
      const result=await api('/api/workflows/teach',{family:'retail_after_sales',case_id:select.value});
      if(epoch!==state.scopeEpoch)return;
      const refreshed=await api('/api/config');
      if(epoch!==state.scopeEpoch)return;
      state.config=refreshed;
      renderRepeatable(result.candidate,select.value);
      toast(result.acceptance.passed?'回放通过，可手动发布。':'回放发现退化，已阻止发布。');
    } catch(error) {if(epoch===state.scopeEpoch)toast(error.message);}
    finally {teach.disabled=select.disabled=false;}
  });
  card.append(node('strong','','售后教学 · 离线模拟'),select,teach);
  return card;
}
function renderRepeatable(freshCandidate,selectedDemo) {
  const panel=$('repeat-detail'); if(!panel)return;
  const rows=state.config?.repeatable||[], workflows=state.config?.workflows||[];
  const demos=state.config?.retail_demo ? (state.config.workflow_demos||[]) : [];
  panel.classList.toggle('retail-demo-panel',!!demos.length);
  if(!rows.length && !workflows.length && !demos.length) { panel.classList.add('hidden'); panel.replaceChildren(); return; }
  panel.replaceChildren(node('strong','','重复流程运行'));
  if(demos.length)panel.append(retailDemoControls(demos,selectedDemo));
  const candidates=state.config?.workflow_candidates||[];
  const candidate=freshCandidate||state.repeatCandidate||(demos.length&&candidates.find(c=>c.status==='published'))||candidates[0];
  if(candidate) panel.append(renderCandidate(candidate));
  if(workflows.length) {
    const controls=node('div','repeat-run'), select=document.createElement('select');
    let defaulted=false;
    for(const workflow of workflows) {
      const option=document.createElement('option');
      option.value=`${workflow.name}|${workflow.version}|${workflow.sha256}`;
      const tag=workflow.executable_kind==='compiled_workflow_v1'?'（编译流）':(workflow.default?'（基础流程）':'');
      option.textContent=`${workflow.name} v${workflow.version}${tag}`;
      if(workflow.default){defaulted=true;}
      select.append(option);
    }
    if(defaulted) {
      const first=workflows.find(workflow=>workflow.default);
      select.value=`${first.name}|${first.version}|${first.sha256}`;
    }
    const second=node('label','muted'), box=document.createElement('input');
    box.type='checkbox'; second.append(box,document.createTextNode(' 启用针对性二次判定（实验）'));
    const adaptiveLbl=node('label','muted'), adaptiveBox=document.createElement('input');
    adaptiveBox.type='checkbox'; adaptiveBox.id='repeat-adaptive-routing';
    adaptiveLbl.append(adaptiveBox,document.createTextNode(' 启用自适应路由（首稿→校验→按需原生重试）'));
    const run=node('button','primary-button','运行当前批次');
    run.addEventListener('click',async()=>{
      run.disabled=true;
      const [name,version,sha256]=select.value.split('|');
      const prompt=`按冻结流程「${name}」处理当前工作区`;
      try {
        const job=await api('/api/tasks',{prompt,policy:'ask',
          workflow:{name,version:Number(version),sha256},second_review:box.checked,
          adaptive_routing:adaptiveBox.checked});
        state.taskId=job.id; state.latestJob=job; state.base=[{role:'user',content:job.prompt}];
        adoptGoal(job); if(isViewedJob(job))renderJob(job); setBusy(true); poll(job.id);
        state.config=await api('/api/config').catch(()=>state.config); await renderRepeatable();
      } catch(error) { toast(error.message); }
      finally { run.disabled=false; }
    });
    controls.append(select,second,adaptiveLbl,run); panel.append(controls);
  }
  for(const item of rows.slice(0,6)) {
    const workflow=item.workflow||{}, summary=item.material_summary||{};
    const status=item.status==='needs_review'?'待核对':item.status==='completed'?'已完成':(item.status||'执行中');
    const card=node('div','repeat-run');
    card.append(node('p','',`${workflow.name||'workflow'} v${workflow.version??'?'} · ${status}`));
    if(item.prompt)card.append(node('p','muted',item.prompt));
    const stages=(item.stages||[]).map(stage=>`${stage.stage}:${stage.model||'—'}`).join(' · ');
    if(stages)card.append(node('p','muted',stages));
    const rd=item.role_decision;
    if(rd&&rd.decisions){
      const box=node('div','role-decision-box');
      const parts=[];
      for(const r of ['teacher','student','reviewer']){
        const d=rd.decisions[r];
        if(d&&d.selected){
          const meta=d.selected_meta||{};
          const dep=meta.model_id?`@${meta.endpoint_origin||'?'}#${String(meta.deployment_fingerprint||'').slice(0,8)}`:'';
          parts.push(`${r}→${d.selected}${dep}(${d.reason||'ok'})`);
        }
      }
      if(parts.length)box.append(node('p','','路由：'+parts.join('；')));
      if(rd.teacher_needed===false)box.append(node('p','muted','跳过 Teacher：'+ (rd.teacher_skip_reason||'已准入')));
      card.append(box);
    }
    const ad=item.adaptive_summary;
    if(ad&&ad.adaptive_routing){
      const abox=node('div','adaptive-meta');
      abox.append(node('p','',`自适应路径：${ad.adaptive_route||'—'} · 模型：${ad.selected_model||'—'}${ad.teacher_skipped?' · 已跳过 Teacher':' · 使用 Teacher'}`));
      const tInfo=ad.teaching_active?`教学经验 T v${ad.teaching_version||'?'} (${String(ad.injected_teaching_sha256||'未注入').slice(0,10)})`:'教学经验 T 未启用';
      const gInfo=ad.guard_rules_active?`守卫规则 G v${ad.guard_rules_version||'?'} (${String(ad.guard_rules_sha256||'').slice(0,10)})`:'守卫规则 G 未启用';
      abox.append(node('p','muted',`${tInfo} · ${gInfo}`));
      const hitDraft=(ad.draft_hit_rules||[]).length?`首稿命中：${ad.draft_hit_rules.join(',')}`:'首稿未命中违规';
      const hitRecheck=(ad.recheck_hit_rules||[]).length?` · 复检命中：${ad.recheck_hit_rules.join(',')}`:'';
      const toolTxt=ad.native_tool_attempted?` · 原生重试工具调用 ${ad.native_tool_calls||0} 次`:'';
      abox.append(node('p','muted',`${hitDraft}${hitRecheck}${toolTxt}`));
      const pst=ad.per_stage_tokens||{};
      const dt=pst.draft?(pst.draft.input_tokens??'null')+'/'+(pst.draft.output_tokens??'null'):'—';
      const nt=pst.native_retry?(pst.native_retry.input_tokens??'null')+'/'+(pst.native_retry.output_tokens??'null'):'—';
      abox.append(node('p','muted',`分阶段 Token：首稿=${dt} · 原生重试=${nt}`));
      card.append(abox);
    }
    const tokens=item.usage_reported?`Token ${item.input_tokens??'null'}/${item.output_tokens??'null'}`:'Token 未报告';
    if(summary && (summary.archived!=null || summary.duplicates!=null || summary.held!=null))
      card.append(node('p','muted',`归档 ${summary.archived||0} · 重复 ${summary.duplicates||0} · 待核对 ${summary.held||0}`));
    card.append(node('p','muted',`${Math.round((item.duration_ms||0)/1000)}秒 · ${tokens}`));
    const fbBar=node('div','feedback-bar');
    const fb=item.feedback;
    const fbMap={passed:'已验收通过',corrected:'已标记需纠正',failed:'已标记失败'};
    const fbLabel=node('span','muted small',fb?`反馈：${fbMap[fb.verdict]||fb.verdict}${fb.deduplicated?'（已去重）':fb.corrected?'（已更正）':''}`:'未收到人工验收反馈（不自动记为 Student 通过）');
    fbBar.append(fbLabel);
    if(item.run_id && (item.student_registry_id || rd?.decisions?.student?.selected)){
      const sendFb=async(verdict)=>{
        try{
          const res=await api(`/api/workflows/runs/${encodeURIComponent(item.run_id)}/feedback`,{verdict});
          state.config=await api('/api/config').catch(()=>state.config);
          await renderRepeatable();
          toast(res.feedback?.deduplicated?'该运行验收反馈已去重，未重复计数。':(res.feedback?.corrected?'已更新验收反馈结果（未重复计数）。':'已记录独立验收反馈。'));
        }catch(error){toast(error.message);}
      };
      const passBtn=node('button','secondary-button btn-feedback-pass','验收通过');
      passBtn.type='button'; passBtn.addEventListener('click',()=>sendFb('passed'));
      const corrBtn=node('button','secondary-button btn-feedback-correct','需要纠正');
      corrBtn.type='button'; corrBtn.addEventListener('click',()=>sendFb('corrected'));
      fbBar.append(passBtn,corrBtn);
    }
    card.append(fbBar);
    panel.append(card);
  }
  const assets=state.config?.workflow_assets||{};
  const allAssets=[
    ...(assets.teaching||[]).map(a=>({kind:'teaching',row:a})),
    ...(assets.guard_rules||[]).map(a=>({kind:'guard_rules',row:a})),
  ];
  if(allAssets.length){
    const assetSec=node('div','asset-list');
    assetSec.append(node('strong','','教学与守卫资产'));
    for(const {kind,row:a} of allAssets.slice(0,12)){
      const line=node('div','repeat-run asset-item');
      const kindLabel=kind==='teaching'?'教学经验 T':'守卫规则 G';
      const sha=String(a.rendered_sha256||a.rules_sha256||a.package_sha256||'').slice(0,10);
      line.append(node('span','',`${kindLabel} · ${a.task_signature} v${a.version} · ${a.student_model||'—'} · 状态=${a.status}${a.published?'(已发布)':''} · 复验=${a.revalidation_status||'valid'} · #${sha||'—'}`));
      const act=async(action)=>{
        try{
          await api('/api/workflows/assets/action',{asset_kind:kind,action,task_signature:a.task_signature,version:a.version,student_model:a.student_model||'',student_deployment_fingerprint:a.student_deployment_fingerprint||''});
          state.config=await api('/api/config').catch(()=>state.config);
          await renderRepeatable();
          toast(`资产操作已完成：${action}`);
        }catch(error){toast(error.message);}
      };
      const btns=node('span','feedback-bar');
      for(const [action,label] of [['publish','发布'],['rollback','回滚此版'],['revoke','撤销']]){
        const b=node('button','secondary-button',label); b.type='button';
        b.addEventListener('click',()=>act(action)); btns.append(b);
      }
      line.append(btns); assetSec.append(line);
    }
    panel.append(assetSec);
  }
  panel.classList.remove('hidden');
}
async function renderPending() {
  const panel=$('pending'), list=$('pending-list');
  const items=(state.config?.pending_requirements||[]);
  if(!items.length) { panel.classList.add('hidden'); list.replaceChildren(); return; }
  list.replaceChildren(...items.map(item=>{
    const row=node('div','recovery-item'), text=node('div','recovery-text');
    text.append(node('strong','',item.prompt||'新要求'));
    text.append(node('small','','执行中提交 · 已保留，应用后按新要求执行'));
    const button=node('button','primary-button','应用新要求');
    button.addEventListener('click',async()=>{
      button.disabled=true;
      try {
        const job=await api('/api/tasks',{pending_id:item.id});
        state.taskId=job.id; state.latestJob=job;
        if(isViewedJob(job)) { state.base=[{role:'user',content:job.prompt}]; renderJob(job); }
        setBusy(true); poll(job.id);
        state.config=await api('/api/config'); await renderPending();
        toast('已应用新要求。');
      } catch(error) { button.disabled=false; toast(error.message); }
    });
    row.append(text,button); return row;
  }));
  panel.classList.remove('hidden');
}
async function renderRecovery() {
  const panel=$('recovery'), list=$('recovery-list');
  const ids=(state.config?.recoverable_tasks||[]).slice(0,10);
  if(!ids.length) { panel.classList.add('hidden'); list.replaceChildren(); return; }
  const details=(await Promise.all(ids.map(id=>api(`/api/tasks/${id}`).catch(()=>null)))).filter(job=>job&&!job.resumed_by);
  if(!details.length) { panel.classList.add('hidden'); list.replaceChildren(); return; }
  const rows=details.map(job=>{
    const row=node('div','recovery-item'), text=node('div','recovery-text');
    text.append(node('strong','',job.prompt||'中断的任务'));
    const expired=job.expired_approval, recovery=job.recovery;
    const label=op=>`${op.name||'操作'} ${op.path||''}`.trim();
    let stateText=(job.status==='stopped'?'已中断':'未完成');
    if(expired) stateText+=` · 原审批已失效：${expired.name||'操作'}`;
    if(recovery?.status==='effect_confirmed') {
      const done=(recovery.operations||[]).filter(op=>op.status==='completed').map(label).join('、');
      stateText+=` · 已记录完成：${done||'写入'}（继续时不会重复执行）`;
    } else if(recovery?.status==='needs_review') {
      const pending=(recovery.operations||[]).filter(op=>op.status!=='completed').map(label).join('、');
      stateText+=` · 待核对：${pending||'未决操作'}`;
    }
    text.append(node('small','',stateText));
    if(recovery?.next_step) text.append(node('small','',recovery.next_step));
    const button=node('button','secondary-button','继续任务');
    button.addEventListener('click',async()=>{
      button.disabled=true;
      try {
        const resumed=await api(`/api/tasks/${job.id}/resume`,{});
        state.taskId=resumed.id; state.latestJob=resumed;
        if(isViewedJob(resumed)) { state.base=[{role:'user',content:resumed.prompt}]; renderJob(resumed); }
        setBusy(true); poll(resumed.id);
        state.config=await api('/api/config'); await renderRecovery();
        toast('已继续任务；写入类操作会重新审批。');
      } catch(error) { button.disabled=false; toast(error.message); }
    });
    row.append(text,button); return row;
  });
  list.replaceChildren(...rows); panel.classList.remove('hidden');
}
function isViewedJob(job) { const b=job.binding; return b?b.goal_id===state.goalId&&b.task_id===state.nodeId&&b.mode===state.mode:!state.goalId; }
function baseForRun(messages,prompt) {
  for(let i=messages.length-1;i>=0;i--)if(messages[i].role==='user'&&messages[i].content===prompt)return messages.slice(0,i+1);
  return [...messages,{role:'user',content:prompt}];
}
function adoptGoal(job) {
  if(job.binding?.mode==='assistant'&&job.binding.goal_id&&!state.goalId&&job.session_id===state.sessionId) {
    state.goalId=job.binding.goal_id; state.nodeId=''; state.mode='assistant';
  }
}
async function send() {
  if(state.busy||state.switching||state.switchingWorkspace||state.initializing||state.uploading||state.savingCooperation||state.savingSharing)return;
  const attachments=state.drafts.get(draftKey())||[];
  const prompt=$('prompt').value.trim()||(attachments.length?'请查看这些附件，先概括内容，不自动创建目标或执行任务。':''); if(!prompt)return;
  if(!state.config.configured){openModelSettings();return toast('请先完成模型设置。');}
  state.base=[...state.messages,{role:'user',content:prompt,attachments}]; setBusy(true);
  showMessages([...state.messages,{role:'user',content:state.config.privacy?.enabled?'消息已提交，正在执行隐私检查…':prompt,attachments},{role:'assistant',content:'请求正在提交…',pending:true}]); $('run-error').classList.add('hidden');
  try {
    const job=await api('/api/tasks',{prompt,goal_id:state.goalId,node_id:'',mode:'assistant',session_id:state.sessionId,policy:'ask',cooperation:state.cooperation,attachments:attachments.map(f=>f.id),max_steps:state.config.recommended_steps||20});
    state.drafts.delete(draftKey()); renderComposerTools();
    state.taskId=job.id; state.latestJob=job; $('prompt').value=''; adoptGoal(job); if(isViewedJob(job))renderJob(job); poll(job.id);
  } catch(error) { setBusy(false); showMessages(state.messages); toast(error.message); }
}
async function poll(id,failures=0) {
  if(state.taskId!==id)return;
  try {
    const job=await api(`/api/tasks/${id}`); if(state.taskId!==id)return;
    renderConnection(); state.latestJob=job; adoptGoal(job); if(isViewedJob(job))renderJob(job);
    if(state.tree)await refreshTree().catch(error=>toast(error.message));
    if(['completed','failed','stopped'].includes(job.status)) {
      const wasBusy=state.busy;
      setBusy(false); await refreshSessions().catch(error=>toast(error.message));
      if(wasBusy) { state.config=await api('/api/config').catch(()=>state.config); await renderPending(); await renderRecovery(); renderRepeatable(); renderRepeatHub(); }
    }
    else setTimeout(()=>poll(id),1000);
  } catch(error) {
    if(state.taskId!==id)return; const attempts=failures+1;
    if(attempts<5) { $('connection').textContent=`连接中断 · 正在重试 ${attempts}/4`; setTimeout(()=>poll(id,attempts),Math.min(1000*2**failures,8000)); }
    else { $('connection').textContent='连接中断 · 自动重试已停止，请刷新页面'; toast(error.message); }
  }
}
function pendingAnswer(events) {
  events=(events||[]).filter(e=>!e.delegated_run_id);
  const boundary=events.map(e=>e.event==='model_requested'||(e.event==='model_transport'&&e.stream_reset===true)).lastIndexOf(true);
  return events.slice(boundary+1).filter(e=>e.event==='model_delta').map(e=>e.text||'').join('');
}
function isPrivacyDenied(job) {
  return job.outcome?.code==='privacy_denied'||job.stop_reason==='privacy_denied'||/Privacy policy blocked operation:/.test(job.error||job.answer||'');
}
function modelErrorText(job) {
  if(isPrivacyDenied(job))return '隐私策略已阻止外发\n\n'+(job.outcome?.action||'当前内容或来源等级不允许发送到此服务。已保留任务状态，没有自动切换模型。公开任务可新建对话，敏感任务需要符合要求的本地处理环境。');
  if(!job.error)return '';
  if(job.outcome?.code==='model_stream_interrupted'||/Incomplete SSE response/.test(job.error))
    return '模型回复流中断，未收到完整结果。残缺工具调用未执行，已完成操作已保留，可以继续当前会话。';
  return job.error;
}
function renderJob(job) {
  state.job=job; if(job.session_id)state.sessionId=job.session_id;
  // The host receipt, including its redacted prompt, is authoritative. Never
  // keep echoing a credential from the optimistic local submission after it.
  state.base=state.base.map((m,i)=>i===state.base.length-1&&m.role==='user'&&typeof job.prompt==='string'?{...m,content:job.prompt}:m);
  const done=['completed','failed','stopped'].includes(job.status), messages=[...state.base];
  if(job.answer&&!isPrivacyDenied(job))messages.push({role:'assistant',content:job.answer,activity:job});
  const errorText=modelErrorText(job);
  if(errorText)messages.push({role:'assistant',content:errorText,error:true,activity:job.answer&&!isPrivacyDenied(job)?null:job});
  if(!done) {
    const partial=pendingAnswer(job.events);
    messages.push({role:'assistant',content:partial,pending:true,activity:job});
  }
  state.messages=messages.filter(m=>!m.pending); showMessages(messages);
  $('session-badge').textContent=globalThis.GoalTreeProgress?GoalTreeProgress.describe(job).label:(done?'已结束':'等待响应');
  $('run-error').classList.toggle('hidden',!errorText); $('run-error').textContent=errorText;
  renderApproval(job.approval);
  renderWorkflowContinue(job);
}
function renderWorkflowContinue(job) {
  const panel=$('workflow-continue'), button=$('workflow-continue-button');
  if(!panel||!button)return;
  const w=job.workflow_summary||{};
  const show=job.status==='failed'&&w.manifest&&w.manifest.submitted===false&&!job.resumed_by;
  panel.classList.toggle('hidden',!show);
  if(!show)return;
  const plan=job.workflow_plan;
  if(!plan) {
    $('workflow-continue-text').textContent='该历史任务没有持久化计划，不能自动续跑；请核对现有文件后重新运行。';
    button.classList.add('hidden');
    return;
  }
  button.classList.remove('hidden');
  $('workflow-continue-text').textContent=`继续原计划 ${plan.plan_id}，只补缺失文件；已有相同文件不会重复写入，写入仍会重新审批。`;
  button.disabled=false;
  button.onclick=async()=>{
    button.disabled=true;
    try {
      const resumed=await api(`/api/tasks/${job.id}/resume`,{});
      state.taskId=resumed.id; state.latestJob=resumed;
      if(isViewedJob(resumed)){state.base=[{role:'user',content:resumed.prompt}];renderJob(resumed);}
      setBusy(true); poll(resumed.id);
      toast('已继续原计划；写入类操作会重新审批。');
    } catch(error) { button.disabled=false; toast(error.message); }
  };
}
function activityCard(job) {
  const progress=GoalTreeProgress.describe(job),card=node('details','run-progress'+(progress.done?' finished':''));
  card.open=state.activityOpen.get(job.id)??!progress.done;
  const summary=node('summary');summary.append(node('span','progress-label',progress.label),node('small','progress-elapsed',`总耗时 ${progress.elapsedSeconds}秒`));
  summary.addEventListener('click',()=>state.activityOpen.set(job.id,!card.open));
  card.append(summary,node('p','progress-detail',progress.detail));
  if(progress.entries.length) {
    const list=node('ol','progress-steps');
    for(const entry of progress.entries)list.append(node('li',entry.kind,entry.text));
    card.append(list);
  }
  const repeat=(state.config?.repeatable||[]).find(item=>item.prompt&&job.prompt&&item.prompt.slice(0,300)===job.prompt.slice(0,300));
  if(repeat) {
    const workflow=repeat.workflow||{}, status=repeat.status==='needs_review'?'待核对':repeat.status==='completed'?'已完成':(repeat.status||'执行中');
    const models=(repeat.stages||[]).map(stage=>`${stage.stage}: ${stage.model||'—'}`).join('；');
    const tokens=repeat.usage_reported?`${repeat.input_tokens} 输入 / ${repeat.output_tokens} 输出 Token`:'Token 未报告';
    card.append(node('p','progress-detail',`流程 ${workflow.name||'workflow'} v${workflow.version??'?'} · ${status} · ${Math.round((repeat.duration_ms||0)/1000)}秒 · ${tokens}`));
    if(models)card.append(node('p','progress-detail',models));
  }
  if(job.workflow_summary) {
    const w=job.workflow_summary;
    if(w.family==='retail_after_sales') {
      const rules=w.rules||{}, escalation=w.escalation||{};
      card.append(node('p','progress-detail',`流程 v${w.version} · ${String(w.sha256||'').slice(0,12)} · 规则 ${rules.version||''}/${String(rules.sha256||'').slice(0,12)} · 逐项 ${w.items||0} · 暂缓 ${w.held||0}`));
      if(rules.line_selection)card.append(node('p','progress-detail',`重复 SKU 处理 ${rules.line_selection}`));
      const roles=w.roles||{};
      if(roles.mode)card.append(node('p','progress-detail',`角色 ${roles.mode} · Teacher ${roles.teacher||'—'} · Worker ${roles.worker||'—'}`));
      const calls=(w.calls||[]).filter(call=>call.model&&!String(call.model).startsWith('engine:'))
        .map(call=>`${call.stage}${call.role?'/'+call.role:''}: ${call.requested_model||call.model}${call.response_model?' → '+call.response_model:''}`).join('；');
      if(calls)card.append(node('p','progress-detail',`模型调用 ${calls}`));
      card.append(node('p','progress-detail',`升级 ${escalation.used?('已使用 · '+(escalation.reason||'')):'未使用（主模型提取通过）'}`));
      for(const item of (w.reviews||[]).slice(0,12))
        card.append(node('p','progress-detail',`${item.key} · ${item.decision} · ${item.reason||''} · 数量 ${item.quantity} · ${item.refund_pence||0} 便士 · 行 ${item.line_no||0} · ${(item.evidence||[]).join(' , ')}`));
      if(w.input_tokens!=null)card.append(node('p','progress-detail',`Token ${w.input_tokens} 输入 / ${w.output_tokens} 输出`));
    } else if(w.executable_kind==='compiled_workflow_v1') {
      const audit=w.audit_summary||{}, roles=w.roles||{};
      card.append(node('p','progress-detail',`编译流程 v${w.version} · ${w.family||''} · 规格 ${String(w.spec_sha256||w.sha256||'').slice(0,12)} · ${w.status||''}`));
      if(roles.mode)card.append(node('p','progress-detail',`角色 ${roles.mode} · Teacher ${roles.teacher||'—'} · Worker ${roles.worker||'—'}`));
      card.append(node('p','progress-detail',`L1–L4 审计 · 触发 ${audit.triggers??0} · 复核 ${audit.audits_run??0} · Teacher 覆盖纠偏 ${audit.overrides??0}`));
      if(w.status==='drift_detected')card.append(node('p','progress-detail',`策略/规格漂移 ${(w.changed_files||[]).join(' , ')||w.reason||''}`));
      for(const t of (w.trace||[]).filter(t=>t.stage==='semantic_audit').slice(0,8))
        card.append(node('p','progress-detail',`审计 ${t.item_id||''} · [${(t.layers||[]).join(',')}] · ${t.verdict||''}${t.audit_reason?' · '+t.audit_reason:''}`));
      if(w.input_tokens!=null)card.append(node('p','progress-detail',`Token ${w.input_tokens} 输入 / ${w.output_tokens} 输出`));
      for(const item of (w.writes||[]).slice(0,8))
        card.append(node('p','progress-detail',`写入 ${item.path||''} · ${item.status||''}`));
    } else {
      const sources=Object.entries(w.decision_sources||{}).map(([k,v])=>`${k}:${v}`).join(' · ');
      card.append(node('p','progress-detail',`冻结流程 v${w.version} · ${w.sha256?.slice(0,12)||''} · 归档 ${w.archived} · 重复 ${w.duplicates} · 待核对 ${w.held} · ${Math.round((w.duration_ms||0)/1000)}秒`));
      if(w.plan_id)card.append(node('p','progress-detail',`批次计划 ${String(w.plan_id).slice(0,19)} · ${w.resume_of?'续跑原计划':'新建计划'}${w.resume_of?` · 本次补写 ${w.written_files||0} 个文件 · 模型调用 ${w.model_calls||0} 次`:''}`));
      if(w.delivery) {
        const d=w.delivery;
        card.append(node('p','progress-detail',`实际交付 已落盘 ${d.landed} · 新写入 ${d.written} · 已存在核对 ${d.existing_verified} · 拒绝 ${d.rejected} · 失败 ${d.failed} · 尚未尝试 ${d.not_attempted} · 冲突 ${d.conflicts}`));
      }
      if(w.manifest) {
        const labels={committed:'已提交',existing_verified:'已存在且核对',rejected:'本轮被拒绝',failed:'写入失败',not_attempted:'尚未尝试',conflict:'冲突未提交'};
        const m=w.manifest;
        card.append(node('p','progress-detail',`清单 ${m.submitted?'已提交':(labels[m.status]||m.status||'未提交')}${m.previous_present?' · 保留旧清单':''}${m.error?' · '+m.error:''}`));
      }
      if(sources)card.append(node('p','progress-detail',`判断来源 ${sources}`));
      if(w.input_tokens!=null)card.append(node('p','progress-detail',`Token ${w.input_tokens} 输入 / ${w.output_tokens} 输出`));
      for(const item of (w.materials||[]).filter(item=>item.status==='held').slice(0,8))
        card.append(node('p','progress-detail',`待核对 ${item.source} · ${item.reason||''} · ${item.evidence||item.note||'无证据'}${item.second?' · 二次判定：'+(item.second.result||''):''}`));
      const deliveryLabels={existing_verified:'已存在且核对，未重复写入',rejected:'被拒绝',failed:'写入失败',not_attempted:'尚未尝试',conflict:'内容冲突，已保留现有文件'};
      for(const item of (w.materials||[]).filter(item=>item.status==='archived'&&item.delivery&&item.delivery!=='committed').slice(0,8))
        card.append(node('p','progress-detail',`归档 ${item.source} → ${item.archive_path||''} · ${deliveryLabels[item.delivery]||item.delivery}`));
      for(const item of (w.materials||[]).filter(item=>item.status==='duplicate'&&item.main_landed!==undefined).slice(0,8))
        card.append(node('p','progress-detail',`重复 ${item.source} · 主件${item.main_landed?'已落盘':'未落盘'}`));
      if(w.writes?.length) {
        const bad=w.writes.filter(item=>!['committed','existing_verified'].includes(item.status));
        if(bad.length)card.append(node('p','progress-detail',`未完成：${bad.map(item=>item.path+'（'+(item.error||item.status)+'）').join('；')}`));
      } else if(w.failures?.length) card.append(node('p','progress-detail',`写入未完成：${w.failures.map(item=>item.path+'（'+(item.error||item.status)+'）').join('；')}`));
    }
  }
  return card;
}
const toolNames={write_file:'写入文件',patch_file:'修改文件',apply_changes:'应用修改',run_shell:'运行命令',confirm_task:'确认任务验收',rewind_changes:'撤销修改'};
function approvalContent(approval) {
  let args=approval.args||{}, task=args.task||args;
  if(typeof args.proposal==='string'){try{task=JSON.parse(args.proposal);}catch{task={description:'提议格式尚未通过校验，请核对原始参数。'};}}
  if(!task||typeof task!=='object'||Array.isArray(task))task={description:'请核对原始参数。'};
  const blocks=[];
  if(args.step)blocks.push(`步骤 ${args.step} / ${args.total}`);
  if(task.title)blocks.push('### '+task.title);
  for(const [key,label] of [['description','说明'],['constraints','边界'],['acceptance','验收条件'],['instruction','执行要求']])if(typeof task[key]==='string'&&task[key])blocks.push('**'+label+'**\n\n'+task[key]);
  if(Array.isArray(args.stages))blocks.push('**阶段安排**\n\n'+args.stages.map(s=>'- '+s).join('\n'));
  if(Array.isArray(args.proposal))for(const step of args.proposal)blocks.push((step.parent_id?'#### ':'### ')+step.title+'\n\n'+(step.description||''));
  if(args.path)blocks.push('**文件**\n\n`'+String(args.path).replaceAll('`','')+'`');
  if(args.command)blocks.push('**将执行的命令**\n\n'+String(args.command).split('\n').map(s=>'    '+s).join('\n'));
  if(typeof args.content==='string') {
    const content=args.content.slice(0,12000);
    blocks.push('**拟写入内容**\n\n'+(/\.(md|markdown)$/i.test(args.path||'')?content:content.split('\n').map(s=>'    '+s).join('\n')));
    if(args.content.length>12000)blocks.push('预览已截断，完整内容请展开原始参数核对。');
  }
  for(const [key,label] of [['old_text','待替换原文'],['new_text','替换后内容']])if(typeof args[key]==='string') {
    blocks.push('**'+label+'**\n\n'+args[key].slice(0,12000).split('\n').map(s=>'    '+s).join('\n'));
    if(args[key].length>12000)blocks.push('预览已截断，完整内容请展开原始参数核对。');
  }
  if(typeof args.reason==='string')blocks.push('**验收依据**\n\n'+args.reason);
  if(approval.name==='confirm_task'&&Array.isArray(args.tasks)) {
    blocks.push('**本次验收范围（系统读取的实际节点）**');
    for(const item of args.tasks)blocks.push('### '+item.title+'\n\n'+
      (item.acceptance?'验收条件：'+item.acceptance+'\n\n':'')+
      (item.progress_note?'产出说明：'+item.progress_note+'\n\n':'')+
      (item.output_preview?'实际产出：\n\n'+item.output_preview+'\n\n'+(item.output_preview_truncated?'预览已截断，请核对完整产出。\n\n':''):'')+
      '版本：'+item.revision+'；当前状态：'+(statuses[item.status]||item.status));
  }
  if(!blocks.length)blocks.push('请确认是否允许此项操作。具体参数可在下方展开核对。');
  return blocks.join('\n\n');
}
function renderApproval(approval) {
  $('approval').classList.toggle('hidden',!approval); if(!approval)return;
  $('approval-name').textContent=approval.kind&&approval.kind!=='safety'?({'planning_step':'确认规划步骤','planning_direction':'确认规划方向','implementation_task':'确认启动任务','implementation_step':'确认实现步骤'}[approval.kind]||'确认推进'):(toolNames[approval.name]||approval.name);
  const summary=$('approval-summary'),text=approvalContent(approval);
  if(globalThis.GoalTreeMarkdown)summary.innerHTML=GoalTreeMarkdown.render(text);else summary.textContent=text;
  $('approve').textContent=approval.kind?.startsWith('planning_')?'确认规划':approval.kind==='implementation_task'?'启动此任务':'允许执行';
  $('approval-args').textContent=JSON.stringify(approval.args,null,2); $('approve').disabled=false; $('deny').disabled=false;
}
async function decide(allowed) {
  const a=state.latestJob?.approval; if(!a)return; $('approve').disabled=true; $('deny').disabled=true;
  try { await api(`/api/tasks/${state.taskId}/approvals/${a.id}`,{allowed}); $('approval').classList.add('hidden'); } catch(error) { toast(error.message); }
}
const statuses={planned:'待进行',active:'进行中',blocked:'已阻塞',completed:'已完成',review:'待验收',failed:'失败',cancelled:'已取消'};
function taskStatusLabel(task) {
  if(task.context_status==='archived')return '已归档';
  if(task.validity==='stale'&&task.status==='completed')return '待复核';
  const status=task.display_status||task.status;
  return statuses[status]||status;
}
function renderTree() {
  extensionView?.changed();
  if(!state.tree)return;
  const key=JSON.stringify([state.tree.revision,state.goalId,state.nodeId,state.focusId,state.mode,state.busy,state.latestJob?.id,state.latestJob?isViewedJob(state.latestJob):null]);
  if(key===state.treeRenderKey)return; state.treeRenderKey=key; paintTree();
}
function paintTree() {
  const list=$('goals'); list.replaceChildren();
  for(const g of Object.values(state.tree.goals).sort((a,b)=>a.created_at.localeCompare(b.created_at))) {
    const b=node('button',`goal-item${g.id===state.goalId?' selected':''}`,g.title); b.dataset.goalId=g.id;
    b.addEventListener('click',()=>selectNode(g.id).catch(e=>toast(e.message))); list.append(b);
  }
  if(!Object.keys(state.tree.goals).length)list.append(node('p','muted small','暂无目标'));
  $('return-active').classList.toggle('hidden',!state.busy||!state.latestJob||isViewedJob(state.latestJob));
  const goal=state.tree.goals[state.goalId], tree=$('task-tree'); tree.replaceChildren();
  $('conversation-title').textContent=goal?.title||'新对话';
  const tasks=Object.values(state.tree.tasks).filter(t=>t.goal_id===state.goalId).sort((a,b)=>a.created_at.localeCompare(b.created_at));
  $('tree-count').textContent=tasks.length?String(tasks.length):'';
  if(globalThis.GoalTreeView){
    $('node-detail').classList.add('hidden');
    GoalTreeView.render({goal,tasks,events:state.tree.events||[],container:tree,scope:state.workspaceId+'|'+state.goalId,focusId:state.focusId,
      onFocus:id=>{state.focusId=id;state.treeRenderKey=null;renderTree();}});
    return;
  }
  if(!goal||!tasks.length)tree.append(node('p','muted','暂无任务'));
  else {
    const heading=node('div','tree-goal',goal.title); tree.append(heading);
    function branch(parent) {
      const ul=node('ul','tree-branches');
      for(const t of tasks.filter(t=>t.parent_id===parent)) {
        const li=node('li'), button=node('button',`tree-node${state.focusId===t.id?' selected':''}`); button.dataset.nodeId=t.id;
        const status=t.display_status||t.status, progress=t.rollup;
        const label=taskStatusLabel(t);
        const badge=node('small','',label+(progress?.total?' · '+progress.completed+'/'+progress.total:''));
        if(progress)badge.title=`${progress.completed}/${progress.total} 个子任务已有效验收；${progress.review} 个待验收；${progress.excluded} 个已归档或取消`;
        button.append(node('span',`tree-dot ${status}`),node('strong','',t.title),badge);
        button.addEventListener('click',()=>{state.focusId=state.focusId===t.id?'':t.id;renderTree();});
        li.append(button); if(tasks.some(x=>x.parent_id===t.id))li.append(branch(t.id)); ul.append(li);
      }
      return ul;
    }
    tree.append(branch(''));
  }
  const detail=$('node-detail'), item=state.tree.tasks[state.focusId]; detail.replaceChildren(); detail.classList.toggle('hidden',!item||item.goal_id!==state.goalId);
  if(item&&item.goal_id===state.goalId) {
    detail.append(node('strong','',item.title));
    if(item.rollup) {
      const p=item.rollup;
      detail.append(node('p','',`子任务：${p.completed}/${p.total} 已有效验收，${p.review} 待验收，${p.active} 进行中，${p.blocked+p.failed} 阻塞或失败。`));
      if(p.excluded)detail.append(node('p','muted',`${p.excluded} 个已归档或取消的子任务不计入当前范围。`));
      if(p.display_status==='review')detail.append(node('p','muted','子任务和阶段自身仍需完成相应验收；状态汇总不会自动批准验收。'));
    }
    for(const value of [item.description,item.acceptance&&'验收：'+item.acceptance,item.constraints&&'约束：'+item.constraints])if(value)detail.append(node('p','',value));
    if(item.progress_note&&!(item.status==='planned'&&item.validity==='stale'))detail.append(node('p','', '进展：'+item.progress_note));
    if(item.validity==='stale')detail.append(node('p','muted','任务要求已更新；历史结论需要按当前要求核对。'));
    if(item.depends_on.length)detail.append(node('p','muted','依赖：'+item.depends_on.map(id=>state.tree.tasks[id]?.title||id).join('、')));
  }
}
async function selectNode(goalId,nodeId='',mode='assistant') {
  if(state.savingSharing)return toast('请等待记忆互联设置保存。');
  const epoch=++state.scopeEpoch; state.switching=true; $('send').disabled=true; $('prompt').disabled=true;
  $('new-session').disabled=true;
  renderComposerTools();
  try {
    const context=await api(`/api/tree/context?goal_id=${encodeURIComponent(goalId)}&node_id=${encodeURIComponent(nodeId)}&mode=${mode}`);
    if(epoch!==state.scopeEpoch)return;
    const result=await api('/api/tree',{action:'select',goal_id:goalId,task_id:nodeId}); if(epoch!==state.scopeEpoch)return;
    state.tree=result.tree; state.goalId=goalId; state.nodeId=nodeId; state.focusId=''; state.mode=mode; state.sessionId=context.session_id;
    state.messages=context.messages; state.base=[...context.messages]; state.job=null;
    state.cooperation=context.cooperation||{planning:'balanced',implementation:'balanced'};
    state.memorySharing=context.memory_sharing||{enabled:false,revision:0};
    if(state.config?.attachments) { $('cooperation-panel').classList.add('hidden');$('cooperation-toggle').setAttribute('aria-expanded','false'); }
    $('conversation-title').textContent=context.node.title; $('prompt').value=''; $('session-badge').textContent='';
    $('approval').classList.add('hidden'); $('run-error').classList.add('hidden'); showMessages(state.messages); renderTree();
    if(state.busy&&state.latestJob&&isViewedJob(state.latestJob)) {
      state.base=baseForRun(context.messages,state.latestJob.prompt); renderJob(state.latestJob);
    }
  } finally { if(epoch===state.scopeEpoch) {state.switching=false;$('prompt').disabled=state.initializing;$('send').disabled=state.busy||state.initializing;$('new-session').disabled=state.busy||state.initializing;renderComposerTools();} }
}

function renderComposerTools() {
  if(!state.config?.attachments)return;
  const locked=state.busy||state.switching||state.switchingWorkspace||state.initializing||!!state.uploading||state.savingCooperation||state.savingSharing;
  $('workspace-select').disabled=locked||!state.config.workspace_switching;
  $('goals').inert=state.switchingWorkspace||state.initializing||state.switching||state.savingSharing;
  for(const id of ['add-attachment','cooperation-toggle','save-cooperation','attachment-input','memory-sharing-toggle'])$(id).disabled=locked;
  $('memory-sharing-toggle').textContent=state.savingSharing?'正在保存…':`记忆互联 · ${state.memorySharing.enabled?'开启':'关闭'}`;
  $('memory-sharing-toggle').setAttribute('aria-pressed',String(state.memorySharing.enabled));
  for(const input of $('cooperation-panel').querySelectorAll('input'))input.disabled=locked;
  $('send').disabled=locked; $('new-session').disabled=locked;
  const labels={step:'逐步',balanced:'适中',autonomous:'自主'};
  $('cooperation-toggle').textContent=`规划 ${labels[state.cooperation.planning]} · 实现 ${labels[state.cooperation.implementation]}`;
  const list=$('attachment-drafts');list.replaceChildren();
  for(const file of state.drafts.get(draftKey())||[]) {
    const chip=node('div','attachment-chip');
    if(file.mime.startsWith('image/')) {
      const img=node('img','attachment-thumbnail');img.src=`/api/attachments/${encodeURIComponent(file.id)}?goal_id=${encodeURIComponent(state.goalId)}&session_id=${encodeURIComponent(state.sessionId)}&workspace_id=${encodeURIComponent(state.workspaceId)}`;img.alt=file.name;chip.append(img);
    }
    chip.append(node('span','',file.name));
    const remove=node('button','attachment-remove','×');remove.type='button';remove.setAttribute('aria-label','移除附件 '+file.name);remove.disabled=locked;
    remove.addEventListener('click',()=>{state.drafts.set(draftKey(),(state.drafts.get(draftKey())||[]).filter(f=>f.id!==file.id));renderComposerTools();});chip.append(remove);list.append(chip);
  }
  if(state.uploading)list.append(node('span','muted small','正在读取附件…'));
}

async function addAttachments(files) {
  if(state.busy||state.switching||state.switchingWorkspace||state.initializing||state.uploading)return;
  const owner=state.sessionId, goal=state.goalId, epoch=state.scopeEpoch, workspace=state.workspaceId, csrf=state.config.csrf;
  const key=draftKey(owner,workspace);
  const selected=Array.from(files);
  if((state.drafts.get(key)||[]).length+selected.length>4)return toast('每条消息最多4个附件。');
  state.uploading++;renderComposerTools();
  try {
    for(const file of selected) {
      if(file.size>state.config.attachments.max_bytes)throw new Error('单个附件不能超过5MB。');
      if(/\.(png|jpe?g|webp)$/i.test(file.name)&&!state.config.attachments.image_input)throw new Error('当前模型未启用图片理解，不能发送图片。');
      const data=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(String(r.result).split(',')[1]);r.onerror=()=>reject(new Error('文件读取失败'));r.readAsDataURL(file);});
      const result=await api('/api/attachments',{name:file.name,data,goal_id:goal,session_id:owner},{workspaceId:workspace,csrf});
      state.drafts.set(key,[...(state.drafts.get(key)||[]),result]);
    }
    if(epoch!==state.scopeEpoch)toast('附件已保留在原对话，未带入当前目标。');
  } catch(error) {toast(error.message);}
  finally {state.uploading--;$('attachment-input').value='';renderComposerTools();}
}

async function saveCooperation() {
  if(state.busy||state.switching||state.switchingWorkspace||state.initializing||state.savingCooperation)return;
  const settings={planning:document.querySelector('input[name="planning"]:checked').value,implementation:document.querySelector('input[name="implementation"]:checked').value};
  const epoch=state.scopeEpoch;
  state.savingCooperation=true;renderComposerTools();
  try {
    const result=await api('/api/cooperation',{goal_id:state.goalId,session_id:state.sessionId,cooperation:settings});
    if(epoch!==state.scopeEpoch)return;
    state.cooperation=result;$('cooperation-panel').classList.add('hidden');$('cooperation-toggle').setAttribute('aria-expanded','false');renderComposerTools();
  } catch(error) {toast(error.message);}
  finally {state.savingCooperation=false;renderComposerTools();}
}
async function toggleMemorySharing() {
  if(state.busy||state.switching||state.switchingWorkspace||state.initializing||state.savingSharing||state.uploading||state.savingCooperation)return;
  const epoch=state.scopeEpoch;
  const body={goal_id:state.goalId,session_id:state.sessionId,enabled:!state.memorySharing.enabled,revision:state.memorySharing.revision};
  state.savingSharing=true;renderComposerTools();
  try {
    const result=await api('/api/memory-sharing',body);
    if(epoch!==state.scopeEpoch)return;
    state.memorySharing=result;
    toast(result.enabled?'已开启：仅与本工作区其他已开启的对话互相参考安全记忆。':'已关闭：停止后续共享检索，已有回复和产出保留。');
  } catch(error){toast(error.message);}
  finally{state.savingSharing=false;renderComposerTools();}
}
async function newSession() {
  if(state.busy||state.switching||state.switchingWorkspace||state.initializing||state.savingSharing)return;
  const epoch=++state.scopeEpoch;
  let handedOff=false;
  state.switching=true; $('send').disabled=true; $('prompt').disabled=true; $('new-session').disabled=true;
  renderComposerTools();
  try {
    const data=await api('/api/tree',{action:'new_conversation'});
    if(epoch!==state.scopeEpoch)return;
    state.tree=data.tree;state.taskId='';state.latestJob=null;handedOff=true;await selectNode('');$('prompt').focus();
  }
  catch(e) { toast(e.message); }
  finally {if(!handedOff&&epoch===state.scopeEpoch){state.switching=false;$('send').disabled=state.busy;$('prompt').disabled=false;$('new-session').disabled=state.busy;renderComposerTools();}}
}
function renderWorkspaces() {
  const select=$('workspace-select');select.replaceChildren();
  for(const item of state.config.workspaces||[{id:'',name:state.config.workspace_name,path:state.config.workspace,available:true}]) {
    const option=node('option','',item.name);option.value=item.id;option.title=item.path;option.disabled=!item.available;select.append(option);
  }
  if(state.config.workspace_switching){const option=node('option','','＋ 打开文件夹…');option.value='__open__';select.append(option);}
  select.value=state.workspaceId;select.title=state.config.workspace;
}
async function switchWorkspace(id) {
  if(state.busy||state.initializing||state.switching||state.switchingWorkspace||state.uploading||state.savingCooperation||state.savingSharing) {
    $('workspace-select').value=state.workspaceId;return toast('请先等待当前操作结束，或停止后切换工作区。');
  }
  const fields=['workspaceId','config','tree','goalId','nodeId','focusId','sessionId','messages','base','latestJob','job','taskId','busy','cooperation','memorySharing','treeRenderKey'];
  const old=Object.fromEntries(fields.map(k=>[k,state[k]]));
  state.switchingWorkspace=true;state.switching=true;state.scopeEpoch++;renderComposerTools();
  try {
    const config=await api('/api/config',undefined,{workspaceId:id});
    state.workspaceId=config.workspace_id||'';state.config=config;
    Object.assign(state,{tree:null,goalId:'',nodeId:'',focusId:'',sessionId:'',messages:[],base:[],latestJob:null,job:null,taskId:''});
    renderWorkspaces();renderConnection();showMessages([]);
    await refreshTree();await selectNode(state.tree.selection.goal_id||'');await renderRecovery();await renderPending();
    if(config.active_id){const job=await api(`/api/tasks/${config.active_id}`);state.taskId=job.id;state.latestJob=job;setBusy(true);if(isViewedJob(job)){state.base=baseForRun(state.messages,job.prompt);renderJob(job);}poll(job.id);}
    const url=new URL(location.href);url.searchParams.set('workspace',state.workspaceId);history.replaceState(null,'',url);
  } catch(error){Object.assign(state,old);renderWorkspaces();renderConnection();showMessages(state.messages);renderTree();toast(error.message);}
  finally {state.switchingWorkspace=false;state.switching=false;renderComposerTools();}
}
async function openWorkspace(native=false) {
  if(state.switchingWorkspace)return;
  const pick=$('pick-workspace'),open=$('open-workspace-path');pick.disabled=true;open.disabled=true;
  try {
    const result=await api(native?'/api/workspaces/pick':'/api/workspaces/open',native?{}:{path:$('workspace-path').value.trim()});
    if(result.cancelled||!$('workspace-dialog').open)return;
    $('workspace-dialog').close();await switchWorkspace(result.workspace_id);
  } catch(error){toast(error.message);}
  finally {pick.disabled=false;open.disabled=false;}
}
function installControls() {
  $('workspace-select').addEventListener('change',event=>{
    if(event.target.value==='__open__'){$('workspace-select').value=state.workspaceId;$('workspace-path').value='';$('workspace-dialog').showModal();}
    else switchWorkspace(event.target.value);
  });
  $('pick-workspace').addEventListener('click',()=>openWorkspace(true));
  $('open-workspace-path').addEventListener('click',()=>openWorkspace(false));
  $('close-workspace-dialog').addEventListener('click',()=>$('workspace-dialog').close());
  $('add-attachment').addEventListener('click',()=>$('attachment-input').click());
  $('attachment-input').addEventListener('change',event=>addAttachments(event.target.files));
  $('cooperation-toggle').addEventListener('click',()=>{
    const panel=$('cooperation-panel'), opening=panel.classList.contains('hidden');
    for(const [key,value] of Object.entries(state.cooperation))document.querySelector(`input[name="${key}"][value="${value}"]`).checked=true;
    panel.classList.toggle('hidden',!opening);$('cooperation-toggle').setAttribute('aria-expanded',String(opening));
  });
  $('save-cooperation').addEventListener('click',saveCooperation);
  $('memory-sharing-toggle').addEventListener('click',toggleMemorySharing);
  document.addEventListener('keydown',e=>{if(e.key==='Escape'){$('cooperation-panel').classList.add('hidden');$('cooperation-toggle').setAttribute('aria-expanded','false');}});
  $('send').addEventListener('click',send); $('new-session').addEventListener('click',newSession);
  $('approve').addEventListener('click',()=>decide(true)); $('deny').addEventListener('click',()=>decide(false));
  $('cancel-task').addEventListener('click',async()=>{try {await api(`/api/tasks/${state.taskId}/cancel`,{});$('cancel-task').disabled=true;}catch(e){toast(e.message);}});
  $('return-active').addEventListener('click',async()=>{const b=state.latestJob?.binding;if(b)await selectNode(b.goal_id,b.task_id,b.mode).catch(e=>toast(e.message));});
  $('prompt').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send();}});
}
function modelStatus(text,error){const el=$('model-settings-status');if(!el)return;el.textContent=text||'';el.classList.toggle('error',!!error);}
let activeProbeJobId=null,probePollTimer=null;
function statusBadgeLabel(st){
  const map={verified:'已校验',unverified:'未校验',unconfigured:'未配置',disabled:'已禁用',blocked:'受阻',unsupported:'不支持',unknown:'未知',stale:'已过期'};
  return map[st]||st||'未知';
}
function badgeClass(st){
  if(st==='verified')return 'pool-badge verified';
  if(st==='blocked'||st==='unsupported')return 'pool-badge blocked';
  if(st==='stale'||st==='unconfigured')return 'pool-badge warn';
  return 'pool-badge';
}
function fillPool(pool){
  state.modelPool=pool||{};
  const list=$('pool-list');if(!list)return;
  const models=pool?.models||[];
  list.replaceChildren(...models.map(m=>{
    const card=node('div','pool-card');
    const top=node('div','pool-card-top');
    const title=node('strong','',`${m.display_name} (${m.registry_id})`);
    const badges=node('div','pool-badges');
    badges.append(node('span',badgeClass(m.status_badge),statusBadgeLabel(m.status_badge)));
    if(m.public_probe_only)badges.append(node('span','pool-badge warn','仅公开测试'));
    const keyLabel=m.auth_mode==='none'?'无认证':(m.has_key?'密钥已配置':'密钥未配置');
    badges.append(node('span','pool-badge',keyLabel));
    const lp=(m.probe_state?.last_probe)||{};
    if(lp.native_tools)badges.append(node('span',badgeClass(lp.native_tools==='verified'?'verified':'warn'),`原生工具:${lp.native_tools}`));
    if(lp.strict_json)badges.append(node('span','pool-badge',`JSON:${lp.strict_json}`));
    top.append(title,badges);
    const meta=node('div','pool-card-meta',
      `Model ID: ${m.model_id||'待配置'} · Base: ${m.base_url||'待配置'} · 角色: ${(m.allowed_roles||[]).join(',')} · 隐私: ${m.privacy_scope||'general'}`
      + (m.deployment_digest?` · Digest: ${String(m.deployment_digest).slice(0,12)}`:'')
    );
    const actions=node('div','pool-card-actions');
    const bProbe=node('button','secondary-button','测试连接');
    bProbe.type='button';bProbe.addEventListener('click',()=>startPoolProbe(m.registry_id,'probe'));
    const bCal=node('button','secondary-button','校准');
    bCal.type='button';bCal.addEventListener('click',()=>startPoolProbe(m.registry_id,'calibrate'));
    const bEdit=node('button','secondary-button','编辑');
    bEdit.type='button';bEdit.addEventListener('click',()=>openPoolEditor(m));
    const bToggle=node('button','secondary-button',m.enabled?'禁用':'启用');
    bToggle.type='button';bToggle.addEventListener('click',()=>togglePoolModel(m));
    actions.append(bProbe,bCal,bEdit,bToggle);
    if(!m.preset){
      const bDel=node('button','secondary-button','删除');
      bDel.type='button';bDel.addEventListener('click',()=>deletePoolModel(m.registry_id));
      actions.append(bDel);
    }
    card.append(top,meta,actions);
    return card;
  }));
  fillRoleSelectors(pool);
}
function fillRoleSelectors(pool){
  const models=(pool?.models)||[],rb=pool?.role_bindings||{},rt=pool?.routing||{};
  const specs=[
    {id:'role-main-select',role:'main',allowEmpty:false},
    {id:'role-teacher-select',role:'teacher',allowEmpty:true,emptyLabel:'跟随 Main'},
    {id:'role-student-select',role:'student',allowEmpty:true,emptyLabel:'按证据自动选择'},
    {id:'role-reviewer-select',role:'reviewer',allowEmpty:true,emptyLabel:'按需/跟随 Teacher'},
  ];
  for(const s of specs){
    const sel=$(s.id);if(!sel)continue;
    sel.replaceChildren();
    if(s.allowEmpty){
      const opt=document.createElement('option');opt.value='';opt.textContent=s.emptyLabel;sel.append(opt);
    }
    for(const m of models){
      if(!(m.allowed_roles||[]).includes(s.role))continue;
      const opt=document.createElement('option');opt.value=m.registry_id;
      opt.textContent=`${m.display_name} [${m.registry_id}] (${statusBadgeLabel(m.status_badge)})`;
      sel.append(opt);
    }
    sel.value=rb[s.role]||'';
  }
  if($('routing-strategy-select'))$('routing-strategy-select').value=rt.strategy||'balanced';
  if($('routing-independent-reviewer'))$('routing-independent-reviewer').checked=!!rt.require_independent_reviewer;
}
function openPoolEditor(m){
  const panel=$('pool-edit-panel');if(!panel)return;
  panel.classList.remove('hidden');
  $('pool-edit-title').textContent=m?`编辑模型：${m.display_name}`:'新增兼容模型';
  $('pool-registry-id').value=m?.registry_id||'';
  $('pool-registry-id').disabled=!!m;
  $('pool-display-name').value=m?.display_name||'';
  $('pool-provider-type').value=m?.provider_type||'openai_compatible';
  $('pool-api-format').value=m?.api_format||'chat_completions';
  $('pool-base-url').value=m?.base_url||'';
  $('pool-model-id').value=m?.model_id||'';
  $('pool-auth-mode').value=m?.auth_mode||'bearer';
  $('pool-api-key').value='';
  $('pool-api-key').placeholder=m?.has_key?'已配置（同端点留空保持）':'未配置';
  $('pool-thinking-mode').value=m?.thinking_policy?.mode||'off';
  $('pool-thinking-style').value=m?.thinking_policy?.wire_style||'auto';
  $('pool-deploy-loc').value=m?.deployment_location||'cloud';
  $('pool-privacy-scope').value=m?.privacy_scope||'general';
  $('pool-price-in').value=m?.pricing?.input_per_million??'';
  $('pool-price-out').value=m?.pricing?.output_per_million??'';
  $('pool-price-currency').value=m?.pricing?.currency||'';
  $('pool-public-only').checked=!!m?.public_probe_only;
  $('pool-clear-key').checked=false;
  const roleSet=new Set(m?.allowed_roles||['main','teacher','student','reviewer']);
  for(const cb of $('pool-allowed-roles').querySelectorAll('input[type=checkbox]'))cb.checked=roleSet.has(cb.value);
}
async function savePoolModel(){
  const roles=[...$('pool-allowed-roles').querySelectorAll('input[type=checkbox]:checked')].map(c=>c.value);
  const pIn=$('pool-price-in').value.trim(),pOut=$('pool-price-out').value.trim(),pCur=$('pool-price-currency').value.trim();
  const payload={
    registry_id:$('pool-registry-id').value.trim(),
    display_name:$('pool-display-name').value.trim(),
    provider_type:$('pool-provider-type').value,
    api_format:$('pool-api-format').value,
    base_url:$('pool-base-url').value.trim(),
    model_id:$('pool-model-id').value.trim(),
    auth_mode:$('pool-auth-mode').value,
    api_key:$('pool-api-key').value,
    clear_api_key:$('pool-clear-key').checked,
    public_probe_only:$('pool-public-only').checked,
    deployment_location:$('pool-deploy-loc').value,
    privacy_scope:$('pool-privacy-scope').value,
    thinking_policy:{mode:$('pool-thinking-mode').value,wire_style:$('pool-thinking-style').value},
    allowed_roles:roles,
    pricing:{
      input_per_million:pIn===''?null:Number(pIn),
      output_per_million:pOut===''?null:Number(pOut),
      currency:pCur||null,
      unit:(pIn!==''||pOut!=='')?'per_1m_tokens':null,
    },
  };
  modelStatus('正在保存模型到模型池…');
  try{
    const res=await api('/api/models/pool/upsert',payload);
    fillPool(res.pool);$('pool-edit-panel').classList.add('hidden');
    state.config=await api('/api/config').catch(()=>state.config);
    renderConnection();renderRepeatable();renderRepeatHub();
    modelStatus(`已保存模型 ${res.model?.registry_id||''}。`);
  }catch(error){modelStatus(error.message,true);}
}
async function togglePoolModel(m){
  try{
    const res=await api('/api/models/pool/upsert',{registry_id:m.registry_id,enabled:!m.enabled});
    fillPool(res.pool);modelStatus(`${m.registry_id} 已${m.enabled?'禁用':'启用'}。`);
  }catch(error){modelStatus(error.message,true);}
}
async function deletePoolModel(rid){
  try{
    const res=await api('/api/models/pool/delete',{registry_id:rid});
    fillPool(res.pool);modelStatus(`已删除模型 ${rid}。`);
  }catch(error){modelStatus(error.message,true);}
}
async function saveRoleBindings(){
  modelStatus('正在保存角色绑定与路由策略…');
  try{
    const res=await api('/api/models/pool/roles',{
      role_bindings:{
        main:$('role-main-select').value,
        teacher:$('role-teacher-select').value||null,
        student:$('role-student-select').value||null,
        reviewer:$('role-reviewer-select').value||null,
      },
      routing:{
        strategy:$('routing-strategy-select').value,
        require_independent_reviewer:$('routing-independent-reviewer').checked,
      },
    });
    fillPool(res.pool);
    state.config=await api('/api/config').catch(()=>state.config);
    renderConnection();renderRepeatable();renderRepeatHub();
    const sw=res.student_switch||{};
    const restored=(sw.teaching_restored||[]).length+(sw.guard_restored||[]).length;
    const swMsg=sw.student_changed?`（Student 已切换，${(sw.teaching_invalidated||0)+(sw.guard_invalidated||0)} 项资产需重新验收${restored?`，${restored} 项旧部署证据已恢复`:''}）`:'';
    modelStatus('角色绑定与路由策略已更新。'+swMsg);
  }catch(error){modelStatus(error.message,true);}
}
async function rollbackPoolConfig(){
  try{
    const res=await api('/api/models/pool/rollback',{});
    fillPool(res.pool);modelStatus('已回滚至上一版本配置。');
  }catch(error){modelStatus(error.message,true);}
}
async function startPoolProbe(rid,mode){
  const bar=$('pool-probe-bar'),txt=$('pool-probe-text');
  if(bar){bar.classList.remove('hidden');txt.textContent=`正在执行 ${rid} ${mode==='calibrate'?'合成校准':'连接探测'}（不阻塞界面）…`;}
  try{
    const job=await api('/api/models/pool/probe',{registry_id:rid,mode,force:true});
    activeProbeJobId=job.job_id;
    pollProbeJob(job.job_id,rid,mode);
  }catch(error){
    if(bar)bar.classList.add('hidden');
    modelStatus(error.message,true);
  }
}
async function pollProbeJob(jobId,rid,mode){
  if(probePollTimer)clearTimeout(probePollTimer);
  try{
    const job=await api(`/api/models/pool/probe/${encodeURIComponent(jobId)}`);
    if(job.status==='running'||job.status==='cancelling'){
      probePollTimer=setTimeout(()=>pollProbeJob(jobId,rid,mode),350);
      return;
    }
    activeProbeJobId=null;
    const bar=$('pool-probe-bar');if(bar)bar.classList.add('hidden');
    if(job.status==='cancelled'){modelStatus(`已取消 ${rid} 的探测。`);return;}
    if(job.status==='failed'){modelStatus(job.error||'探测失败',true);return;}
    const p=job.result?.probe||job.result||{};
    if(job.result?.pool)fillPool(job.result.pool);
    else fillPool(await api('/api/models/pool'));
    modelStatus(`${rid} ${mode==='calibrate'?'校准':'探测'}完成：状态=${statusBadgeLabel(p.status)}，原生工具=${p.native_tools||'—'}`);
  }catch(error){
    activeProbeJobId=null;const bar=$('pool-probe-bar');if(bar)bar.classList.add('hidden');
    modelStatus(error.message,true);
  }
}
function fillModels(models){
  const main=models.main||{},student=models.student||{};
  $('main-model').value=main.model||'';
  $('main-base').value=main.base_url||'';
  $('main-format').value=main.api_format||'chat_completions';
  $('main-key').value='';$('main-key').placeholder=main.has_key?'已配置，留空保持不变':'未配置';
  $('student-model').value=student.model||'';
  $('student-base').value=student.base_url||'';
  $('student-key').value='';$('student-key').placeholder=student.has_key?'已配置，留空保持不变':'未配置';
  if(models.pool)fillPool(models.pool);
}
async function openModelSettings(){
  const dialog=$('model-settings-dialog');if(!dialog)return;
  modelStatus('读取当前配置…');
  if(!dialog.open)dialog.showModal();
  try{fillModels(await api('/api/models'));modelStatus('密钥留空保持不变；可在此管理 6 款内置预设或新增兼容模型。');}
  catch(error){modelStatus(error.message,true);}
}
async function saveModelSettings(){
  const button=$('save-model-settings');button.disabled=true;modelStatus('保存中…');
  try{
    const payload={
      main:{provider:'openai',model:$('main-model').value.trim(),
            base_url:$('main-base').value.trim(),api_format:$('main-format').value,
            api_key:$('main-key').value},
      student:{model:$('student-model').value.trim(),base_url:$('student-base').value.trim(),
               api_key:$('student-key').value},
    };
    const saved=await api('/api/models',payload);
    fillModels(saved);
    state.config=await api('/api/config');
    renderConnection();renderRepeatable();
    modelStatus('基础配置已保存。');
    toast('模型设置已保存');
  }catch(error){modelStatus(error.message,true);}
  finally{button.disabled=false;}
}
function bindModelSettings(){
  const open=$('open-model-settings');if(!open)return;
  open.addEventListener('click',openModelSettings);
  $('close-model-settings').addEventListener('click',()=>$('model-settings-dialog').close());
  $('save-model-settings').addEventListener('click',saveModelSettings);
  if($('pool-add-btn'))$('pool-add-btn').addEventListener('click',()=>openPoolEditor(null));
  if($('pool-edit-cancel'))$('pool-edit-cancel').addEventListener('click',()=>$('pool-edit-panel').classList.add('hidden'));
  if($('pool-edit-save'))$('pool-edit-save').addEventListener('click',savePoolModel);
  if($('save-role-bindings'))$('save-role-bindings').addEventListener('click',saveRoleBindings);
  if($('rollback-pool-btn'))$('rollback-pool-btn').addEventListener('click',rollbackPoolConfig);
  if($('pool-probe-cancel'))$('pool-probe-cancel').addEventListener('click',async()=>{if(activeProbeJobId)await api(`/api/models/pool/probe/${encodeURIComponent(activeProbeJobId)}/cancel`,{}).catch(()=>{});});
}
function repeatHubMode(){const c=state.config||{};return c.repeat_mode||(c.retail_demo?'offline':'workspace');}
function repeatHubSetMessage(text){state.repeatHubMessage=text||'';renderRepeatHubGuidance();}
function renderRepeatHubGuidance(){
  const box=$('repeat-hub-guidance');if(!box)return;
  box.replaceChildren();
  if(!state.repeatHubMessage){box.textContent='';return;}
  box.append(node('span','',state.repeatHubMessage));
  if(/模型|配置|密钥|凭据|API Key/i.test(state.repeatHubMessage)){
    const b=node('button','secondary-button','去模型设置');b.type='button';
    b.style.marginLeft='8px';b.addEventListener('click',()=>openModelSettings());
    box.append(b);
  }
}
async function refreshRepeatHubConfig(){
  state.config=await api('/api/config').catch(()=>state.config);
  renderConnection();renderWorkspaces();renderRepeatHub();renderRepeatable();
}
function repeatCandidateCard(candidate,mode){
  const wrap=node('div','repeat-hub-card');
  wrap.append(node('h3','','教学候选与准入'));
  wrap.append(renderCandidate(candidate,(result,published)=>{
    state.repeatHubCandidate={...published,acceptance:candidate.acceptance,acceptance_sha256:candidate.acceptance_sha256,base_workflow:candidate.base_workflow};
    state.repeatHubMessage='';
    refreshRepeatHubConfig().then(()=>{renderRepeatHub();toast(`已发布 ${result.workflow.name} v${result.workflow.version}；可在下方选择该版本运行。`);});
  }));
  return wrap;
}
function repeatTeachCard(mode,demos){
  const card=node('div','repeat-hub-card');
  card.append(node('h3','',`教学与验收 · ${mode==='offline'?'离线模拟':'我的工作区'}`));
  card.append(node('p','muted','选择内置公开示范样例，由 Teacher 生成候选规则并做基线/候选逐项回放；只支持 retail_after_sales 模板，不承诺任意任务自动学习。'));
  const select=document.createElement('select');select.id='repeat-hub-teach-case';
  const current=state.repeatHubTeachingCase||demos[0]?.id||'';
  for(const demo of demos){const opt=document.createElement('option');opt.value=demo.id;opt.textContent=demo.title;opt.selected=demo.id===current;select.append(opt);}
  select.addEventListener('change',()=>{state.repeatHubTeachingCase=select.value;state.repeatHubCandidate=null;state.repeatHubMessage='';renderRepeatHub();});
  card.append(select);
  const offline=(mode==='offline');
  card.append(node('p','muted',offline?'模拟回复 · 仅生成本地审核草案；不会发送外部请求。':'真实模型将只收到内置公开示范订单 554495；缺配置时不会自动调用或切换模型。'));
  const run=node('button','primary-button','生成候选规则');run.type='button';run.id='repeat-hub-teach-run';
  const configured=offline||state.config?.workflow_roles?.configured!==false;
  if(!configured)run.disabled=true;
  run.addEventListener('click',async()=>{
    const epoch=state.scopeEpoch;run.disabled=true;select.disabled=true;
    try{
      const result=await api('/api/workflows/teach',{family:'retail_after_sales',case_id:select.value});
      if(epoch!==state.scopeEpoch)return;
      state.repeatHubTeachingCase=select.value;
      state.repeatHubCandidate={...result.candidate,acceptance:result.acceptance,rules:result.rules,roles:result.roles,calls:result.calls,_case_id:select.value};
      state.repeatHubMessage='';
      state.config=await api('/api/config').catch(()=>state.config);
      renderRepeatHub();renderRepeatable();
      toast(result.acceptance?.passed?'回放通过，可手动发布。':'回放发现退化，已阻止发布；基础流程仍可运行。');
    }catch(error){
      state.repeatHubMessage=(/模型|配置|密钥|凭据|API Key/i.test(error.message)?error.message+'。请到模型设置检查 Teacher/Student；系统未自动调用或静默换模。':error.message);
      renderRepeatHubGuidance();toast(error.message);
    }finally{run.disabled=false;select.disabled=false;if(!configured)run.disabled=true;}
  });
  card.append(run);
  return card;
}
function repeatWorkflowCard(mode){
  const card=node('div','repeat-hub-card');const workflows=state.config?.workflows||[];
  card.append(node('h3','','Student 复跑'));
  if(!workflows.length){card.append(node('p','muted','尚无已冻结流程；先完成上方教学与手动发布，或使用基础流程。'));return card;}
  const select=document.createElement('select');select.id='repeat-hub-workflow-select';
  const keys=workflows.map(w=>`${w.name}|${w.version}|${w.sha256}`);
  let chosen=state.repeatWorkflowKey&&keys.includes(state.repeatWorkflowKey)?state.repeatWorkflowKey:null;
  if(!chosen){const d=workflows.find(w=>w.default)||workflows[0];chosen=`${d.name}|${d.version}|${d.sha256}`;}
  state.repeatWorkflowKey=chosen;
  for(const w of workflows){
    const opt=document.createElement('option');const key=`${w.name}|${w.version}|${w.sha256}`;opt.value=key;
    opt.textContent=`${w.name} v${w.version}${w.default?'（基础流程）':''} · ${String(w.sha256).slice(0,12)}`;
    opt.selected=key===chosen;select.append(opt);
  }
  select.addEventListener('change',()=>{state.repeatWorkflowKey=select.value;});
  card.append(node('label','muted','已发布流程版本（默认保持基础流程；发布后可手动选择新版本）'),select);
  const info=state.config?.repeat_workspace_info||{};
  if(mode==='offline'){
    card.append(node('p','muted','离线演示输入固定为演示工作区根目录；用上方按钮在两种公开订单条件间切换。输出：本地审核草案 after_sales_review.json。'));
  }else{
    const label=node('label','muted','输入目录（工作区相对路径；留空=工作区根目录；需在当前工作区内）');
    const input=document.createElement('input');input.type='text';input.id='repeat-hub-input-dir';input.placeholder='例如 new_order/cups';
    input.value=state.repeatInputDir||'';
    input.addEventListener('input',()=>{state.repeatInputDir=input.value.trim();});
    card.append(label,input);
    card.append(node('p','muted',`支持输入文件：${(info.supported_inputs||[]).join('、')||'orders.json、cancellations.json、messages.json、policy.json、policy.txt'}；输出路径：${info.output_path||'after_sales_review.json'}。输入目录必须位于当前工作区内；不连接真实退款或支付系统。`));
  }
  const adaptiveLbl=node('label','muted'),adaptiveBox=document.createElement('input');adaptiveBox.type='checkbox';adaptiveBox.id='repeat-hub-adaptive';
  adaptiveBox.checked=!!state.repeatAdaptive;adaptiveBox.addEventListener('change',()=>{state.repeatAdaptive=adaptiveBox.checked;});
  adaptiveLbl.append(adaptiveBox,document.createTextNode(' 启用自适应路由（Student 首稿优先，按需使用 Teacher/宿主校验）'));
  card.append(adaptiveLbl);
  const run=node('button','primary-button','运行当前批次');run.type='button';run.id='repeat-hub-run-btn';
  const configured=mode==='offline'||state.config?.workflow_roles?.configured!==false;
  if(!configured)run.disabled=true;
  run.addEventListener('click',async()=>{
    run.disabled=true;const [name,version,sha256]=select.value.split('|');
    const input_dir=mode==='offline'?'':($('repeat-hub-input-dir')?.value.trim()||'');
    const prompt=`按冻结流程「${name}」处理当前工作区`;
    try{
      const job=await api('/api/tasks',{prompt,policy:'ask',workflow:{name,version:Number(version),sha256,input_dir},adaptive_routing:adaptiveBox.checked});
      state.taskId=job.id;state.latestJob=job;state.base=[{role:'user',content:job.prompt}];
      adoptGoal(job);if(isViewedJob(job))renderJob(job);setBusy(true);poll(job.id);
      state.config=await api('/api/config').catch(()=>state.config);
      if($('repeat-hub-dialog')?.open)$('repeat-hub-dialog').close();
      toast('已提交到主工作台；写入前会等待审批，不会自动批准。');
    }catch(error){
      state.repeatHubMessage=/模型|配置|密钥|凭据/i.test(error.message)?error.message+'。请先到模型设置检查角色配置。':error.message;
      renderRepeatHubGuidance();toast(error.message);
    }finally{run.disabled=false;if(!configured)run.disabled=true;}
  });
  card.append(run);
  return card;
}
function repeatRunDetailCard(){
  const card=node('div','repeat-hub-card');card.append(node('h3','','运行详情'));
  const rows=state.config?.repeatable||[];
  const summary=state.latestJob?.workflow_summary;
  if(!summary&&!rows.length){card.append(node('p','muted','尚未运行。提交后需在主工作台审批写入；完成后可在此查看本次模型、版本、决定与证据。'));return card;}
  const row=rows[0]||{};
  const wf=summary||row.workflow||{};
  const box=node('div','repeat-hub-run');
  const version=summary?.version??wf.version??'?';
  const sha=summary?.sha256??wf.sha256??'';
  box.append(node('strong','',`${summary?.name||wf.name||'workflow'} v${version} · ${summary?.status||row.status||'执行中'}`));
  box.append(node('p','muted',`流程哈希 ${sha||'未报告'} · 运行 ${row.run_id||summary?.run_id||'未报告'}`));
  const tokens=(summary?.usage_reported||row.usage_reported)?`${summary?.input_tokens??row.input_tokens??'N/A'}/${summary?.output_tokens??row.output_tokens??'N/A'}`:'未报告';
  box.append(node('p','muted',`耗时 ${row.duration_ms??'未报告'} ms · Token 输入/输出 ${tokens}`));
  const rd=summary?.role_decision||row.role_decision;
  if(rd&&rd.decisions){
    const parts=[];for(const r of ['teacher','student','reviewer']){const d=rd.decisions[r];if(d&&d.selected){const meta=d.selected_meta||{};parts.push(`${r}→${d.selected}@${meta.endpoint_origin||'?'}#${String(meta.deployment_fingerprint||'').slice(0,8)}(${d.reason||'ok'})`);}}
    if(parts.length)box.append(node('p','',`角色与部署：${parts.join('；')}`));
    if(rd.teacher_needed===false)box.append(node('p','muted',`Teacher 未介入：${rd.teacher_skip_reason||'已准入/跳过'}`));
    else box.append(node('p','muted',`Teacher 需要：${rd.teacher_needed===true?'是':'按需（未实际调用时不显示为介入）'}`));
  }else box.append(node('p','muted','角色决策：未报告'));
  const ad=summary?.adaptive_summary||row.adaptive_summary;
  if(ad&&ad.adaptive_routing){
    box.append(node('p','muted',`自适应路径：${ad.adaptive_route||'—'} · 模型：${ad.selected_model||'—'} · Teacher 跳过：${ad.teacher_skipped?'是'+(ad.teacher_skip_reason?'（'+ad.teacher_skip_reason+'）':''):'否'}`));
    box.append(node('p','muted',`教学经验：${ad.teaching_active?'T v'+(ad.teaching_version||'?')+' '+String(ad.injected_teaching_sha256||'').slice(0,10):'未启用'} · 守卫规则：${ad.guard_rules_active?'G v'+(ad.guard_rules_version||'?'):'未启用'}`));
    if((ad.asset_rejections||[]).length)box.append(node('p','muted','资产拒绝原因：'+ad.asset_rejections.map(x=>`${x.asset_kind} v${x.version}: ${x.reason}`).join('；')));
  }
  const calls=summary?.calls||row.calls||row.stages||[];
  if(calls.length){
    const list=node('div','');
    for(const c of calls){list.append(node('p','muted',`${c.stage||'stage'} · ${c.role||'—'} · 请求 ${c.requested_model||c.model||'未报告'} → 返回 ${c.response_model||'未报告'} · ${c.duration_ms??'N/A'} ms · Token ${c.input_tokens??'N/A'}/${c.output_tokens??'N/A'}`));}
    box.append(node('strong','','调用记录'),list);
  }else box.append(node('p','muted','调用记录：未报告'));
  const reviews=summary?.reviews||row.reviews||[];
  if(reviews.length){
    const table=node('table','repeat-decision-table');
    const head=node('tr','');for(const h of ['记录','订单/行','SKU','动作','数量','金额(便士)','原因','证据'])head.append(node('th','',h));table.append(head);
    for(const r of reviews){
      const tr=node('tr','');for(const v of [r.key||'',`${r.order_id||''}/${r.line_no??''}`,r.sku||'',r.decision||'',r.quantity??'',r.refund_pence??'',r.reason||'',(r.evidence||[]).join('；')])tr.append(node('td','',String(v)));
      table.append(tr);
    }
    box.append(node('strong','','业务决定与证据'),table);
  }else box.append(node('p','muted','业务决定与证据：未报告'));
  if(summary?.writes||row.writes)box.append(node('p','muted','写入：'+JSON.stringify(summary?.writes||row.writes)));
  card.append(box);
  if(rows.length>1){const hist=node('details','');const sum=document.createElement('summary');sum.textContent=`历史证据（最近 ${Math.min(rows.length,8)} 条，独立于本次运行）`;hist.append(sum);
    for(const r of rows.slice(0,8)){const w=r.workflow||{};const stageText=(r.stages||[]).map(s=>`${s.stage||'stage'}:${s.requested_model||s.model||'—'}→${s.response_model||'未报告'}`).join(' · ');hist.append(node('p','muted',`${w.name||'workflow'} v${w.version??'?'} · ${String(w.sha256||'').slice(0,12)} · ${r.status||''} · ${r.duration_ms??'N/A'}ms · Token ${r.usage_reported?(r.input_tokens??'N/A')+'/'+(r.output_tokens??'N/A'):'未报告'}${stageText?' · '+stageText:''}`));}
    card.append(hist);
  }
  return card;
}
function repeatAssetsCard(){
  const assets=state.config?.workflow_assets||{};const all=[...(assets.teaching||[]).map(a=>({kind:'teaching',row:a})),...(assets.guard_rules||[]).map(a=>({kind:'guard_rules',row:a}))];
  const card=node('div','repeat-hub-card');card.append(node('h3','','教学与守卫资产（按 Student 部署绑定）'));
  if(!all.length){card.append(node('p','muted','暂无教学或守卫资产。'));return card;}
  for(const {kind,row:a} of all.slice(0,12)){
    const line=node('p','muted',`${kind==='teaching'?'教学经验 T':'守卫规则 G'} · ${a.task_signature} v${a.version} · ${a.student_model||'—'} · 状态=${a.status}${a.published?'(已发布)':''} · 复验=${a.revalidation_status||'valid'} · #${String(a.rendered_sha256||a.rules_sha256||a.package_sha256||'').slice(0,10)}`);
    card.append(line);
    const act=async(action)=>{try{await api('/api/workflows/assets/action',{asset_kind:kind,action,task_signature:a.task_signature,version:a.version,student_model:a.student_model||'',student_deployment_fingerprint:a.student_deployment_fingerprint||''});await refreshRepeatHubConfig();toast(`资产操作已完成：${action}`);}catch(error){toast(error.message);}};
    const btns=node('span','feedback-bar');for(const [action,label] of [['publish','发布'],['rollback','回滚此版'],['revoke','撤销']]){const b=node('button','secondary-button',label);b.type='button';b.addEventListener('click',()=>act(action));btns.append(b);}card.append(btns);
  }
  return card;
}
function renderRepeatHub(){
  const dialog=$('repeat-hub-dialog');if(!dialog)return;
  const mode=repeatHubMode();const cfg=state.config||{};const demo=cfg.repeat_demo_info||{};const info=cfg.repeat_workspace_info||{};
  const modeText=mode==='offline'?'离线体验（模拟回复 · 仅生成本地审核草案）':'我的工作区（真实产品路径）';
  if($('repeat-hub-subtitle'))$('repeat-hub-subtitle').textContent=`当前模式：${modeText} · 工作区：${mode==='offline'?(demo.workspace||cfg.workspace):(info.workspace||cfg.workspace)} · 模型来源：${mode==='offline'?(demo.model_source||'RetailDemoClient'):(info.model_source||('模型池' in cfg?'模型池':'现有配置'))}`;
  const offBtn=$('repeat-mode-offline'),wsBtn=$('repeat-mode-workspace');
  if(offBtn){offBtn.setAttribute('aria-selected',String(mode==='offline'));offBtn.disabled=false;}
  if(wsBtn){wsBtn.setAttribute('aria-selected',String(mode==='workspace'));wsBtn.disabled=false;}
  const ov=$('repeat-hub-overview');if(ov){ov.replaceChildren();
    ov.append(node('span','',`<b>当前模式</b> `.replace('<b>','').replace('</b>','')+modeText));
    ov.append(node('span','',`工作区：${mode==='offline'?(demo.workspace||cfg.workspace):(info.workspace||cfg.workspace)}`));
    ov.append(node('span','',`模型来源：${mode==='offline'?(demo.model_source||'RetailDemoClient · 离线脚本模型'):(info.model_source||'model_pool/legacy')}${mode==='workspace'&&info.configured===false?'（未就绪）':''}`));
    ov.append(node('span','',`下一步：${mode==='offline'?'选择订单条件 → 生成候选并发布 → 运行当前批次 → 在主工作台审批写入':'先检查模型角色配置 → 生成候选并手动发布 → 选择版本/输入目录运行 → 审批写入'}`));
  }
  const act=$('repeat-hub-actions');if(act){act.replaceChildren();
    if(mode==='offline'){
      for(const c of (demo.conditions||[])){const b=node('button','secondary-button',c.label);b.type='button';b.dataset.condition=c.id;b.setAttribute('aria-pressed',String(demo.condition===c.id));b.addEventListener('click',async()=>{try{await api('/api/retail-demo/condition',{condition:c.id});state.repeatHubMessage='';await refreshRepeatHubConfig();toast(`已切换到公开订单条件：${c.label}`);}catch(e){toast(e.message);}});act.append(b);}
      const reset=node('button','secondary-button','重新开始演示');reset.type='button';reset.addEventListener('click',async()=>{try{await api('/api/retail-demo/reset',{});state.repeatHubCandidate=null;state.repeatWorkflowKey='';state.repeatHubMessage='';await refreshRepeatHubConfig();toast('演示已重置：仅清理本次演示创建的临时工作区和模型池。');}catch(e){toast(e.message);}});
      const exit=node('button','secondary-button','退出演示');exit.type='button';exit.addEventListener('click',async()=>{try{await api('/api/retail-demo/exit',{});location.href='/';}catch(e){toast(e.message);}});
      act.append(reset,exit);
    }else{
      const btn=node('button','secondary-button','模型设置');btn.type='button';btn.addEventListener('click',()=>openModelSettings());act.append(btn);
      if(info.configured===false){const warn=node('span','muted','模型角色未就绪；请先配置并绑定 Teacher/Student，不会自动调用或换模。');act.append(warn);}
    }
  }
  renderRepeatHubGuidance();
  const body=$('repeat-hub-body');if(!body)return;body.replaceChildren();
  if(mode==='offline'){const note=node('div','repeat-hub-offline-note','模拟回复 · 仅生成本地审核草案。使用独立临时工作区与独立模型池；不读取私人订单、不覆盖真实工作区、不发送外部请求；退出或重置只清理本次演示创建的文件。');body.append(note);}
  else{const wsInfo=state.config?.repeat_workspace_info||{};body.append(node('p','muted',`支持范围：${wsInfo.note||'仅支持零售售后审核模板；不承诺任意任务自动学习。'}`));}
  const demos=state.config?.workflow_demos||[];if(demos.length)body.append(repeatTeachCard(mode,demos));
  if(state.repeatHubCandidate)body.append(repeatCandidateCard(state.repeatHubCandidate,mode));
  body.append(repeatWorkflowCard(mode));
  body.append(repeatRunDetailCard());
  body.append(repeatAssetsCard());
  const steps=node('div','repeat-hub-steps');steps.append(node('h3','','离线体验：三步复跑公开订单'));const ol=document.createElement('ol');
  for(const t of ['选择「教师规则导致同 SKU 误暂缓」，生成候选，确认第 2 项回放失败、发布禁用且基础流程仍可选择。','选择「窗口内退款」生成候选，确认两项回放通过后手动发布；在流程列表手动选择新版本。','切换公开订单条件（蓝杯缺行号 vs 显式 order_line_no=2），运行当前批次并审批本地草案写入；在运行详情核对红杯/蓝杯决定与证据。'])ol.append(node('li','',t));steps.append(ol);body.append(steps);
}
async function openRepeatHub(){
  const dialog=$('repeat-hub-dialog');if(!dialog)return;
  if(!dialog.open)dialog.showModal();
  try{state.config=await api('/api/config');}catch{}
  renderRepeatHub();
}
function bindRepeatHub(){
  const open=$('open-repeat-hub');if(open)open.addEventListener('click',openRepeatHub);
  const close=$('close-repeat-hub');if(close)close.addEventListener('click',()=>$('repeat-hub-dialog').close());
  const off=$('repeat-mode-offline');
  if(off)off.addEventListener('click',async()=>{
    if(repeatHubMode()==='offline'){renderRepeatHub();return;}
    try{await api('/api/retail-demo/start',{});location.href='/';}catch(e){repeatHubSetMessage(e.message);toast(e.message);}
  });
  const ws=$('repeat-mode-workspace');
  if(ws)ws.addEventListener('click',async()=>{
    if(repeatHubMode()==='workspace'){renderRepeatHub();return;}
    try{await api('/api/retail-demo/exit',{});location.href='/';}catch(e){repeatHubSetMessage(e.message);toast(e.message);}
  });
}

async function init() {
  state.initializing=true; $('workspace-select').disabled=true; $('goals').inert=true; $('prompt').disabled=true; $('send').disabled=true; $('new-session').disabled=true;
  try {
    state.workspaceId=new URL(location.href).searchParams.get('workspace')||'';
    try {state.config=await api('/api/config');}
    catch(error){if(!state.workspaceId)throw error;state.workspaceId='';state.config=await api('/api/config');toast('原工作区不可访问，已恢复初始工作区。');}
    state.workspaceId=state.config.workspace_id||'';installControls();bindModelSettings();bindRepeatHub(); renderConnection();renderWorkspaces();
    await refreshTree(); await selectNode(state.tree.selection.goal_id||''); await renderRecovery(); await renderPending(); renderRepeatable(); renderRepeatHub();
    if(state.config.repeat_mode==='offline'&&!state.repeatAutoOpened){state.repeatAutoOpened=true;openRepeatHub();}
    if(state.config.active_id) { const job=await api(`/api/tasks/${state.config.active_id}`);state.taskId=job.id;state.latestJob=job;setBusy(true);if(isViewedJob(job)){state.base=[{role:'user',content:job.prompt}];renderJob(job);}poll(job.id); }
    state.initializing=false; $('prompt').disabled=state.switching; setBusy(state.busy);
  } catch(e) {$('connection').textContent='无法连接本地服务';$('send').disabled=true;toast(e.message);}
}
init();
