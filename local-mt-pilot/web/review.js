'use strict';
let book, selection, page, filtered, saving=false;
let provider=null;
const preference='hy.api.public.v1';
const apiStatus=text=>$('apiMessage').textContent=text;
function activate(config){
  provider=config;
  $('providerState').textContent=config?'本页已启用 · '+config.model:'未启用';
  $('remoteActions').hidden=!config;
  $('remoteModel').textContent=config?config.model:'';
  $('apiTest').disabled=!config;
}
function askToSend(description){
  return provider && confirm(description+'\n目标地址 '+provider.url+'\n模型 '+provider.model+'\n此请求可能产生费用，确认发送？');
}
function showUsage(usage){
  return '输入 '+usageValue(usage.prompt_tokens)+' · 输出 '+usageValue(usage.completion_tokens)+' · 总 Token '+usageValue(usage.total_tokens);
}
activate(null);
try{
  const prefs=JSON.parse(localStorage.getItem(preference));
  if(prefs){
    $('apiUrl').value=prefs.url;
    $('apiModel').value=prefs.model;
    $('apiLimit').value=prefs.limit;
  }
}catch{apiStatus('无法读取浏览器配置，仍可在本页启用。');}
for(const id of ['apiUrl','apiModel','apiKey','apiLimit']){
  $(id).oninput=()=>{
    if(id==='apiUrl')$('apiKey').value='';
    activate(null);
    apiStatus('配置有改动，请重新启用。');
  };
}
$('apiApply').onclick=async()=>{
  const options={url:$('apiUrl').value.trim(),model:$('apiModel').value.trim(),
                 limit:Number($('apiLimit').value),key:$('apiKey').value.trim()};
  $('providerPanel').inert=true;
  try{
    const prefs=await api('/api/provider',{op:'validate',provider:options});
    activate({...prefs,key:options.key});
    $('apiUrl').value=prefs.url;
    try{
      localStorage.setItem(preference,JSON.stringify({url:prefs.url,model:prefs.model,limit:prefs.limit}));
      apiStatus('本页已启用，尚未发送请求。可测试连接或打开篇内校订。');
    }catch{apiStatus('本页已启用，浏览器未能保存偏好。');}
  }catch(e){activate(null);apiStatus(e.message);}
  finally{$('providerPanel').inert=false;}
};
$('apiClear').onclick=()=>{
  activate(null);
  for(const id of ['apiUrl','apiModel','apiKey'])$(id).value='';
  $('apiLimit').value=2048;
  try{localStorage.removeItem(preference);apiStatus('已停用并清除配置。');}
  catch{apiStatus('本页已停用，浏览器偏好未能清除。');}
};
$('apiTest').onclick=async()=>{
  if(!askToSend('只发送固定短消息 Reply only OK.，不包含文章。'))return;
  $('providerPanel').inert=true;
  apiStatus('正在测试连接…');
  try{
    const result=await api('/api/provider',{op:'test',provider,allow_send:true});
    apiStatus('连接成功。'+showUsage(result.usage));
  }catch(e){apiStatus(e.message);}
  finally{$('providerPanel').inert=false;}
};
window.addEventListener('pagehide',()=>{activate(null);$('apiKey').value='';});
const feedback = text => $('feedback').textContent=text;
const callReview = (op, extra={}) => api('/api/review',{...selection,op,revision:book?.revision,...extra});
const dirty = () => book?.editable && $('draft').value !== book.pairs[page].value;
function discard(){
  return !saving && (!dirty() || confirm('当前修改尚未保存。放弃本段修改？'));
}
function smallButton(label, action){
  const b=document.createElement('button');
  b.textContent=label; b.onclick=action;
  return b;
}
function showPage(index, force=false){
  if(!force && !discard()) { $('number').value=page+1; return; }
  page=Math.max(0,Math.min(book.pairs.length-1,index));
  const p=book.pairs[page];
  renderExamples(p);
  if($('rules').open)loadRules();
  $('number').value=page+1;
  $('number').max=book.pairs.length;
  $('total').textContent='/ '+book.pairs.length;
  $('prev').disabled=page===0;
  $('next').disabled=page===book.pairs.length-1;
  const text=$('sourceText'), term=filtered?.[$('candidate').selectedIndex]?.name;
  text.textContent=p.source;
  if(term){
    const start=p.source.toLowerCase().indexOf(term.toLowerCase());
    if(start>=0){
      const mark=document.createElement('mark');
      mark.textContent=p.source.slice(start,start+term.length);
      text.replaceChildren(p.source.slice(0,start),mark,p.source.slice(start+term.length));
    }
  }
  $('baseText').textContent=p.base;
  $('draft').value=p.value;
  $('confirmState').textContent=p.confirmed?'· 已记忆':p.versions.length?'· 草稿':'';
  $('revoke').disabled=!p.confirmed&&!p.versions.some(v=>v.action==='confirm');
  $('segmentIssues').textContent=p.issues.join(' · ');
  const restore=value=>{if(discard()) $('draft').value=value;};
  $('versions').replaceChildren(smallButton('恢复初始译文',()=>restore(p.base)));
  p.versions.forEach((v,i)=>{
    const row=document.createElement('div');
    row.append(smallButton('载入版本 '+(i+1),()=>restore(v.target)),new Date(v.time*1000).toLocaleString(),document.createElement('br'),v.target);
    $('versions').append(row);
  });
}
function selectTerm(jump=false){
  const row=filtered[$('candidate').selectedIndex];
  $('origins').replaceChildren(); $('locations').replaceChildren();
  $('originalName').value=row?.name||'';
  $('targetName').value=row?.active||'';
  if(!row)return;
  for(const item of row.choices){
    $('origins').append(smallButton(item.value+' · '+item.origin,()=>{$('targetName').value=item.value;}));
  }
  for(const n of row.positions)$('locations').append(smallButton('#'+n,()=>showPage(n-1)));
  if(jump)showPage(row.positions[0]-1);
}
function filterTerms(preferred=''){
  const query=$('filter').value.trim().toLowerCase();
  filtered=book.candidates.filter(t=>[t.name,t.active,...t.choices.map(c=>c.value)].some(v=>v.toLowerCase().includes(query)));
  $('termTotal').textContent=filtered.length+' 项';
  $('candidate').replaceChildren(...filtered.map(t=>new Option(t.name+' × '+t.count+(t.active?' → '+t.active:' · 待确认'))));
  if(filtered.length) $('candidate').selectedIndex=Math.max(0,filtered.findIndex(t=>t.name===preferred));
  selectTerm();
}
async function loadReview(index,preferred=''){
  book=await callReview('open');
  if(!book.pairs.length)throw Error('没有可校订段落');
  $('editor').hidden=!book.editable;
  $('notReady').hidden=book.editable;
  filterTerms(preferred); showPage(index??Math.max(0,(Number(book.shelf?.last_read_position)||1)-1),true);
  feedback(book.warning||'已载入本篇资料，未调用模型。');
}
$('review').onclick=async()=>{
  if(!info)return;
  selection={id:info.id,language:info.source_language,encoding:info.encoding,work:$('work').value};
  $('filter').value='';
  $('studioTitle').textContent=info.name+' · 篇内校订';
  setBusy(true);
  try{await loadReview(null);$('studio').showModal();}
  catch(e){notice(e.message);}
  finally{setBusy(false);}
};
$('studio').oncancel=e=>{if(!discard())e.preventDefault();};
$('studio').onclose=async()=>{await bookmark();if($('reader').open){paintBook(page);return;}await inspect();if($('shelf').open)listBooks();};
$('closeStudio').onclick=()=>{if(discard())$('studio').close();};
$('prev').onclick=()=>showPage(page-1);
$('next').onclick=()=>showPage(page+1);
$('number').onchange=()=>showPage(Math.trunc(Number($('number').value))-1);
$('filter').oninput=()=>filterTerms();
$('candidate').onchange=()=>selectTerm(true);
$('nextIssue').onclick=()=>{
  for(let i=1;i<=book.pairs.length;i++){
    const n=(page+i)%book.pairs.length;
    if(book.pairs[n].issues.length)return showPage(n);
  }
  feedback('未发现段落规则错误，仍需人工检查语义。');
};
async function change(op,apiAction){
  if(saving)return;
  if(dirty()&&!['save','confirm'].includes(op))return feedback('请先保存当前译文。');
  if(op==='api'&&!askToSend('将发送第 '+(page+1)+' 段原文、命中术语'+(apiAction==='review'?'和该段译文':'')+'。不附带前文。'))return;
  saving=true;
  const name=$('originalName').value.trim();
  $('studio').querySelector('.reviewGrid').inert=true;
  try{
    if(op==='regenerate')feedback('正在调用本地模型重译此段，完成后请手动保存。');
    if(op==='api')feedback('正在请求自定义 API，请等待返回…');
    const result=op==='api'?await callReview(op,{number:page+1,provider,allow_send:true,api_action:apiAction}):
      await callReview(op,{number:page+1,value:op==='term'?$('targetName').value:$('draft').value,name,
      share:op==='confirm'&&$('shareExample').checked,reason:$('whyEdit').value,
      ...contextOptions()});
    if(op==='regenerate'||op==='api'){
      $('draft').value=result.value;
      $('confirmState').textContent='· 待确认候选';
      if(op==='api')return feedback('API 候选已载入，尚未保存。'+showUsage(result.usage));
      return feedback('重译完成，尚未保存。本地 Token 用量 '+usageValue(result.usage.total_tokens));
    }
    await loadReview(page,name);
    feedback('已保存到本篇校订记录，原稿未改变。');
  }catch(e){feedback(e.message);}
  finally{saving=false;$('studio').querySelector('.reviewGrid').inert=false;}
}
for(const [id,op] of Object.entries({regenerate:'regenerate',setTerm:'term',removeTerm:'remove',saveDraft:'save',confirmDraft:'confirm',revoke:'revoke'})){
  $(id).onclick=()=>change(op);
}
$('apiReview').onclick=()=>change('api','review');
$('apiTranslate').onclick=()=>change('api','translate');
async function downloadReview(bilingual){
  if(dirty())return feedback('请先保存当前译文。');
  try{
    const result=await callReview('export',{bilingual});
    const link=document.createElement('a');
    link.href=URL.createObjectURL(new Blob(['\uFEFF',result.content],{type:'application/octet-stream'}));
    link.download=result.name; link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),30000);
    feedback('已导出含已保存草稿的校订稿，待复核 '+result.warnings+' 项。');
  }catch(e){feedback(e.message);}
}
$('dualExport').onclick=()=>downloadReview(true);
$('monoExport').onclick=()=>downloadReview(false);
