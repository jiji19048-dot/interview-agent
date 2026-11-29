"""Bounded C/E role coordination. Models propose, application services execute."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import re
from typing import Literal

from pydantic import BaseModel,ConfigDict,Field

from app.agent.runtime.group_roles import RoleOutputError
from app.sources.relevance import focused_term,mentions_term


_group_runner=ContextVar('execution_group_runner',default=None)


@contextmanager
def group_scope(runner):
    token=_group_runner.set(runner)
    try:yield
    finally:_group_runner.reset(token)


def current_runner():return _group_runner.get()


class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid')


class SearchStrategy(Strict):
    strategy:Literal['refine','stop']
    reason:str=Field(min_length=1,max_length=160)


class QueryProposal(Strict):
    query:str=Field(min_length=2,max_length=160)
    reason:str=Field(min_length=1,max_length=160)


class ReviewStrategy(Strict):
    action:Literal['review','retain']
    reason:str=Field(min_length=1,max_length=160)


class ReviewDecision(Strict):
    verdict:Literal['pass','review','reject','duplicate']
    confidence:float=Field(ge=0,le=1)
    reason:str=Field(min_length=1,max_length=300)
    duplicate_of:int|None=None
    suggest_edit:Literal['none','format_only','generate_missing','semantic_revision']='none'


class EditProposal(Strict):
    edit_mode:Literal['format_only','generate_missing','semantic_revision']
    answer:str=Field(min_length=1,max_length=4000)
    reason:str=Field(min_length=1,max_length=300)


def _key(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


class CollectionGroup:
    def __init__(self,runner):self.runner=runner

    async def refine(self,plan):
        payload={'plan':plan.model_dump(),'trigger':'no_relevant_search_results',
                 'allowed_change':'同主题查询细化，不修改来源/时间/原答/题数要求'}
        key=_key(payload)
        strategy=await self.runner.run('c.plan_collection.v1',payload,SearchStrategy,key=key)
        if strategy.strategy=='stop':return plan.query,strategy.reason
        proposal=await self.runner.run('c.find_sources.v1',
            {**payload,'planner_decision':strategy.model_dump()},QueryProposal,key=key)
        query=proposal.query.strip();focus=focused_term(plan.topic)
        if (query==plan.query or not re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9 _+#.-]+',query)
                or not re.search(r'面试|面经|真题|interview',query,re.I)
                or not (mentions_term(query,focus) if focus else plan.topic.casefold() in query.casefold())):
            raise RoleOutputError('搜索建议偏离原主题或包含不允许的内容')
        return query,proposal.reason


class GovernanceGroup:
    def __init__(self,runner):
        self.runner=runner
        with runner.control.guards._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS runtime_edit_proposals (
                root TEXT NOT NULL, revision INTEGER NOT NULL, candidate_id INTEGER NOT NULL,
                input_hash TEXT NOT NULL, proposal TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(root,revision,candidate_id,input_hash))''')

    def review_sync(self,payload):
        from app.agent.runtime.governance_groupchat import GovernanceGroupChat
        return GovernanceGroupChat(self.runner,payload=payload).run_sync()

    def proposals(self):
        with self.runner.control.guards._transaction() as db:
            return [dict(row,proposal=json.loads(row['proposal'])) for row in db.execute(
                'SELECT * FROM runtime_edit_proposals WHERE root=? AND revision=? ORDER BY rowid',
                (self.runner.session.root['root_task_id'],self.runner.session.root['task_revision']))]
