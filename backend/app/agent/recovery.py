"""Read-only reconciliation of source effects before spending another tool attempt."""

from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.questions.repository import STALE_RUN_AFTER


def canonical_page(url):
    parsed = urlsplit(url.strip())
    parameters = [(key, value) for key, value in parse_qsl(parsed.query)
                  if not key.lower().startswith('utm_') and key.lower() not in {'fbclid', 'gclid'}]
    return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path or '/', urlencode(parameters), ''))


def web_hits(args):
    seen, result = set(), []
    for hit in args['hits']:
        key = canonical_page(hit['url'])
        if key not in seen:
            seen.add(key)
            result.append(hit)
        # The search contract already bounds a response to ten hits. Recovery
        # and execution must cover the same list, including hits after old URLs.
        if len(result) == 10:
            break
    return result


def reconcile_source_call(tasks, questions, task, name, args):
    if name not in {'collect_web_pages', 'collect_keyword_source'}:
        return {'complete': False, 'pending': False, 'new_questions': 0}
    platform = 'web' if name == 'collect_web_pages' else args['platform']
    expected = {canonical_page(hit['url']) for hit in web_hits(args)} if platform == 'web' else None
    prefix = f"v{task['version']}:source:{platform}:"
    results, terminal, pending, count = [], set(), False, 0
    for event in tasks.list_events(task['id']):
        if event['kind'] != 'source_attempt' or not (event['idempotency_key'] or '').startswith(prefix):
            continue
        source = questions.get_source_record(event['result']['source_id'])
        if not source or (platform == 'web' and canonical_page(source['keywords']) not in expected):
            continue
        if platform != 'web' and source.get('discovery_query') != args['query'].strip():
            continue
        run = questions.latest_source_run(source['id'])
        if run is None:
            continue
        recovered = (questions.count_task_source_publications(task['id'],task['version'],source['id'])
                     if event['result'].get('accounting')=='committed_receipts' else
                     questions.count_source_questions_since(source['id'], event['result']['baseline_question_id']))
        recovered = min(recovered, args['remaining']-count)
        count += recovered
        result = {'source_id': source['id'], 'status': run['status'], 'new_questions': recovered, 'error': run['error']}
        if platform == 'web':
            result['url'] = source['keywords']
        else:
            result['platform'] = platform
        results.append(result)
        if run['status'] == 'running':
            started = datetime.fromisoformat(run['started_at'])
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            pending |= started >= datetime.now(timezone.utc)-STALE_RUN_AFTER
        elif platform == 'web' or run['status'] in {'done', 'no_results', 'leads_only'}:
            terminal.add(canonical_page(source['keywords']) if platform == 'web' else source['id'])
    complete = not pending and (count >= args['remaining'] or (
        terminal == expected if platform == 'web' else bool(terminal)))
    result = {'new_questions': count, 'sources': results} if platform == 'web' else (results[0] if results else {})
    safe_stop=None
    owner=args.get('run_id')
    if (owner and not pending and any(item['status']=='failed' for item in results)
            and hasattr(tasks,'is_run_stopped') and tasks.is_run_stopped(owner)):
        from app.agent.runtime.collection_reconciliation import collection_stop_evidence
        proof=collection_stop_evidence(tasks.path.parent/'agent-runtime.sqlite',questions,task,owner)
        if proof['safe']:safe_stop=proof
    return {'complete': complete, 'pending': pending, 'new_questions': count, 'result': result,
            'safe_stop_evidence':safe_stop,
            # Local ingestion is idempotent and the original source-run claim
            # machinery reclaims stale crawls. Preserve committed counts before
            # retrying only the bounded remainder, never a fresh full allowance.
            'reconciled_partial': bool(results) and not pending and not complete}
