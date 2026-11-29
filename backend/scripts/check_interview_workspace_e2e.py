"""Opt-in source smoke test; temporary data, with separately bounded optional model calls."""
import argparse
import asyncio
import json
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx

from app.agent.executor import TaskExecutor
from app.agent.repository import AgentRepository
from app.agent.schemas import TaskPlan
from app.jobs.service import SourceService
from app.processing.documents import DocumentProcessor
from app.processing.storage import MediaStore
from app.questions.repository import QuestionRepository
from app.sources.github import GitHubCollector
from app.sources.contracts import SourcePost


async def probe(topic, model=None, cache_root=None, reuse_cache=False):
    requests = []
    def fetch(url):
        if len(requests) >= 4:
            raise RuntimeError('PUBLIC_REQUEST_CAP_REACHED')
        requests.append(url)
        with httpx.stream('GET', url, headers={'User-Agent':'InterviewBank-Repair-Smoke',
                'Accept':'application/vnd.github+json'}, timeout=8, follow_redirects=True) as response:
            response.raise_for_status()
            content = bytearray()
            for block in response.iter_bytes():
                content.extend(block)
                if len(content) > 3 * 1024 * 1024:
                    raise RuntimeError('PUBLIC_RESPONSE_CAP_REACHED')
            return json.loads(content)
    started = monotonic()
    result = {'topic':topic, 'target':1, 'paid_model_calls':0}
    class CappedModel:
        chat_model = getattr(model, 'chat_model', 'disabled')
        def answer_messages(self, messages, *, max_output_tokens=512):
            if result['paid_model_calls'] >= 4:
                raise RuntimeError('PAID_MODEL_CALL_CAP_REACHED')
            result['paid_model_calls'] += 1
            return model.answer_messages(messages, max_output_tokens=min(max_output_tokens,512))
        def answer(self, prompt):
            return self.answer_messages([{'role':'user','content':prompt}])
    try:
        cache_file=cache_root/(hashlib.sha256(topic.encode()).hexdigest()[:16]+'.json') if cache_root else None
        if reuse_cache and cache_file and cache_file.exists():
            posts=[SourcePost.model_validate(item) for item in json.loads(cache_file.read_text(encoding='utf-8'))]
        else:
            posts = await GitHubCollector(fetch)({'keywords':topic+' 面试题','daily_limit':1})
            if cache_file:
                cache_file.parent.mkdir(parents=True,exist_ok=True)
                cache_file.write_text(json.dumps([post.model_dump(mode='json') for post in posts],ensure_ascii=False),encoding='utf-8')
        result['public_posts'] = len(posts)
        result['sources'] = [post.canonical_url for post in posts]
        async def collected(config):
            return posts
        with TemporaryDirectory(prefix='interview-live-source-',ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            questions = QuestionRepository(root/'questions.db')
            tasks = AgentRepository(root/'questions.db')
            capped=CappedModel() if model is not None else None
            service = SourceService(questions,DocumentProcessor(questions,MediaStore(root/'media'),model=capped),collected)
            executor = TaskExecutor(tasks,questions,service,model_getter=lambda:capped,max_calls=1)
            task = tasks.create_task(tasks.create_conversation()['id'],f'采集1道{topic}面试题，仅GitHub',
                TaskPlan(topic=topic,query=topic+' 面试题',sources=['github'],limit=1))
            tasks.approve_task(task['id'],1)
            executor.execution_control.guards.create_budget(f"legacy-task:{task['id']}", model_calls=4 if model else 0, tool_calls=1)
            stopped = await executor.run_next()
            result.update(status=stopped['status'], result=stopped['result'],
                          facts=questions.publication_summary(task['id'],1),
                          summaries=[m['content'] for m in tasks.list_messages(task['conversation_id']) if m['mode']=='summary'])
            result['question_previews'] = [questions.get_question(qid)['title']
                for qid in result['facts']['question_ids']]
            result['candidate_previews'] = [{'question':c['normalized_text'], 'status':c['status']}
                for c in questions.list_candidates()]
    except Exception as error:
        result.update(status='external_probe_failed',error_type=type(error).__name__)
        if isinstance(error,httpx.HTTPStatusError):
            result['http_status'] = error.response.status_code
    result.update(public_requests=len(requests),seconds=round(monotonic()-started,2))
    return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live-source',action='store_true',required=True)
    parser.add_argument('--topic',action='append')
    parser.add_argument('--model-env',type=Path,help='Opt in to at most 4 model calls per topic, 512 output tokens each')
    parser.add_argument('--reuse-cache',action='store_true')
    parser.add_argument('--cache-root',type=Path,default=Path('local-data/live-source-cache'))
    parser.add_argument('--output',type=Path,default=Path('local-data/live-source-smoke.json'))
    args = parser.parse_args()
    from app.llm.client import configured_model
    model=configured_model(config_path=args.model_env) if args.model_env else None
    if args.model_env and model is None:
        raise RuntimeError('Explicit model configuration is unavailable')
    results = [await probe(topic,model,args.cache_root,args.reuse_cache) for topic in args.topic or ['Java 后端','LangChain','Redis']]
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(results,ensure_ascii=False))


if __name__=='__main__':
    asyncio.run(main())
