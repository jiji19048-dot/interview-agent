"""Real pre-publication C -> Router -> E relay using existing governance services.

No private chat crosses the boundary. The E handler publishes only the frozen
candidate IDs, and a durable claim prevents a failed handler being blindly rerun.
This is deterministic orchestration, not yet an AutoGen C/E Planner migration.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
from pydantic import ValidationError

from app.agent.runtime.handoffs import HandoffRequest, HandoffResult, HandoffStore, ArtifactRef, Metric, HandoffError
from app.agent.runtime.guards import GuardError, BudgetExhausted


_relay = ContextVar('collection_governance_relay', default=None)
_manifest = ContextVar('governance_candidate_manifest', default=None)


class GovernanceRelayError(RuntimeError):
    """Specific failure plus host-proven stop state; never a model grant."""
    def __init__(self,message,*,code='WRITE_RECONCILIATION_REQUIRED',effect_complete=False):
        super().__init__(message)
        self.code=code
        self.effect_complete=effect_complete


def check_scoped_governance(candidate_row=None):
    relay = _relay.get()
    if relay is not None:
        relay._guard()
        if candidate_row is not None and _manifest.get() is not None:
            expected=_manifest.get().get(candidate_row['id'])
            if expected is None or any(candidate_row.get(field)!=value for field,value in expected.items()):
                raise GovernanceRelayError('候选内容在治理期间发生变化，已阻止写入')


def governance_active():
    return _relay.get() is not None


@contextmanager
def governance_scope(relay):
    token = _relay.set(relay)
    try:
        yield
    finally:
        _relay.reset(token)


def publish_scoped(publication, ids, context=None):
    relay = _relay.get()
    if relay is None:
        return publication.publish_candidates(ids, context)
    try:
        return relay.publish(ids, context)
    except GuardError:
        # Budget, lease and authorization signals must reach the root controller.
        raise
    except (HandoffError,ValidationError) as error:
        from app.agent.runtime.collection_reconciliation import collection_stop_evidence
        task=relay.task_getter()
        proof=collection_stop_evidence(relay.control.path,relay.questions,task,relay.session.run_id)
        code=getattr(error,'code','GOVERNANCE_INPUT_INVALID')
        known=proof['safe']
        raise GovernanceRelayError(('本轮治理工作量达到上限，进度已保存；请核对剩余范围。' if code in {'HANDOFF_LIMIT_REACHED','COLLECTION_BATCH_LIMIT_REACHED'} else '治理输入或交接校验未通过，已提交成果和待处理清单已保留。') if known else
            '治理接力未完成，已保存候选及交接，请先核对执行记录。',
            code=code if known else 'WRITE_RECONCILIATION_REQUIRED',effect_complete=known) from error
    except Exception as error:
        raise GovernanceRelayError('治理接力未完成，已保存候选及交接，请先核对执行记录。') from error


class CollectionGovernanceRelay:
    def __init__(self, control, session, questions, publication, task_getter):
        self.control, self.session = control, session
        self.questions, self.publication, self.task_getter = questions, publication, task_getter
        self.store = HandoffStore(control.path)
        with control.guards._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS collection_governance_batches (
                batch_key TEXT PRIMARY KEY, root TEXT NOT NULL, revision INTEGER NOT NULL,
                source_run TEXT NOT NULL, manifest TEXT NOT NULL, baseline INTEGER NOT NULL, context_json TEXT NOT NULL,
                handoff_id TEXT, report_ref TEXT, receipt TEXT)''')

    def _guard(self):
        self.control.check(self.session)
        task = self.task_getter()
        if (not task or task['status'] != 'running' or task['version'] != self.session.root['task_revision']
                or task.get('approved_version') != task['version']):
            raise RuntimeError('治理任务已暂停、取消或授权版本发生变化')
        return task

    def _row(self, key):
        with self.control.guards._transaction() as db:
            return dict(db.execute('SELECT * FROM collection_governance_batches WHERE batch_key=?', (key,)).fetchone())

    def publish(self, candidate_ids, context=None, *, _stage_only=False):
        task = self.task_getter()
        if (not task or task['version']!=self.session.root['task_revision'] or
                task.get('approved_version')!=task['version']):
            raise GovernanceRelayError('治理计划版本或授权已变化')
        ids = list(dict.fromkeys(candidate_ids))
        if not ids:
            return {'published':0,'merged':0,'skipped':0}
        root, revision = self.session.root['root_task_id'], self.session.root['task_revision']
        key = hashlib.sha256(json.dumps([root,revision,ids,context],ensure_ascii=False).encode()).hexdigest()
        with self.control.guards._transaction() as db:
            frozen_batch = db.execute('SELECT 1 FROM collection_governance_batches WHERE batch_key=?',(key,)).fetchone()
        batches=[];current=[];evidence_bytes=0
        for cid in ids:
            candidate=self.questions.get_candidate(cid)
            if candidate is None:raise ValueError('候选不存在')
            size=len(json.dumps([candidate['normalized_text'],(candidate.get('source_answer') or '')[:1000],
                                 (candidate.get('answer_draft') or '')[:1000]],ensure_ascii=False).encode())+3600
            if current and (len(current)>=5 or evidence_bytes+size>12000):
                batches.append(current);current=[];evidence_bytes=0
            current.append(cid);evidence_bytes+=size
        if current:batches.append(current)
        if len(batches)>1 and not frozen_batch:
            totals = {'published':0,'merged':0,'skipped':0}
            for batch_ids in batches:
                self.publish(batch_ids,context,_stage_only=True)
            if _stage_only:
                return totals
            for batch_ids in batches:
                for name, value in self.publish(batch_ids, context).items():
                    totals[name] += value
            return totals
        rows = [self.questions.get_candidate(cid) for cid in ids]
        if any(row is None for row in rows):
            raise ValueError('候选不存在，不能发布不完整批次')
        snapshot_fields=('id','normalized_text','source_answer','answer_draft','source_context',
                         'requested_difficulty','evidence_asset_sha256','evidence_location')
        manifest = [{'id':row['id'],'question':row['normalized_text'],
            'source_answer':row['source_answer'],'answer':row['source_answer'] or row['answer_draft'] or '',
            'source_url':row['source_url'],'status':row['status'],'question_id':row['question_id'],
            'snapshot':{field:(row.get(field) or context if field=='source_context' else row.get(field))
                        for field in snapshot_fields}} for row in rows]
        with self.control.guards._transaction() as db:
            # Snapshot and identity are frozen before any E handler can run.
            db.execute('INSERT OR IGNORE INTO collection_governance_batches VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)',
                (key,root,revision,'legacy:'+self.session.run_id,json.dumps(manifest,ensure_ascii=False),
                 self.questions.latest_question_id(),json.dumps(context)))
        batch = self._row(key)
        frozen = json.loads(batch['manifest'])
        if [r['snapshot'] for r in manifest] != [r['snapshot'] for r in frozen]:
            raise RuntimeError('候选内容已变化，原治理批次不可直接重用')
        if _stage_only:
            return {'published':0,'merged':0,'skipped':0}
        if batch['receipt']:
            # Finish a receipt interrupted after publication without repeating writes.
            state = self.store.state(batch['handoff_id'])
            if state.result is None:
                self._complete(batch, state, json.loads(batch['receipt']))
            from app.agent.runtime.router import RouterController
            RouterController.synchronize_handoff(self.store,state.handoff_id)
            return json.loads(batch['receipt'])
        # A paused source can save an exact staged manifest, but never dispatch E.
        # Explicit resume processes this manifest under a fresh valid root lease.
        self._guard()
        if context:
            for row in rows:
                if row['status']=='pending' and not row.get('source_context'):
                    self.questions.set_candidate_context(row['id'],context)
        if not batch['handoff_id']:
            existing = next((value for value in self.store.states(root)
                if value.source_run_id==batch['source_run'] and value.request.idempotency_key==key),None)
            if existing is not None:
                with self.control.guards._transaction() as db:
                    db.execute('UPDATE collection_governance_batches SET handoff_id=? WHERE batch_key=?', (existing.handoff_id,key))
                batch=self._row(key)
        if not batch['handoff_id']:
            self.store.bind_root(root,revision,self.session.root['trace_id'])
            self.store.register_run(root,revision,'C',group_run_id=batch['source_run'])
            plan = task['plan']
            constraints = self.store.save_artifact(root_task_id=root,task_revision=revision,
                producer_group='C',producer_run_id=batch['source_run'],kind='constraints_snapshot',
                payload={'topics':(plan['topic'],),'source_refs':tuple(plan['sources']),
                         'max_items':plan['limit'],'answer_required':plan.get('require_source_answer',False),
                         'time_scope':str(plan.get('months') or '')},routed_groups=('E',))
            artifact = self.store.save_artifact(root_task_id=root,task_revision=revision,
                producer_group='C',producer_run_id=batch['source_run'],kind='candidate_batch',
                payload={'candidates':tuple({'candidate_id':str(row['id']),'question':row['question'],
                    'answer':row['answer'],'topics':(plan['topic'],),
                    'source_refs':(row['source_url'],) if row['source_url'] else ()} for row in frozen)},routed_groups=('E',))
            state = self.store.request(root,revision,'C',batch['source_run'],HandoffRequest(
                capability='questions.govern',objective=f"检查并发布 {plan['topic']} 候选批次",
                constraints_ref=constraints.ref,input_artifacts=(artifact.ref,),
                continuation_key='collect.'+key[:24],idempotency_key=key,
                budget_ref=root,summary='候选已抽取，尚未执行本批治理写入'),collection_batch_key=key)
            with self.control.guards._transaction() as db:
                db.execute('UPDATE collection_governance_batches SET handoff_id=? WHERE batch_key=?', (state.handoff_id,key))
            batch = self._row(key)
        state = self.store.state(batch['handoff_id'])
        if state.status == 'paused' and state.result is not None and not state.result.terminal:
            # Only an application-recorded, known budget stop is resumable.
            # An uncertain handler claim remains held for reconciliation below.
            event = next(event for event in reversed(self.store.events(root))
                         if event.handoff_id == state.handoff_id and event.event_type == 'result')
            state = self.store.resume(state.handoff_id, expected_result_event_id=event.event_id,
                                      interaction_ref='root-resume:'+self.session.run_id)
        if state.handler_claimed:
            # No publication receipt means only immutable business records can
            # prove the outcome. Pending work is uncertain, never automatically retried.
            if any(self.questions.get_candidate(row['id'])['status']=='pending' for row in frozen):
                raise GovernanceRelayError('上次治理写入结果待核对，未重复发布候选')
            receipt = self._receipt(batch)
            self._save_receipt(key,receipt)
            self._complete(batch,state,receipt)
            return receipt

        def handle(dispatched, artifacts):
            self._guard()
            # Consume only the validated E-visible artifact, not C private history.
            validated_ids = [int(item.candidate_id) for item in artifacts[0].payload.candidates]
            if validated_ids != ids:
                raise RuntimeError('治理批次与受控候选清单不一致')
            token=_manifest.set({row['id']:row['snapshot'] for row in frozen})
            try:
                with governance_scope(self):
                    self.publication.publish_candidates(validated_ids, context)
            except BudgetExhausted:
                # Publication transactions are synchronous and have returned at
                # this boundary. Keep exact progress, without marking a generic
                # exception or an unacknowledged write safe to retry.
                self.store.complete(dispatched.handoff_id, dispatched.assigned_run_id,
                    HandoffResult(outcome='paused', summary='根预算耗尽，已提交成果保留，等待明确追加后继续'))
                raise
            finally:
                _manifest.reset(token)
            receipt = self._receipt(batch)
            self._save_receipt(key,receipt)
            return self._result(batch,dispatched,receipt)
        from app.agent.runtime.router import RouterController
        RouterController.relay_handoff(self.store,state.handoff_id,handle)
        return json.loads(self._row(key)['receipt'])

    def resume_pending(self):
        self._guard()
        with self.control.guards._transaction() as db:
            batches=[dict(row) for row in db.execute('''SELECT * FROM collection_governance_batches
                WHERE root=? AND revision=? ORDER BY rowid''',
                (self.session.root['root_task_id'],self.session.root['task_revision']))]
        for batch in batches:
            if batch['receipt'] and batch['handoff_id'] and self.store.state(batch['handoff_id']).result is not None:
                continue
            try:
                self.publish([row['id'] for row in json.loads(batch['manifest'])],json.loads(batch['context_json']))
            except GuardError:
                raise
            except Exception:
                raise GovernanceRelayError('恢复治理批次前核验未通过，请核对候选版本和回执。') from None

    def _receipt(self,batch):
        seen=set();receipt={'published':0,'merged':0,'skipped':0}
        for previous in json.loads(batch['manifest']):
            row=self.questions.get_candidate(previous['id'])
            qid=row['question_id']
            if qid is None or row['status'] not in {'approved','merged'}:
                receipt['skipped']+=1
            elif row['status']=='merged' or previous['question_id'] is not None or qid<=batch['baseline'] or qid in seen:
                receipt['merged']+=1
            else:
                receipt['published']+=1
            if qid is not None: seen.add(qid)
        return receipt

    def _save_receipt(self,key,receipt):
        with self.control.guards._transaction() as db:
            db.execute('UPDATE collection_governance_batches SET receipt=? WHERE batch_key=?',
                       (json.dumps(receipt),key))

    def _result(self,batch,state,receipt):
        stored=self._row(batch['batch_key'])
        if stored['report_ref']:
            ref=ArtifactRef.model_validate_json(stored['report_ref'])
        else:
            items=[];seen=set()
            for previous in json.loads(batch['manifest']):
                row=self.questions.get_candidate(previous['id']);qid=row['question_id']
                decision=('duplicate' if row['status']=='merged' or previous['question_id'] is not None or qid is not None and
                    (qid<=batch['baseline'] or qid in seen) else 'accepted') if qid is not None else (
                    'rejected' if row['status']=='rejected' else 'pending_review')
                items.append({'candidate_id':str(row['id']),'decision':decision,
                    'question_id':str(qid) if qid is not None else None,
                    'reason':'原治理服务提交后的候选与正式题关联回执'})
                if qid is not None: seen.add(qid)
            artifact=self.store.save_artifact(root_task_id=state.root_task_id,task_revision=state.task_revision,
                producer_group='E',producer_run_id=state.assigned_run_id,kind='governance_report',
                payload={'items':tuple(items)},routed_groups=('C',))
            ref=artifact.ref
            with self.control.guards._transaction() as db:
                db.execute('UPDATE collection_governance_batches SET report_ref=? WHERE batch_key=?',
                           (ref.model_dump_json(),batch['batch_key']))
        return HandoffResult(outcome='partial' if receipt['skipped'] else 'completed',output_artifacts=(ref,),
            metrics=(Metric(metric='accepted_new_questions',value=receipt['published'],unit='questions',scope_ref=state.request.input_artifacts[0]),
                     Metric(metric='duplicates',value=receipt['merged'],unit='questions',scope_ref=state.request.input_artifacts[0])),
            summary=f"新增{receipt['published']}题，重复{receipt['merged']}题，未入库{receipt['skipped']}题")

    def _complete(self,batch,state,receipt):
        result=self.store.complete(state.handoff_id,state.assigned_run_id,self._result(batch,state,receipt))
        from app.agent.runtime.router import RouterController
        RouterController.synchronize_handoff(self.store,state.handoff_id)
        return result
