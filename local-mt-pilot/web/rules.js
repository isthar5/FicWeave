'use strict';
let ruleRequest=0;
async function loadRules(action='list',extra={}){
  const id=++ruleRequest;
  const previous=$('binding').value;
  if(action==='list'){
    for(const key of ['ruleKey','ruleCue','ruleText'])$(key).value='';
    $('rulePreview').textContent='';
    $('ruleList').replaceChildren();
  }
  $('rules').inert=true;
  $('ruleStatus').textContent='读取中…';
  try{
    const r=await callReview('rules',{action,number:page+1,...contextOptions(),...extra});
    if(id!==ruleRequest)return;
    $('binding').replaceChildren(...Object.entries(r.choices).reverse().map(([k,v])=>new Option(v.label,k)));
    if(r.choices[previous])$('binding').value=previous;
    else if(r.archived)$('binding').value=Object.keys(r.choices).find(k=>r.choices[k].level==='article');
    $('ruleInfo').textContent=r.archived?'原文 AU 标签 · '+(r.au.join('、')||'无'):'请先在作品识别面板归档，解锁文章及章节范围。';
    const plan=r.context;
    $('planSummary').textContent='L'+plan.level+' · 预计额外 '+plan.estimate+' / '+plan.cap+' Token（缓存或篇内记忆命中时不调用）';
    $('planItems').replaceChildren();
    for(const item of plan.items)line($('planItems'),item.kind+' · '+item.state+'\n'+item.text);
    $('rulePreview').textContent=(plan.prefix+plan.note)||'本段无额外提示';
    $('ruleList').replaceChildren();
    for(const rule of r.rows){
      const div=line($('ruleList'),rule.label+' · '+rule.state+' · #'+rule.id+'\n'+rule.name+' → '+rule.value+
        (rule.cue?'\n关键词 '+rule.cue:'')+(rule.since?' · 起始段 '+rule.since:''));
      div.append(smallButton('载入编辑',()=>{
        $('binding').value=rule.binding;
        $('ruleKey').value=rule.name;
        $('ruleCue').value=rule.cue;
        $('ruleText').value=rule.value;
      }));
      const disable=rule.active&&rule.state!=='历史版本';
      div.append(smallButton(disable?'停用':'恢复此版',()=>loadRules(disable?'disable':'restore',{rule:rule.id})));
    }
    $('ruleStatus').textContent=action==='list'?'':'已保存。现有译文未更改。';
    if(action==='save')for(const key of ['ruleKey','ruleCue','ruleText'])$(key).value='';
  }catch(e){if(id===ruleRequest)$('ruleStatus').textContent=e.message;}
  finally{if(id===ruleRequest)$('rules').inert=false;}
}
$('rules').ontoggle=()=>{if($('rules').open)loadRules();};
$('ruleSave').onclick=()=>loadRules('save',{binding:$('binding').value,key:$('ruleKey').value,cue:$('ruleCue').value,text:$('ruleText').value});
