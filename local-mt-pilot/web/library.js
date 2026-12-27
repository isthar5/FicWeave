'use strict';
let libSeq=0;
async function loadLibrary(op,extra={}){
  if(!info)return;
  const seq=++libSeq,id=info.id;
  const remote=['lookup','refresh'].includes(op);
  const name=$('libName').value.trim();
  if(remote&&!confirm('将向本作已启用的 Wiki 发送人物名及原作检索提示。确认查询 '+name+'？'))return;
  $('libraryPanel').inert=true;
  $('libStatus').textContent='正在处理…';
  try{
    const r=await api('/api/library',{op,id,encoding:info.encoding,name,allow_network:remote,
      fandom:op==='inspect'?'':$('libFandom').value,...extra});
    if(seq!==libSeq||info?.id!==id)return;
    const s=r.summary,m=r.metadata;
    $('libInfo').textContent=[m.title,m.author,s.fandom+' · '+s.language_name,...s.characters,...s.relationships,...s.au,
      '识别状态 '+s.status+' · 已归档 '+r.works+' 篇',...s.missing].filter(Boolean).join('\n');
    $('libFandom').replaceChildren(new Option('按原文识别（含跨作品）',''),...r.fandoms.map(f=>new Option(f.canonical_name,f.fandom_id)));
    $('libFandom').value=r.selected||'';
    $('libSources').replaceChildren();
    for(const row of r.sources){
      const div=document.createElement('div');
      div.append(row.label+' · '+row.url+' · 缓存 '+row.cached,
        smallButton(row.enabled?'停用':'启用',()=>loadLibrary('toggle',{source_id:row.source_id})),
        smallButton('删除',()=>{if(confirm('确认删除此来源及关联缓存？'))loadLibrary('delete',{source_id:row.source_id});}));
      $('libSources').append(div);
    }
    $('libEntries').textContent=r.entries.map(e=>e.key+' · '+e.source_label+'\n'+JSON.stringify(e.content)).join('\n')||'暂无资料';
    $('libStatus').textContent=r.message||'本地识别完成，未联网。';
  }catch(e){if(seq===libSeq)$('libStatus').textContent=e.message;}
  finally{if(seq===libSeq)$('libraryPanel').inert=false;}
}
$('libFandom').onchange=()=>loadLibrary('select');
$('libArchive').onclick=()=>loadLibrary('archive');
$('libOffline').onclick=()=>loadLibrary('offline');
$('libOfficial').onclick=()=>{
  const url=prompt('官方资料链接（仅登记）');
  if(url)loadLibrary('official',{url,name:prompt('来源名称')||url});
};
$('libManual').onclick=()=>{
  const name=prompt('原名');
  if(name)loadLibrary('manual',{name,content:prompt('候选中文名')||''});
};
$('libFile').onchange=async()=>{
  const file=$('libFile').files[0];
  if(!file)return;
  $('libFile').value='';
  if(file.size>2000000)return alert('资料文件限 2 MB');
  await loadLibrary('import',{name:file.name,content:await file.text(),kind:file.name.toLowerCase().endsWith('.md')?'local_markdown':'local_json'});
};
$('libFetch').onclick=()=>loadLibrary('lookup');
$('libRefresh').onclick=()=>loadLibrary('refresh');
$('libNew').onclick=()=>{
  const name=prompt('原作名称');
  if(name)loadLibrary('register',{name,aliases:prompt('多语言别名，用英文逗号分隔')||''});
};
$('libAdd').onclick=()=>{
  const url=prompt('可信 MediaWiki API 地址');
  if(url)loadLibrary('add',{url,name:prompt('来源名称')||url,lang:prompt('语言 en / zh / ja','zh')});
};
