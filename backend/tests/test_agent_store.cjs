const test = require('node:test');
const assert = require('node:assert/strict');
const {ConversationStore} = require('../app/web/agent/store.js');

test('duplicate events do not repeat text and tool updates target their own call', () => {
  const store = new ConversationStore();
  const event = (seq, type, data = {}) => ({event_id:`op:${seq}`, operation_id:'op', seq, type, data});
  const delta = event(1,'message.delta',{text:'你好'});
  store.reduce(delta);store.reduce(delta);
  store.reduce(event(2,'tool.started',{tool:'search',tool_call_id:'one'}));
  store.reduce(event(3,'tool.started',{tool:'collect',tool_call_id:'two'}));
  store.reduce(event(4,'tool.completed',{tool:'search',tool_call_id:'one'}));
  assert.equal(store.operations.get('op').text, '你好');
  assert.equal(store.operations.get('op').steps.get('one').status, 'completed');
  assert.equal(store.operations.get('op').steps.get('two').status, 'started');
});

test('live replay and historical hydration use the same projection', () => {
  const events = [
    {event_id:'op:1',operation_id:'op',seq:1,type:'message.delta',data:{text:'你好'}},
    {event_id:'op:2',operation_id:'op',seq:2,type:'message.completed',data:{message_id:4,content:'你好',mode:'chat'}},
  ];
  const live = new ConversationStore();events.forEach(e=>live.reduce(e));
  const history = new ConversationStore();history.hydrate({messages:[{id:4,role:'assistant',mode:'chat',content:'你好'}],stream_events:events});
  assert.deepEqual(live.messageList(), history.messageList());
});


test('current action state survives historical execution replay',()=>{
  const store=new ConversationStore();
  const current={id:3,status:'needs_attention',action_state:{can_resume:false,reason_code:'MODEL_BUDGET_EXHAUSTED'}};
  store.hydrate({tasks:[current],stream_events:[{event_id:'old',type:'execution.stopped',data:{id:3,status:'paused'}}]});
  assert.deepEqual(store.tasks.get(3),current);
});


test('cancelled task preserves a diagnostic mount without resume controls',()=>{
  global.window=global;global.escapeHtml=String;global.platformLabel=String;
  require('../app/web/agent/render.js');
  const html=InterviewAgentRender.controls({id:44,status:'cancelled',plan:{},result:{reconciliation_required:true}});
  assert.ok(html.includes('data-execution-details="44"'));
  assert.ok(html.includes('data-execution-action="runtime"'));
  assert.ok(!html.includes('data-execution-action="resume"'));
});
