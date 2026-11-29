"""Read-only, evidence-based revision rules; these are not calibrated ability scores."""
import hashlib
import json
from datetime import datetime,timedelta,timezone

from app.practice.schemas import ReviewSelection


RULE_VERSION='practice-review-v1'
NOTE='依据每题最新作答和自评提供复习建议；记录不足时不推断薄弱，题库缺题不等于个人薄弱，AI 点评不作为能力分数。'


def question_version(row):
    """Compare content/assignments, independent of mutable quality and source metadata."""
    values=[row['title'],row['answer'] or '',row['category_id'],row['difficulty'],
            sorted(json.loads(row['tags_json'])),row['question_type']]
    return hashlib.sha256(json.dumps(values,ensure_ascii=False).encode()).hexdigest()


def snapshot_version(snapshot):
    return question_version({'title':snapshot['title'],'answer':snapshot['reference']['text'],
        'category_id':snapshot['category_id'],'difficulty':snapshot['difficulty'],
        'tags_json':json.dumps(snapshot['tags']),'question_type':snapshot['question_type']})


def utc(value):
    parsed=datetime.fromisoformat(value.replace('Z','+00:00')) if isinstance(value,str) else value
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def recommendation(row):
    if row['gave_up']:return 'gave_up',1,'上次选择暂时不会，建议再用自己的话回答。',0
    if row['self_assessment']=='again':return 'again',1,'上次自评还需重练。',1
    if row['self_assessment']=='partial':return 'partial',3,'上次自评部分掌握，建议巩固遗漏的思路。',2
    if row['saw_reference']:return 'reference_first',1,'上次先看过参考，建议独立再答一次。',3
    if row['self_assessment']=='confident':return 'refresh',7,'上次盲答并自评比较熟悉，按七天间隔回顾。',4
    return 'unassessed',None,'这次尚未自评，先补充感受再决定复习安排。',5


class PracticeReview:
    def __init__(self,service):self.service=service;self.repo=service.repo

    def report(self,filters=None,*,now=None):
        selection=ReviewSelection.model_validate(filters or {})
        now=utc(now or datetime.now(timezone.utc))
        with self.repo._connect() as conn:
            directory={r['id']:r for r in self.repo._directory(conn)}
            allowed_categories=None
            if selection.category_id:
                category=self.repo._resolve_category(conn,category_id=selection.category_id)
                allowed_categories=set(self.repo.category_ids(conn,category['id']))
            known_points={r[0] for r in conn.execute('SELECT id FROM knowledge_points')}
            if selection.point_id and selection.point_id not in known_points:raise LookupError('知识点不存在')
            attempts=conn.execute('''SELECT a.*,i.question_id,i.session_id,i.snapshot_json FROM practice_attempts a
                JOIN practice_items i ON i.id=a.item_id ORDER BY a.created_at DESC,a.rowid DESC''').fetchall()
            questions={r['id']:dict(r) for r in conn.execute('SELECT * FROM questions')}
        latest={}
        for row in attempts:latest.setdefault(row['question_id'],dict(row))
        records=[];excluded=0
        for qid,row in latest.items():
            q=questions.get(qid);snapshot=json.loads(row['snapshot_json'])
            assessment=json.loads(q['assessment_json'] or 'null') if q else None
            if (not q or q['review_status']=='deleted' or (assessment or {}).get('verdict') in {'reject','duplicate'}
                    or question_version(q)!=snapshot_version(snapshot)):
                excluded+=1;continue
            if allowed_categories is not None and q['category_id'] not in allowed_categories:continue
            points=[p for p in snapshot['knowledge_points'] if p['id'] in known_points]
            if selection.point_id and selection.point_id not in {p['id'] for p in points}:continue
            if selection.difficulty and q['difficulty']!=selection.difficulty:continue
            if selection.require_answer and not (q['answer'] or '').strip():continue
            signal,days,reason,priority=recommendation(row)
            due=utc(row['created_at'])+timedelta(days=days) if days is not None else None
            feedback=json.loads(row['evaluation_json']) if row['evaluation_status']=='completed' and row['evaluation_json'] else None
            records.append({'question_id':qid,'attempt_id':row['id'],'session_id':row['session_id'],'item_id':row['item_id'],'title':snapshot['title'],
                'category_id':q['category_id'],'category_path':directory.get(q['category_id'],{}).get('path',snapshot['category_path']),
                'difficulty':snapshot['difficulty'],'knowledge_points':points,'version':question_version(q),
                'attempted_at':utc(row['created_at']).isoformat(),'self_assessment':row['self_assessment'],
                'gave_up':bool(row['gave_up']),'saw_reference':bool(row['saw_reference']),
                'signal':signal,'reason':reason,'due_at':due.isoformat() if due else None,
                'due':bool(due and due<=now),'priority':priority,'model_feedback':feedback})
        queue=sorted((r for r in records if r['due']),key=lambda r:(r['priority'],r['due_at'],r['question_id']))
        groups={}
        for row in records:
            dimensions=[('category',str(row['category_id']),row['category_path']),('difficulty',row['difficulty'],row['difficulty'])]
            dimensions += [('point',p['id'],p['name']) for p in row['knowledge_points']]
            for kind,key,label in dimensions:
                group=groups.setdefault((kind,key),{'kind':kind,'id':key,'name':label,'unique_questions':0,
                    'review_signals':0,'blind_answers':0,'reference_first':0,'due_count':0,'question_ids':[]})
                group['unique_questions']+=1;group['question_ids'].append(row['question_id'])
                group['review_signals']+=int(row['signal'] in {'again','partial','gave_up'})
                group['blind_answers']+=int(not row['gave_up'] and not row['saw_reference'])
                group['reference_first']+=int(row['saw_reference']);group['due_count']+=int(row['due'])
        for group in groups.values():
            group['status']='insufficient' if group['unique_questions']<3 else 'needs_review' if group['review_signals']>=2 else 'observing'
            group['reason']=f"{group['unique_questions']} 道不同题，{group['review_signals']} 道最近不会或自评需巩固，{group['reference_first']} 道先看参考。"
            if group['kind']=='difficulty' and group['id']=='unknown':
                group['status']='unrated';group['reason']+='难度尚未评定，不判断难度维度的薄弱点。'
        return {'as_of':now.isoformat(),'rule_version':RULE_VERSION,'note':NOTE,'unique_questions':len(records),
            'excluded_count':excluded,'due_count':len(queue),'unassessed_count':sum(r['self_assessment'] is None and not r['gave_up'] for r in records),
            'recommendations':queue[:20],'questions':records,'groups':list(groups.values())}

    def create_session(self,filters=None,*,now=None):
        selection=ReviewSelection.model_validate(filters or {})
        report=self.report(selection.model_dump(),now=now)
        chosen=report['recommendations'][:selection.limit]
        if not chosen:return None
        return self.service.create_session({**selection.model_dump(),'question_ids':[q['question_id'] for q in chosen]},
            expected_versions={q['question_id']:q['version'] for q in chosen})
