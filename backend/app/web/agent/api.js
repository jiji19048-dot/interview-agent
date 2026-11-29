(function (root) {
  'use strict';
  const uuid = () => crypto.randomUUID ? crypto.randomUUID() : [...crypto.getRandomValues(new Uint8Array(16))].map(n=>n.toString(16).padStart(2,'0')).join('');
  async function json(path, data, method = 'POST') {
    return request(path, {method, headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  }
  async function stream(path, payload, onEvent, signal) {
    const response = await fetch(path, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),signal});
    if (!response.ok) {const body=await response.json();throw new Error(body.detail || '请求未成功，请重试');}
    const reader=response.body.getReader(), decoder=new TextDecoder();let buffer='';
    try {
      while (true) {
        const {done,value}=await reader.read();buffer+=decoder.decode(value || new Uint8Array(),{stream:!done});
        const blocks=buffer.split(/\r?\n\r?\n/);buffer=blocks.pop() || '';
        for(const block of blocks) {
          const data=block.split(/\r?\n/).filter(line=>line.startsWith('data:')).map(line=>line.slice(5).trim()).join('\n');
          if(data) onEvent(JSON.parse(data));
        }
        if(done) break;
      }
    } finally {reader.releaseLock();}
  }
  root.InterviewAgentAPI={json,stream,uuid};
})(window);
