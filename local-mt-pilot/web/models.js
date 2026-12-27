(() => {
  const dialog=$('modelCenter'), form=$('mcForm'), fields=form.elements;
  const remote=$('mcRemote'), message=$('mcMessage'), choices=$('mcChoices');
  remote.append($('providerPanel'));
  $('providerPanel').open=true;
  let defaults, pending=false;
  function tab(cloud){
    remote.hidden=!cloud;
    form.hidden=message.hidden=cloud;
    $('mcLocal').setAttribute('aria-pressed',String(!cloud));
    $('mcCloud').setAttribute('aria-pressed',String(cloud));
  }
  $('mcLocal').onclick=()=>tab(false);
  $('mcCloud').onclick=()=>tab(true);
  $('mcClose').onclick=()=>dialog.close();
  function clear(){
    message.textContent='';
    choices.replaceChildren();
    $('mcNames').replaceChildren();
    for(const key of ['num_ctx','keep_alive']){
      fields[key].parentElement.hidden=fields[key].disabled=fields.engine.value==='openai';
    }
  }
  function fill(p){
    for(const [k,v] of Object.entries(p)) fields[k].value=v;
    clear();
  }
  fields.engine.onchange=()=>{
    fields.host.value=fields.engine.value==='openai'?'http://127.0.0.1:1234/v1':defaults.host;
    fields.model.value='';
    clear();
  };
  fields.host.oninput=clear;
  $('mcReset').onclick=()=>fill(defaults);
  async function run(op){
    if(pending)return;
    pending=true;
    form.inert=true;
    message.textContent='正在处理…';
    try{
      const profile={};
      if(op!=='read'){
        for(const k of Object.keys(defaults)){
          const el=fields[k];
          profile[k]=el.type==='number'?el.valueAsNumber:el.value.trim();
        }
        if(op==='discover')profile.model=defaults.model;
      }
      const res=await api('/api/models',{op,profile});
      if(op==='read'||op==='save'){
        defaults=res.defaults||defaults;
        fill(res.profile);
        $('mcCurrent').textContent='当前模型 · '+res.profile.model+'　'+res.profile.host;
        if(op==='save'){
          message.textContent='配置已保存，正在检查服务…';
          const state=await api('/api/state');
          $('model-host').textContent=state.host;
          document.querySelector('.local-note strong').textContent=state.model;
          $('service').textContent=state.service.message;
          $('service').className='pill '+(state.service.ready?'success':'warning');
          message.textContent='已保存 · '+state.service.message;
        }
      }else if(op==='discover'){
        clear();
        for(const name of res.names){
          $('mcNames').append(new Option(name,name));
          const btn=document.createElement('button');
          btn.type='button';
          btn.textContent=name;
          btn.onclick=()=>{fields.model.value=name;message.textContent='已选择 '+name+'，保存后生效';};
          choices.append(btn);
        }
        message.textContent='连接成功，发现 '+res.names.length+' 个模型';
      }else message.textContent='The moon rose over the quiet lake. → '+res.sample;
    }catch(e){message.textContent=e.message;}
    finally{pending=false;form.inert=!defaults;}
  }
  $('modelTab').onclick=()=>{tab(false);dialog.showModal();run('read');};
  $('mcScan').onclick=()=>run('discover');
  $('mcTest').onclick=()=>run('test');
  form.onsubmit=e=>{e.preventDefault();run('save');};
})();
