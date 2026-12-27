'use strict';
const reader=$('reader'),viewport=$('scrollBook'),pages=$('pages');
let blocks=[],frame=0,readingIndex=0;
const prefs=['readMode','paper','readFont','readSize','leading','measure'];
function navigate(home){
  document.body.classList.toggle('home',home);
  $('shelf').open=home;
  window.scrollTo(0,0);
}
$('homeTab').onclick=()=>navigate(true);
$('deskTab').onclick=()=>navigate(false);
$('shelf').open=true;
$('readNow').onclick=()=>startReading();
async function startReading(){
  if(!info||busy)return;
  setBusy(true);
  selection={id:info.id,language:info.source_language,encoding:info.encoding,work:$('work').value};
  const stats=$('bookStats').textContent;
  $('bookStats').textContent='正在排版…';
  try{
    book=await callReview('open');
    if(!book.pairs.length)throw Error('未找到可阅读的正文。');
    $('readerName').textContent=book.shelf?.title||info.name;
    $('readOptions').hidden=$('bookIndex').hidden=true;
    $('readMode').disabled=!book.editable;
    reader.showModal();
    $('bookStats').textContent=stats;
    paintBook(Math.max(0,(Number(book.shelf?.last_read_position)||1)-1));
    viewport.focus({preventScroll:true});
  }catch(e){notice(e.message);$('bookStats').textContent=e.message;}
  finally{setBusy(false);}
}
function paragraph(text,tags,role){
  const node=document.createElement('p');node.className=role;
  node.lang=role==='cn'?'zh-CN':selection.language==='Japanese'?'ja':'en';
  let cursor=node;
  for(const part of text.split(/(⟦\d+⟧)/)){
    if(!/^⟦\d+⟧$/.test(part)){cursor.append(part);continue;}
    const tag=tags?.[Number(part.slice(1,-1))]||'';
    if(tag==='br'){cursor.append(document.createElement('br'));continue;}
    if(!/^\/?(em|strong|b|i|sup|sub|u|s|mark|small)$/.test(tag))continue;
    if(tag.startsWith('/')){
      if(cursor!==node&&cursor.localName===tag.slice(1))cursor=cursor.parentNode;
    }else{
      const el=document.createElement(tag);cursor.append(el);cursor=el;
    }
  }
  return node;
}
function paintBook(index){
  const chapters=new Map((book.shelf?.chapters||[]).map(c=>[c.start-1,c]));
  const body=document.createDocumentFragment();
  $('findText').value='';
  $('indexItems').replaceChildren();
  const heading=document.createElement('h1');
  heading.textContent=$('readerName').textContent;
  const by=document.createElement('div');by.className='byline';
  by.textContent=[book.shelf?.author,book.pairs.length+' 段',book.editable?'':book.warning||'仅有原文'].filter(Boolean).join('　/　');
  body.append(heading,by);
  function entry(label,i){
    $('indexItems').append(smallButton(label,()=>{jumpRead(i);$('bookIndex').hidden=true;viewport.focus();}));
  }
  entry('卷首',0);
  blocks=book.pairs.map((pair,i)=>{
    const chapter=chapters.get(i);
    if(chapter&&chapters.size>1){
      const h=document.createElement('h2');h.textContent=chapter.title||'第 '+chapter.position+' 章';
      entry(h.textContent,i);body.append(h);
    }else if(chapters.size<2&&i%100===0&&i)entry('第 '+(i+1)+' 段',i);
    const block=document.createElement('section');block.dataset.index=i;
    block.append(paragraph(pair.source,pair.tags,'original'));
    if(book.editable)block.append(paragraph(pair.value,pair.tags,'cn'));
    body.append(block);return block;
  });
  const toc=[...$('indexItems').children];
  $('findText').oninput=()=>{
    const q=$('findText').value.trim().toLowerCase();
    if(!q)return $('indexItems').replaceChildren(...toc);
    $('indexItems').replaceChildren();
    let count=0;
    blocks.forEach((block,i)=>{
      const text=block.textContent,pos=text.toLowerCase().indexOf(q);
      if(pos>=0&&count++<100)entry('#'+(i+1)+' · '+text.slice(Math.max(0,pos-10),pos+30),i);
    });
    $('indexItems').prepend('匹配 '+count+' 段'+(count>100?'，显示前 100 段':''));
  };
  pages.replaceChildren(body);
  $('readSeek').max=blocks.length;
  applyAppearance();jumpRead(index);
}
function applyAppearance(){
  reader.dataset.paper=$('paper').value;
  reader.dataset.font=$('readFont').value;
  reader.dataset.mode=book.editable?$('readMode').value:'src';
  reader.style.setProperty('--size',$('readSize').value+'px');
  reader.style.setProperty('--leading',Number($('leading').value)/10);
  reader.style.setProperty('--measure',$('measure').value+'px');
}
try{
  const settings=JSON.parse(localStorage.getItem('yijian.reader.v1')||'{}');
  for(const k of prefs)if(settings[k]!==undefined){
    const old=$(k).value;$(k).value=settings[k];if(!$(k).value)$(k).value=old;
  }
}catch{}
for(const k of prefs)$(k).oninput=()=>{
  applyAppearance();jumpRead(readingIndex);
  try{localStorage.setItem('yijian.reader.v1',JSON.stringify(Object.fromEntries(prefs.map(id=>[id,$(id).value]))));}catch{}
};
function markRead(i){
  readingIndex=page=i;
  $('readSeek').value=i+1;
  $('readPercent').textContent=(i+1)+' / '+blocks.length+' · '+Math.round((i+1)*100/blocks.length)+'%';
  clearTimeout(saveTimer);
  if(book.shelf?.tracking)saveTimer=setTimeout(bookmark,650);
}
function jumpRead(index){
  const i=Math.min(blocks.length-1,Math.max(0,index));
  viewport.scrollTop=i===0?0:blocks[i].getBoundingClientRect().top-viewport.getBoundingClientRect().top+viewport.scrollTop-16;
  markRead(i);
}
viewport.onscroll=()=>{
  if(frame)return;
  frame=requestAnimationFrame(()=>{
    frame=0;
    if(!reader.open||$('studio').open)return;
    const y=viewport.getBoundingClientRect().top+32;
    let lo=0,hi=blocks.length-1;
    while(lo<hi){
      const mid=(lo+hi)>>1;
      if(blocks[mid].getBoundingClientRect().bottom<y)lo=mid+1;else hi=mid;
    }
    if(viewport.scrollTop>0&&viewport.scrollTop+viewport.clientHeight>=viewport.scrollHeight-2)lo=blocks.length-1;
    if(lo!==readingIndex)markRead(lo);
  });
};
$('readSeek').oninput=()=>jumpRead(Number($('readSeek').value)-1);
function turn(sign){viewport.scrollBy({top:sign*viewport.clientHeight*.86,behavior:'instant'});}
$('previousScreen').onclick=()=>turn(-1);
$('nextScreen').onclick=()=>turn(1);
reader.onkeydown=e=>{
  if($('studio').open||/INPUT|SELECT/.test(e.target.tagName))return;
  if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();turn(e.key==='ArrowLeft'?-1:1);}
};
$('toggleStyle').onclick=()=>{$('bookIndex').hidden=true;$('readOptions').hidden=!$('readOptions').hidden;};
$('toggleIndex').onclick=()=>{$('readOptions').hidden=true;$('bookIndex').hidden=!$('bookIndex').hidden;};
$('leaveReader').onclick=()=>reader.close();
reader.onclose=async()=>{
  await bookmark();
  blocks=[];pages.replaceChildren();
  if($('shelf').open)listBooks();
};
function editAt(i){
  $('filter').value='';
  $('studioTitle').textContent=$('readerName').textContent+' · 校订';
  $('editor').hidden=!book.editable;$('notReady').hidden=book.editable;
  filterTerms();showPage(i,true);feedback(book.warning||'');$('studio').showModal();
}
$('editReading').onclick=()=>editAt(readingIndex);
pages.ondblclick=e=>{
  const node=e.target.closest('section[data-index]');
  if(node)editAt(Number(node.dataset.index));
};
