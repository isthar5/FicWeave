'use strict';
const $ = id => document.getElementById(id);
const terminal = new Set(['completed','failed','preview','needs_review','interrupted']);
const labels = {queued:'等待开始',running:'运行中',stopping:'正在停止',completed:'检验通过',failed:'任务失败',preview:'试译完成',needs_review:'需要复核',interrupted:'已中断'};
let token = '', current = null, info = null, pollTimer = null, history = [], busy = false;
function notice(message='') { $('notice').textContent=message; $('notice').hidden=!message; }
async function api(path, data) {
  const options = data === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json','X-Local-Token':token},body:JSON.stringify(data)};
  const response = await fetch(path,options);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || '请求失败，请刷新网页重试');
  return body;
}
function contextOptions(){
  const input=$('contextBudget');
  if(!input.value||!input.checkValidity())throw Error('请在翻译选项中设置 0–500 的整数预算。');
  return {context_budget:Number(input.value),literary:$('literary').checked,contextual:$('contextual').checked,use_examples:$('examples').checked};
}
function setBusy(value) {
  busy=value;
  $('review').disabled=value||!info?.supported;
  $('readNow').disabled=value||!info?.supported;
  ['batch','literary','contextual','examples','contextBudget'].forEach(id=>$(id).disabled=value);
  $('translate').disabled=value||!info?.supported;
  $('audit').disabled=value||!info?.supported||!info?.output_exists||$('mode').value!=='full';
  ['source','upload','terms','mode','layout','language','encoding','work','replace'].forEach(id=>$(id).disabled=value);
}
function addFile(file) {
  if (![...$('source').options].some(o=>o.value===file.id)) {
    const option=document.createElement('option'); option.value=file.id; option.textContent=file.name; option.dataset.location=file.location; $('source').append(option);
  }
}
async function inspect() {
  info=null; $('file-info').hidden=true; setBusy(busy); notice();
  if (!$('source').value) return;
  try {
    const selected=$('source').value;
    const params=new URLSearchParams({id:selected,language:$('language').value,encoding:$('encoding').value,work:$('work').value});
    const result=await api('/api/inspect?'+params);
    if (selected!==$('source').value) return;
    info=result; $('file-info').hidden=false; $('segments').textContent=info.segments+' 段'; $('term-count').textContent=info.glossary_count+' 条'; $('scope').textContent='范围：'+info.scope+' · '+(info.source_language==='Japanese'?'日文→中文':'英文→中文')+' · '+info.encoding;
    $('location').textContent=$('source').selectedOptions[0].dataset.location||'';
    $('term-sources').replaceChildren();
    for(const value of info.glossary_sources){const li=document.createElement('li');li.textContent=value;$('term-sources').append(li);}
    if(!info.glossary_sources.length){const li=document.createElement('li');li.textContent='未匹配归档词表，可上传文章专用词表。';$('term-sources').append(li);}
    $('exists').textContent=info.output_exists?'已有全文译稿，可直接检验；更新前请勾选备份选项。':info.paired_exists?'已有双语稿，可直接打开校订。重新生成双语稿前请勾选备份选项。':'输出文件：'+info.output_name;
    if(info.warning) notice(info.warning);
    if(window.loadLibrary)window.loadLibrary('inspect');
    setBusy(busy);
  }catch(error){notice(error.message);}
}
function readFile(file) {return new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(String(r.result).split(',')[1]);r.onerror=()=>reject(new Error('文件读取失败'));r.readAsDataURL(file);});}
async function upload() {
  const file=$('upload').files[0]; if(!file)return;
  if(file.size>25*1024*1024){notice('文件最大 25 MB。');return;}
  setBusy(true); notice('正在将文件读取到本机工作区…');
  try {
    let glossary=null;
    if($('terms').files[0]) {glossary=JSON.parse(await $('terms').files[0].text());if(Array.isArray(glossary))glossary={terms:glossary};}
    const result=await api('/api/upload',{name:file.name,content:await readFile(file),glossary});
    addFile(result); $('source').value=result.id; setBusy(false); await inspect();
  }catch(error){notice(error.message);setBusy(false);}
}
function usageValue(value){return value===null||value===undefined?'未知':Number(value).toLocaleString();}
function render(job) {
  current=job; $('empty').hidden=true; $('job').hidden=false;
  $('job-name').textContent=job.name; $('job-status').textContent=labels[job.status]||job.status;
  $('job-status').className='pill '+(job.status==='completed'?'success':job.status==='failed'?'error':terminal.has(job.status)?'warning':'');
  $('message').textContent=job.message; $('progress').max=Math.max(1,job.total);$('progress').value=job.done;
  $('progress-label').textContent=job.mode==='preview'?`试译 ${job.done}/${job.total} 段（不是全文）`:`${job.done}/${job.total} 段`;
  const usage=job.usage||job.quality?.model_usage;
  if(job.action==='audit'){
    $('calls').textContent='0';$('input-tokens').textContent='0';$('output-tokens').textContent='0';$('usage-note').textContent='本次为纯代码检验，不调用模型；此前翻译的消耗不计入本次。';
  } else if(usage){
    $('calls').textContent=usageValue(usage.model_calls);$('input-tokens').textContent=usageValue(usage.prompt_tokens);$('output-tokens').textContent=usageValue(usage.generated_tokens);$('usage-note').textContent='仅统计本次本地调用，包含重试与回退。缓存生成的历史用量不计入本次。';
  } else {['calls','input-tokens','output-tokens'].forEach(id=>$(id).textContent='—');$('usage-note').textContent='模型用量将在请求完成后统计，未记录的用量不会当成 0。';}
  if(job.action!=='audit'&&usage?.estimated_extra_tokens!=null)$('usage-note').textContent+=' 已发送的额外提示估算 '+usageValue(usage.estimated_extra_tokens)+' Token，已包含在输入中。';
  $('cancel').hidden=terminal.has(job.status);$('cancel').disabled=job.status==='stopping';
  $('logs').textContent=(job.logs||[]).join('\n');$('logs').scrollTop=$('logs').scrollHeight;
  $('audit-result').hidden=!job.audit;
  if(job.audit){
    const a=job.audit;const structure=a.identical_structure??a.identical_markup; $('audit-summary').textContent=`检查 ${a.checked_segments} 段 · ${a.unchanged_segments} 段译文与原文相同 · ${a.layout==='alternating'?'双语段落配对':a.format==='txt'?'换行结构':'标签'}${structure?'一致':'发生变化'} · ${a.issues.length} 项问题 · ${(a.warnings||[]).length} 项待复核`;
    $('audit-summary').className='audit-summary'+(a.passed&&!a.requires_review?'':' failed'); $('issues').replaceChildren();
    for(const issue of a.issues.slice(0,30)){const li=document.createElement('li');li.textContent=(issue.segment?'第 '+issue.segment+' 段：':'')+issue.message;$('issues').append(li);}
    for(const issue of (a.warnings||[]).slice(0,20)){const li=document.createElement('li');li.textContent='待复核 · 第 '+issue.segment+' 段：'+issue.message;$('issues').append(li);}
    const residual=Object.entries(a.residual_latin_words||{}).map(([word,count])=>word+' × '+count).join('、');
    const japanese=Object.entries(a.residual_japanese||{}).map(([word,count])=>word+' × '+count).join('、');
    $('residual').textContent=(residual?'拉丁词候选（品牌、缩写和未知专名需复核）：'+residual:'未检测到长度不少于 3 的拉丁词残留。')+'\n'+(japanese?'假名残留候选：'+japanese:'未检测到日文假名残留。');
  }
  $('downloads').replaceChildren();
  const names={bilingual:job.mode==='preview'?'下载双语试译预览':'下载双语对照 HTML',html:job.mode==='preview'?'下载纯译文试译 HTML':'下载纯译文 HTML',txt:job.mode==='preview'?'下载纯译文试译 TXT':'下载纯译文 TXT',quality:'下载运行与用量报告',audit:'下载检验报告'};
  const kinds=Object.keys(job.artifacts||{}).sort((a,b)=>(a==='bilingual'?-1:b==='bilingual'?1:0));
  for(const kind of kinds){const link=document.createElement('a');link.href=`/api/jobs/${job.id}/download?kind=${kind}`;link.textContent=names[kind]||kind;link.setAttribute('download','');$('downloads').append(link);}
  history=[job,...history.filter(j=>j.id!==job.id)].slice(0,20);renderHistory();setBusy(!terminal.has(job.status));
}
function renderHistory(){
  $('history').replaceChildren();
  if(!history.length){const p=document.createElement('p');p.textContent='还没有任务。';p.className='hint';$('history').append(p);return;}
  for(const job of history){const row=document.createElement('div');row.className='history-row';const div=document.createElement('div');const button=document.createElement('button');button.textContent=job.name+' · '+(job.action==='audit'?'仅检验':job.mode==='preview'?'试译':'全文翻译');button.onclick=()=>watch(job.id);const date=document.createElement('small');date.textContent=new Date(job.created_at*1000).toLocaleString('zh-CN');div.append(button,date);const status=document.createElement('span');status.className='pill';status.textContent=labels[job.status]||job.status;row.append(div,status);$('history').append(row);}
}
async function watch(id){
  clearTimeout(pollTimer);
  try{const job=await api('/api/jobs/'+id);render(job);if(!terminal.has(job.status))pollTimer=setTimeout(()=>watch(id),1000);else if(info)await inspect();}
  catch(error){notice(error.message);setBusy(false);}
}
async function start(action){
  if(!info)return;setBusy(true);notice();
  try{const job=await api('/api/jobs',{file_id:info.id,action,mode:$('mode').value,layout:$('layout').value,replace:$('replace').checked,language:$('language').value,encoding:$('encoding').value,work:$('work').value,batch_size:Number($('batch').value),...contextOptions()});render(job);watch(job.id);}
  catch(error){notice(error.message);setBusy(false);}
}
async function init(){
  if(location.protocol==='file:'){
    $('service').textContent='本地文件预览';
    $('connectionHelp').firstChild.textContent='当前直接打开了 HTML 文件。请先双击 启动翻译.cmd，再点击 ';
    return;
  }
  try{const state=await api('/api/state');token=state.token;$('model-host').textContent=state.host;document.querySelector('.local-note strong').textContent=state.model;$('service').textContent=state.service.message;$('service').className='pill '+(state.service.ready?'success':'warning');const selected=$('source').value;$('source').replaceChildren(new Option('请选择原文',''));state.files.forEach(addFile);if(selected)$('source').value=selected;history=state.jobs;renderHistory();const active=history.find(j=>!terminal.has(j.status));if(active)watch(active.id);else if(!current&&history.length)render(history[0]);if($('source').value)await inspect();}
  catch(error){notice('无法连接本机网页服务：'+error.message);}
  if(token&&typeof listBooks==='function'){
    $('connectionHelp').hidden=true;
    if($('shelf').open)listBooks();
  }
}
$('source').onchange=inspect;$('upload').onchange=upload;$('terms').onchange=()=>{$('terms-note').textContent='已选择词表。请重新选择上方 HTML / TXT 文件，将词表一起上传。';};$('mode').onchange=()=>setBusy(busy);['language','encoding','work'].forEach(id=>$(id).onchange=inspect);$('translate').onclick=()=>start('translate');$('audit').onclick=()=>start('audit');$('refresh').onclick=init;
$('cancel').onclick=async()=>{if(!current)return;try{await api('/api/jobs/'+current.id+'/cancel',{});watch(current.id);}catch(error){notice(error.message);}};
window.addEventListener('DOMContentLoaded',()=>init(),{once:true});
