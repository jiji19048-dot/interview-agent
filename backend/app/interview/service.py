import json
from datetime import datetime,timezone
from uuid import uuid4
from app.practice.schemas import Selection

class InterviewService:
    def __init__(self,repo,practice,model_getter=lambda:None):
        self.repo,self.practice,self.model_getter=repo,practice,model_getter
        with repo._connect() as conn:
            conn.executescript('''CREATE TABLE IF NOT EXISTS interview_sessions(
                id TEXT PRIMARY KEY, filters_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, ended_at TEXT);
                CREATE TABLE IF NOT EXISTS interview_items(
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES interview_sessions(id),
                position INTEGER NOT NULL, question_id INTEGER NOT NULL, snapshot_json TEXT NOT NULL,
                answer TEXT, gave_up INTEGER NOT NULL DEFAULT 0, answered_at TEXT,
                UNIQUE(session_id,position));''')

    def start(self,filters):
        selection=Selection.model_validate(filters)
        session=self.practice.create_session(selection.model_dump())
        if not session:return None
        sid=uuid4().hex
        with self.repo._connect() as conn:
            conn.execute('INSERT INTO interview_sessions(id,filters_json) VALUES (?,?)',(sid,selection.model_dump_json()))
            for item in session['items']:
                snap={k:v for k,v in item.items() if k not in {'id','attempt','reference'}}
                conn.execute('INSERT INTO interview_items(id,session_id,position,question_id,snapshot_json) VALUES (?,?,?,?,?)',
                    (uuid4().hex,sid,item['position'],item['question_id'],json.dumps(snap,ensure_ascii=False)))
            # Selection reuses the practice allocator, but a mock interview must not
            # appear as an ordinary practice session or affect its history.
            conn.execute('DELETE FROM practice_attempts WHERE item_id IN (SELECT id FROM practice_items WHERE session_id=?)',(session['id'],))
            conn.execute('DELETE FROM practice_items WHERE session_id=?',(session['id'],))
            conn.execute('DELETE FROM practice_sessions WHERE id=?',(session['id'],))
        return self.get(sid)

    def _item(self,conn,row):
        result=json.loads(row['snapshot_json']); result.update({'id':row['id'],'position':row['position'],'question_id':row['question_id']})
        if row['answered_at']:
            result.update({'answer':row['answer'],'gave_up':bool(row['gave_up']),'answered_at':row['answered_at']})
        return result

    def get(self,sid):
        with self.repo._connect() as conn:
            session=conn.execute('SELECT * FROM interview_sessions WHERE id=?',(sid,)).fetchone()
            if not session:raise LookupError('模拟面试不存在')
            items=[self._item(conn,r) for r in conn.execute('SELECT * FROM interview_items WHERE session_id=? ORDER BY position',(sid,))]
        return {'id':sid,'filters':json.loads(session['filters_json']),'status':session['status'],
                'created_at':session['created_at'],'ended_at':session['ended_at'],
                'answered':sum('answer' in i for i in items),'total':len(items),'items':items}

    def answer(self,sid,item_id,answer,give_up=False):
        answer=answer.strip()
        if (not answer and not give_up) or (answer and give_up):raise ValueError('请填写答案，或选择暂时不会')
        with self.repo._connect() as conn:
            row=conn.execute('''SELECT i.*,s.status FROM interview_items i JOIN interview_sessions s ON s.id=i.session_id
                WHERE i.id=? AND i.session_id=?''',(item_id,sid)).fetchone()
            if not row:raise LookupError('题目不属于该模拟面试')
            if row['status']!='active':raise ValueError('模拟面试已结束')
            if row['answered_at']:
                if row['answer']==answer and bool(row['gave_up'])==give_up:return self.get(sid)
                raise ValueError('这道题已经回答过了')
            conn.execute('UPDATE interview_items SET answer=?,gave_up=?,answered_at=CURRENT_TIMESTAMP WHERE id=?',(answer,int(give_up),item_id))
        return self.get(sid)

    def finish(self,sid):
        with self.repo._connect() as conn:
            changed=conn.execute("UPDATE interview_sessions SET status='completed',ended_at=CURRENT_TIMESTAMP WHERE id=? AND status='active'",(sid,))
            if changed.rowcount!=1:raise ValueError('模拟面试已结束')
        result=self.get(sid)
        answered=[item for item in result['items'] if 'answer' in item]
        gave_up=sum(1 for item in answered if item['gave_up'])
        result['summary']={'answered':len(answered),'unanswered':result['total']-len(answered),
                           'gave_up':gave_up,'completion_rate':round(len(answered)/max(1,result['total']),2),
                           'note':'这是模拟面试完成记录，不是模型评分或能力结论。'}
        return result

    def summary(self,sid):
        result=self.get(sid)
        answered=[item for item in result['items'] if 'answer' in item]
        return {'id':sid,'total':result['total'],'answered':len(answered),
                'unanswered':result['total']-len(answered),
                'gave_up':sum(1 for item in answered if item['gave_up']),
                'completed':result['status']=='completed',
                'note':'仅汇总作答事实，不推断掌握度。'}

    def ai_summary(self,sid):
        model=self.model_getter()
        if model is None: raise ValueError('未配置模型，无法生成模拟面试总结')
        result=self.get(sid)
        payload=[{'题目':item.get('title',''),'作答':item.get('answer',''),'暂时不会':item.get('gave_up',False)}
                 for item in result['items'] if 'answer' in item]
        prompt=('请对以下模拟面试作答做简洁复盘，只输出 JSON：'
                '{"summary":"不超过120字","strengths":["最多3条"],'
                '"gaps":["最多3条"],"next_steps":["最多3条"]}。'
                '不要打分，不要推断掌握度，不要编造未作答内容。\n'+json.dumps(payload,ensure_ascii=False))
        raw=model.answer(prompt)
        try: value=json.loads(raw)
        except Exception: raise ValueError('模型总结格式无效，请重试') from None
        if (set(value)!= {'summary','strengths','gaps','next_steps'} or
                not isinstance(value['summary'],str) or any(not isinstance(value[k],list) for k in ('strengths','gaps','next_steps'))):
            raise ValueError('模型总结格式无效，请重试')
        for key in ('strengths','gaps','next_steps'):
            if len(value[key])>3 or any(not isinstance(item,str) or not item.strip() for item in value[key]):
                raise ValueError('模型总结格式无效，请重试')
        if len(value['summary'])>120: raise ValueError('模型总结过长，请重试')
        return {**self.summary(sid),'ai_summary':value}

    def followup(self,sid,item_id):
        model=self.model_getter()
        if model is None: raise ValueError('未配置模型，无法生成追问')
        result=self.get(sid); item=next((x for x in result['items'] if x['id']==item_id),None)
        if item is None: raise LookupError('题目不属于该模拟面试')
        if 'answer' not in item or item.get('gave_up'): raise ValueError('请先提交这道题的作答')
        prompt=('根据面试题和用户作答生成一个简短追问，只输出 JSON：'
                '{"question":"不超过120字","reason":"不超过80字"}。不要评分，不要回答问题，不要编造背景。\n'
                +json.dumps({'题目':item.get('title',''),'作答':item.get('answer','')},ensure_ascii=False))
        try:value=json.loads(model.answer(prompt))
        except Exception:raise ValueError('追问格式无效，请重试') from None
        if set(value)!={'question','reason'} or any(not isinstance(value[k],str) or not value[k].strip() for k in value):
            raise ValueError('追问格式无效，请重试')
        if len(value['question'])>120 or len(value['reason'])>80: raise ValueError('追问过长，请重试')
        return value

    def list(self,limit=20):
        with self.repo._connect() as conn:
            rows=conn.execute('''SELECT s.*,COUNT(i.id) total,SUM(i.answered_at IS NOT NULL) answered FROM interview_sessions s
                JOIN interview_items i ON i.session_id=s.id GROUP BY s.id ORDER BY s.created_at DESC LIMIT ?''',(min(max(limit,1),50),)).fetchall()
        return [dict(r) for r in rows]
