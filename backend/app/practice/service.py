import hashlib
import json
from uuid import uuid4

from app.practice.schemas import Selection


class PracticeService:
    def __init__(self,repository,knowledge,model_getter=lambda:None):
        self.repo,self.knowledge,self.model_getter=repository,knowledge,model_getter
        with repository._connect() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS practice_sessions (
                    id TEXT PRIMARY KEY, filters_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE IF NOT EXISTS practice_items (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES practice_sessions(id),
                    position INTEGER NOT NULL, question_id INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL, revealed_at TEXT,
                    UNIQUE(session_id,position));
                CREATE INDEX IF NOT EXISTS practice_items_question ON practice_items(question_id);
                CREATE TABLE IF NOT EXISTS practice_attempts (
                    id TEXT PRIMARY KEY, item_id TEXT NOT NULL UNIQUE REFERENCES practice_items(id),
                    answer TEXT NOT NULL, gave_up INTEGER NOT NULL, saw_reference INTEGER NOT NULL,
                    self_assessment TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    evaluation_status TEXT NOT NULL DEFAULT 'not_requested',
                    evaluation_json TEXT, evaluation_error TEXT,
                    evaluation_tries INTEGER NOT NULL DEFAULT 0, evaluation_token TEXT,
                    evaluation_started_at TEXT, evaluation_duration_ms INTEGER,
                    prompt_version TEXT);
            ''')

    def create_session(self,filters,*,expected_versions=None):
        selection=Selection.model_validate(filters)
        if selection.question_ids and (len(set(selection.question_ids))!=len(selection.question_ids) or any(q<1 for q in selection.question_ids)):
            raise ValueError('题目 ID 必须为不重复的正整数')
        points,links,_,_=self.knowledge._snapshot()
        point_map={}
        for point in points:
            for question in links[point['id']]:
                point_map.setdefault(question['id'],[]).append({'id':point['id'],'name':point['name'],'title':question['title']})
        if selection.point_id:
            chosen=self.knowledge._point(selection.point_id,points)
            eligible={q['id'] for q in links[chosen['id']]}
        else:eligible=None
        with self.repo._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            directory={row['id']:row for row in self.repo._directory(conn)}
            category_ids=None
            if selection.category_id:
                category=self.repo._resolve_category(conn,category_id=selection.category_id)
                category_ids=self.repo.category_ids(conn,category['id'])
            rows=conn.execute('''SELECT q.*,COALESCE(h.times,0) AS practiced_count,h.last_practice
                FROM questions q LEFT JOIN (
                    SELECT i.question_id,COUNT(*) AS times,MAX(a.created_at) AS last_practice
                    FROM practice_items i JOIN practice_attempts a ON a.item_id=i.id GROUP BY i.question_id
                ) h ON h.question_id=q.id WHERE q.review_status!='deleted'
                ORDER BY practiced_count,COALESCE(last_practice,''),q.id''').fetchall()
            if selection.question_ids:
                order={qid:i for i,qid in enumerate(selection.question_ids)}
                rows=sorted(rows,key=lambda r:order.get(r['id'],len(order)))
            selected=[]
            for row in rows:
                if selection.question_ids and row['id'] not in selection.question_ids:continue
                if expected_versions is not None:
                    from app.practice.review import question_version
                    if question_version(row)!=expected_versions.get(row['id']):continue
                if category_ids is not None and row['category_id'] not in category_ids:continue
                if selection.difficulty and row['difficulty']!=selection.difficulty:continue
                if eligible is not None and row['id'] not in eligible:continue
                current_points=[{'id':p['id'],'name':p['name']} for p in point_map.get(row['id'],[]) if p['title']==row['title']]
                if selection.point_id and chosen['id'] not in {p['id'] for p in current_points}:continue
                if selection.require_answer and not (row['answer'] or '').strip():continue
                assessment=json.loads(row['assessment_json'] or 'null') or {}
                if assessment.get('verdict') in {'reject','duplicate'}:continue
                sources=[dict(s) for s in conn.execute('''SELECT platform,source_url,source_title,evidence_location
                    FROM candidates WHERE question_id=? ORDER BY id LIMIT 3''',(row['id'],))]
                snapshot={'title':row['title'],'category':row['category'],'category_id':row['category_id'],
                    'category_path':directory.get(row['category_id'],{}).get('path',row['category']),
                    'difficulty':row['difficulty'],'question_type':row['question_type'],
                    'tags':json.loads(row['tags_json']),'knowledge_points':current_points,
                    'reference':{'text':row['answer'] or '', 'status':row['answer_status'],'sources':sources},
                    'quality_verdict':assessment.get('verdict'),'question_created_at':row['created_at']}
                snapshot['fingerprint']=hashlib.sha256(json.dumps(snapshot,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
                selected.append((row['id'],snapshot))
                if len(selected)>=selection.limit:break
            if not selected:return None
            session_id=uuid4().hex
            conn.execute('INSERT INTO practice_sessions(id,filters_json) VALUES (?,?)',(session_id,selection.model_dump_json()))
            for position,(question_id,snapshot) in enumerate(selected,1):
                conn.execute('INSERT INTO practice_items(id,session_id,position,question_id,snapshot_json) VALUES (?,?,?,?,?)',
                    (uuid4().hex,session_id,position,question_id,json.dumps(snapshot,ensure_ascii=False)))
        return self.get_session(session_id)

    @staticmethod
    def _attempt(row):
        if not row:return None
        result=dict(row)
        for name in ('evaluation_token','evaluation_started_at','snapshot_json'):result.pop(name,None)
        saved=result.pop('evaluation_json')
        result['evaluation']=json.loads(saved) if saved else None
        result['gave_up']=bool(result['gave_up']);result['saw_reference']=bool(result['saw_reference'])
        return result

    def _item(self,conn,row):
        snapshot=json.loads(row['snapshot_json'])
        reference=snapshot.pop('reference')
        attempt=self._attempt(conn.execute('SELECT * FROM practice_attempts WHERE item_id=?',(row['id'],)).fetchone())
        result={**snapshot,'id':row['id'],'question_id':row['question_id'],'position':row['position'],
                'has_reference':bool(reference['text'].strip()),'revealed_at':row['revealed_at'],'attempt':attempt}
        if row['revealed_at'] or attempt:result['reference']=reference
        return result

    def get_session(self,session_id):
        with self.repo._connect() as conn:
            session=conn.execute('SELECT * FROM practice_sessions WHERE id=?',(session_id,)).fetchone()
            if not session:raise LookupError('练习会话不存在')
            items=[self._item(conn,row) for row in conn.execute('SELECT * FROM practice_items WHERE session_id=? ORDER BY position',(session_id,))]
        answered=sum(bool(i['attempt']) for i in items)
        return {'id':session_id,'filters':json.loads(session['filters_json']),'created_at':session['created_at'],
                'total':len(items),'answered':answered,'status':'completed' if answered==len(items) else 'active','items':items}

    def list_sessions(self,limit=20):
        with self.repo._connect() as conn:
            rows=conn.execute('''SELECT s.id,s.filters_json,s.created_at,COUNT(i.id) AS total,
                COUNT(a.id) AS answered FROM practice_sessions s JOIN practice_items i ON i.session_id=s.id
                LEFT JOIN practice_attempts a ON a.item_id=i.id GROUP BY s.id ORDER BY s.created_at DESC,s.rowid DESC LIMIT ?''',
                (max(1,min(limit,50)),)).fetchall()
        return [{'id':r['id'],'filters':json.loads(r['filters_json']),'created_at':r['created_at'],'total':r['total'],
                 'answered':r['answered'],'status':'completed' if r['answered']==r['total'] else 'active'} for r in rows]

    @staticmethod
    def _row(conn,session_id,item_id):
        row=conn.execute('SELECT * FROM practice_items WHERE id=? AND session_id=?',(item_id,session_id)).fetchone()
        if not row:raise LookupError('练习题目不属于该会话')
        return row

    def reveal(self,session_id,item_id):
        with self.repo._connect() as conn:
            self._row(conn,session_id,item_id)
            conn.execute('UPDATE practice_items SET revealed_at=COALESCE(revealed_at,CURRENT_TIMESTAMP) WHERE id=?',(item_id,))
            return self._item(conn,self._row(conn,session_id,item_id))

    def submit(self,session_id,item_id,answer,give_up=False):
        answer=answer.strip()
        if (not answer and not give_up) or len(answer)>10000 or (answer and give_up):
            raise ValueError('请填写答案，或选择“暂时不会”；提交后保留原始作答')
        with self.repo._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            item=self._row(conn,session_id,item_id)
            previous=conn.execute('SELECT * FROM practice_attempts WHERE item_id=?',(item_id,)).fetchone()
            if previous:
                if previous['answer']!=answer or bool(previous['gave_up'])!=give_up:raise ValueError('这道题已提交，重新练习请开启新会话')
            else:
                conn.execute('''INSERT INTO practice_attempts(id,item_id,answer,gave_up,saw_reference)
                    VALUES (?,?,?,?,?)''',(uuid4().hex,item_id,answer,int(give_up),int(bool(item['revealed_at']))))
            return self._item(conn,item)

    def reflect(self,attempt_id,self_assessment):
        if self_assessment not in {'again','partial','confident'}:raise ValueError('自评选项无效')
        with self.repo._connect() as conn:
            changed=conn.execute('UPDATE practice_attempts SET self_assessment=? WHERE id=?',(self_assessment,attempt_id))
            if changed.rowcount!=1:raise LookupError('作答记录不存在')
            return self._attempt(conn.execute('SELECT * FROM practice_attempts WHERE id=?',(attempt_id,)).fetchone())

    def summary(self):
        with self.repo._connect() as conn:
            row=conn.execute('''SELECT COUNT(*) AS answers,
                COALESCE(SUM(gave_up=0 AND saw_reference=0),0) AS blind_answers,
                COALESCE(SUM(saw_reference),0) AS reference_first,
                COALESCE(SUM(gave_up),0) AS gave_up FROM practice_attempts''').fetchone()
            ratings={r[0]:r[1] for r in conn.execute('SELECT self_assessment,COUNT(*) FROM practice_attempts WHERE self_assessment IS NOT NULL GROUP BY self_assessment')}
            sessions=conn.execute('SELECT COUNT(*) FROM practice_sessions').fetchone()[0]
        return {**dict(row),'sessions':sessions,'self_assessments':ratings,
                'note':'这是作答与自评记录，不是个人掌握度或客观能力评分。'}

    def evaluate(self,attempt_id):
        from app.practice.evaluation import evaluate
        return evaluate(self,attempt_id)

    def dispute(self, attempt_id, reason):
        """Create a durable F→E answer-review handoff without changing data."""
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
            raise ValueError('争议理由长度必须为1至500字符')
        from app.agent.runtime.business_handoffs import request_answer_review
        with self.repo._connect() as conn:
            row=conn.execute('''SELECT a.id,a.answer,a.gave_up,i.question_id,i.snapshot_json
                FROM practice_attempts a JOIN practice_items i ON i.id=a.item_id WHERE a.id=?''',
                             (attempt_id,)).fetchone()
        if row is None:
            raise LookupError('作答记录不存在')
        snapshot=json.loads(row['snapshot_json'])
        root_id=f'practice-dispute:{attempt_id}'
        trace_id=f'practice-dispute-trace:{attempt_id}'
        from app.agent.runtime.handoffs import HandoffStore
        store=HandoffStore(self.repo.database.parent/'agent-runtime.sqlite')
        store.bind_root(root_id,1,trace_id)
        state=request_answer_review(store,root_task_id=root_id,task_revision=1,
            source_run_id=f'f-dispute:{attempt_id}',question_id=row['question_id'],
            question=snapshot.get('title',''),answer=row['answer'] or '',reason=reason.strip())
        return {'handoff_id':state.handoff_id,'status':state.status,
                'source_group':state.source_group,'target_group':state.target_group,
                'reason':reason.strip(),'question_id':row['question_id']}

    def dispute_status(self, handoff_id):
        from app.agent.runtime.handoffs import HandoffStore
        store=HandoffStore(self.repo.database.parent/'agent-runtime.sqlite')
        try:
            state=store.state(handoff_id)
        except Exception:
            raise LookupError('答案争议接力不存在') from None
        return {'handoff_id':state.handoff_id,'status':state.status,
                'source_group':state.source_group,'target_group':state.target_group,
                'result':state.result.model_dump(mode='json') if state.result else None}

    def prepare_dispute_resolution(self, handoff_id, answer, request_id):
        status=self.dispute_status(handoff_id)
        if status['status'] not in {'completed','partial'}:
            raise ValueError('答案争议尚未完成E组复核')
        from app.agent.runtime.handoffs import HandoffStore
        store=HandoffStore(self.repo.database.parent/'agent-runtime.sqlite')
        state=store.state(handoff_id)
        artifact=None
        for ref in state.request.input_artifacts:
            try:
                candidate=store.read_artifact(ref,root_task_id=state.root_task_id,task_revision=state.task_revision,group='F')
                if candidate.kind=='candidate_batch': artifact=candidate.payload.candidates[0]; break
            except Exception: continue
        if artifact is None: raise ValueError('复核结果缺少受保护题目引用')
        from app.questions.change_approval import QuestionChangeApproval
        approval=QuestionChangeApproval(self.repo).preview(int(artifact.candidate_id),'answer_overwrite',
            {'text':answer,'status':'reviewed'},request_id=request_id)
        return {'handoff_id':handoff_id,'approval':approval,'note':'已生成答案修改审批，尚未写入题库'}

    def review_report(self,filters=None,*,now=None):
        from app.practice.review import PracticeReview
        return PracticeReview(self).report(filters,now=now)

    def create_review_session(self,filters=None,*,now=None):
        from app.practice.review import PracticeReview
        return PracticeReview(self).create_session(filters,now=now)
