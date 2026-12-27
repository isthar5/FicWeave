'use strict';
const shelfCall=(op,data={})=>api('/api/shelf',{op,...data});
let offsetBooks=0,saveTimer,progressChain=Promise.resolve();
const readingNames={unread:'未读',reading:'阅读中',finished:'已读完',skipped:'已跳过'};
function choices(values){return Object.entries(values).map(([k,v])=>new Option(v,k));}
$('filterBy').append(...choices({search:'综合检索',author:'作者',series:'系列',character:'人物',relationship:'人物组合',tag:'标签',au:'AU'}));
$('byRead').append(new Option('全部进度',''),...choices(readingNames));
function bookmark(){
  clearTimeout(saveTimer);
  const s=book?.shelf;
  if(!s?.tracking)return progressChain;
  const payload={wid:s.wid,vid:s.vid,number:page+1};
  progressChain=progressChain.then(()=>shelfCall('progress',payload)).catch(e=>feedback(e.message));
  return progressChain;
}
function renderExamples(p){
  clearTimeout(saveTimer);
  if(book.shelf?.tracking)saveTimer=setTimeout(bookmark,800);
  $('shareExample').checked=!!p.shared;
  $('shareBox').hidden=!book.shelf?.can_share;
  $('whyEdit').value=p.shared?.reason||'';
  $('suggested').replaceChildren();
  for(const ex of p.examples||[]){
    const block=document.createElement('p');
    block.textContent=ex.similarity+'% · '+ex.title+'\n'+ex.source+'\n'+ex.target+'\n'+ex.reason;
    block.append(smallButton('载入参考译文',()=>{if(discard())$('draft').value=ex.target;}));
    $('suggested').append(block);
  }
}
async function openWork(row){
  if(busy)return notice('请等待当前任务完成。');
  addFile(row.file);$('source').value=row.file.id;
  $('language').value=row.language==='ja'?'Japanese':row.language==='en'?'English':'auto';
  $('encoding').value=row.encoding||'utf-8-sig';
  if(!$('encoding').value)$('encoding').value='utf-8-sig';
  $('work').value='';
  await inspect();
  if(info?.id===row.file.id)await startReading();
}
function line(parent,text){
  const div=document.createElement('div');
  div.className='bookRow';div.textContent=text;parent.append(div);return div;
}
async function listBooks(op='list',extra={}){
  const filters={[$('filterBy').value]:$('queryBook').value.trim(),fandom:$('byWorld').value,
    reading_status:$('byRead').value,language:$('byLang').value,favorite:$('starOnly').checked};
  try{
    const r=await shelfCall(op,{...extra,filters,offset:offsetBooks});
    $('byWorld').replaceChildren(new Option('全部原作',''),...r.fandoms.map(f=>new Option(f.canonical_name,f.fandom_id)));
    $('byWorld').value=filters.fandom;
    $('bookStats').textContent='匹配 '+r.total+' 篇 · 第 '+(1+offsetBooks/40)+' 页 · 跨篇记忆 '+r.shared.length+' 条';
    $('older').disabled=!offsetBooks;$('newer').disabled=offsetBooks+40>=r.total;
    $('books').replaceChildren();
    const recent=r.works.filter(x=>x.file&&x.last_read_position&&x.reading_status==='reading').sort((a,b)=>b.last_read_at.localeCompare(a.last_read_at))[0];
    $('resume').hidden=!recent;
    if(recent){
      $('resume').textContent='接着读　'+recent.title+'　→';
      $('resume').onclick=()=>openWork(recent);
    }
    for(const row of r.works){
      const wid=row.work_id;
      const card=line($('books'),'');
      const title=smallButton(row.title,()=>openWork(row));title.disabled=!row.file;
      const author=document.createElement('small');author.textContent=row.author||'佚名';
      const meta=document.createElement('div');meta.textContent=[...row.fandoms,row.language==='ja'?'日文':'英文',row.translated?'双语':'原文',row.segments+' 段'].join(' · ');
      const progress=document.createElement('progress');progress.max=row.segments||1;progress.value=row.reading_status==='finished'?progress.max:Number(row.last_read_position)||0;
      card.append(author,title,meta,progress);
      const bar=document.createElement('div');bar.className='toolbar';
      const status=document.createElement('select');status.append(...choices(readingNames));status.value=row.reading_status;
      status.onchange=()=>listBooks('status',{wid,status:status.value});
      const open=smallButton(row.file?(row.last_read_position?'继续阅读':'开始阅读'):'原文件缺失',()=>openWork(row));open.disabled=!row.file;
      bar.append(open,smallButton(row.is_favorite?'★ 已收藏':'☆ 收藏',()=>listBooks('favorite',{wid,value:!row.is_favorite})),status);
      card.append(bar);
    }
    $('lessons').replaceChildren();
    line($('lessons'),'重复修正候选 · 仅供查看，不自动替换');
    for(const x of r.patterns)line($('lessons'),x.old+' → '+x.new+' · '+x.count+' 段');
    line($('lessons'),'可跨篇参考的确认译例');
    for(const x of r.shared)line($('lessons'),x.title+' · 第 '+x.number+' 段\n'+x.source+'\n'+x.target+'\n'+x.reason)
      .append(smallButton('停用跨篇参考',()=>listBooks('forget',{example:x.id})));
    for(const x of r.edits)line($('lessons'),x.title+' · '+x.action+' · '+x.created_at+'\n'+(x.before_text||'')+' → '+(x.after_text||'取消记忆')+'\n'+x.reason);
    $('tracking').checked=r.stats.enabled;
    $('interests').textContent='本地事件 '+r.stats.events+' 条 · 收藏或读完的原作\n'+(r.stats.interest.fandoms||[]).map(x=>x.name+' × '+x.works).join('、');
    for(const [key,label] of Object.entries({characters:'人物',relationships:'人物组合',additional_tags:'标签'})){
      const tags=r.stats.interest[key]||[];
      if(tags.length)line($('interests'),label+' · '+tags.map(x=>x.name+' × '+x.works).join('、'));
    }
  }catch(e){$('bookStats').textContent=e.message;}
}
$('shelf').ontoggle=()=>{if($('shelf').open&&token)listBooks();};
$('findBooks').onclick=()=>{offsetBooks=0;listBooks();};
$('older').onclick=()=>{offsetBooks=Math.max(0,offsetBooks-40);listBooks();};
$('newer').onclick=()=>{offsetBooks+=40;listBooks();};
$('tracking').onchange=()=>listBooks('tracking',{enabled:$('tracking').checked});
$('clearEvents').onclick=()=>{if(confirm('删除全部阅读事件？保留收藏、书签和译文。'))listBooks('clear');};
$('exportEvents').onclick=async()=>{
  try{
    const r=await shelfCall('export'),a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([JSON.stringify(r.events,null,2)],{type:'application/json'}));
    a.download='reading-events.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
  }catch(e){notice(e.message);}
};
