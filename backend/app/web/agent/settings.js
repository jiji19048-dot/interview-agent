(function(root) {
  'use strict';
  const api=()=>root.InterviewAgentAPI;
  let current=null;
  async function status() {
    current=await request('/api/settings/model');
    $('model-settings-status').textContent=current.configured?`${current.model} · 已配置`:'尚未配置模型';
    $('agent-model-label').textContent=current.configured?current.model:'配置模型';
    return current;
  }
  async function open() {
    try {
      const value=await status();
      $('model-settings-provider').value=['deepseek','openai-compatible'].includes(value.provider)?value.provider:'openai-compatible';
      $('model-settings-url').value=value.base_url;$('model-settings-model').value=value.model;
      $('model-settings-key').value='';
      $('model-settings-key').placeholder=value.configured?'已配置；留空保留原密钥':'输入 API Key';
      for(const id of ['model-settings-provider','model-settings-url','model-settings-model','model-settings-key','model-settings-save','model-settings-remove']) $(id).disabled=value.locked;
      $('model-settings-source').textContent=`配置来源：${{environment:'部署环境（已锁定）',local:'本机加密配置',env_file:'.env 兼容配置',default:'未配置'}[value.source] || value.source} · 版本 ${value.revision}`;
      $('model-settings-feedback').textContent='';$('model-settings-dialog').showModal();
    } catch(error){toast(error.message);}
  }
  function payload(){return {provider:$('model-settings-provider').value,base_url:$('model-settings-url').value.trim(),model:$('model-settings-model').value.trim(),api_key:$('model-settings-key').value || null};}
  function close(){$('model-settings-key').value='';$('model-settings-dialog').close();}
  function bind() {
    $('model-settings-open').onclick=open;
    $('model-settings-close').onclick=close;
    $('model-settings-dialog').addEventListener('close',()=>{$('model-settings-key').value='';});
    $('model-settings-form').onsubmit=async event=>{
      event.preventDefault();const button=$('model-settings-save');button.disabled=true;
      try {await api().json('/api/settings/model',payload(),'PATCH');$('model-settings-key').value='';await status();$('model-settings-feedback').textContent='设置已保存。后续执行使用新配置，正在运行的任务继续使用原配置。';}
      catch(error){$('model-settings-feedback').textContent=error.message;}
      finally{button.disabled=current?.locked || false;}
    };
    $('model-settings-test').onclick=async()=>{
      const button=$('model-settings-test');button.disabled=true;$('model-settings-feedback').textContent='正在测试连接…';
      try {await api().json('/api/settings/model/test',payload());$('model-settings-feedback').textContent='连接成功。测试配置尚未保存。';}
      catch(error){$('model-settings-feedback').textContent=error.message;}
      finally{button.disabled=false;}
    };
    $('model-settings-remove').onclick=async()=>{
      if(!window.confirm('清除本机保存的 API Key？之后的新执行将无法使用该密钥。'))return;
      try{await request('/api/settings/model/secret',{method:'DELETE'});$('model-settings-key').value='';await status();$('model-settings-feedback').textContent='本机密钥已清除。';}catch(error){toast(error.message);}
    };
  }
  root.InterviewAgentSettings={bind,status,open,close};
})(window);
