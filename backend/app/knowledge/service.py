import json
import re
from collections import deque

from app.knowledge.seed import BASE, POINTS, TOPICS


def mentions(text, term):
    if re.fullmatch(r'[a-zA-Z0-9_ ]+', term):
        return bool(re.search(r'(?<![a-zA-Z0-9_])' + re.escape(term) + r'(?![a-zA-Z0-9_])', text, re.I))
    return term.casefold() in text.casefold()


class KnowledgeService:
    """Curated durable outline + live, read-only question/source edges.

    No inference from generated answers. No model or crawler dependency.
    """

    def __init__(self, repository):
        self.repo = repository
        with repository._connect() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS knowledge_topics (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, aliases_json TEXT NOT NULL,
                    scope TEXT NOT NULL, reference TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1, method TEXT NOT NULL DEFAULT 'curated-outline-v1');
                CREATE TABLE IF NOT EXISTS knowledge_points (
                    id TEXT PRIMARY KEY, topic TEXT NOT NULL, name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL, explanation TEXT NOT NULL,
                    reference TEXT NOT NULL, target_count INTEGER NOT NULL DEFAULT 3,
                    method TEXT NOT NULL DEFAULT 'curated-outline-v1');
                CREATE TABLE IF NOT EXISTS knowledge_relations (
                    source TEXT NOT NULL REFERENCES knowledge_points(id),
                    target TEXT NOT NULL REFERENCES knowledge_points(id),
                    kind TEXT NOT NULL, method TEXT NOT NULL, reference TEXT NOT NULL,
                    confidence REAL NOT NULL, evidence TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(source,target,kind));
            ''')
            if 'evidence' not in {r['name'] for r in conn.execute('PRAGMA table_info(knowledge_relations)')}:
                conn.execute("ALTER TABLE knowledge_relations ADD COLUMN evidence TEXT NOT NULL DEFAULT ''")
            for topic, meta in TOPICS.items():
                conn.execute('''INSERT OR IGNORE INTO knowledge_topics
                    (id,name,aliases_json,scope,reference) VALUES (?,?,?,?,?)''',
                    (topic, meta['name'], json.dumps(meta['aliases'], ensure_ascii=False), meta['scope'], meta['reference']))
                for key, name, aliases, explanation, reference, prerequisites in meta['points']:
                    full_reference = reference if str(reference).startswith(('http://', 'https://')) else meta['reference'].rstrip('/') + '/' + str(reference).lstrip('/')
                    conn.execute('''INSERT OR IGNORE INTO knowledge_points
                        (id,topic,name,aliases_json,explanation,reference) VALUES (?,?,?,?,?,?)''',
                        (key, topic, name, json.dumps(aliases, ensure_ascii=False), explanation, full_reference))
                    for parent in prerequisites:
                        parent_row = conn.execute('SELECT reference FROM knowledge_points WHERE id=? AND topic=?', (parent, topic)).fetchone()
                        if parent_row:
                            conn.execute('''INSERT OR IGNORE INTO knowledge_relations
                                (source,target,kind,method,reference,confidence,evidence) VALUES (?,?,?,?,?,?,?)''',
                                (parent, key, 'prerequisite', 'curated-learning-order', full_reference, 1.0,
                                 f'先了解同一主题的前置知识，再学习{name}；这是策划的学习建议。'))
            conn.execute('''INSERT OR IGNORE INTO knowledge_relations
                (source,target,kind,method,reference,confidence,evidence) VALUES (?,?,?,?,?,?,?)''',
                ('async', 'background', 'contrasts_with', 'curated-comparison', BASE+'tutorial/background-tasks/', 1.0,
                '异步关注等待 I/O 时的并发；后台任务关注响应后执行。两者是不同维度，可配合使用。'))

    @staticmethod
    def _normalize(value):
        return re.sub(r'\s+', '', str(value or '')).casefold()

    def topics(self):
        with self.repo._connect() as conn:
            rows = [dict(row) for row in conn.execute('''SELECT id,name,aliases_json,scope,reference,enabled
                FROM knowledge_topics WHERE enabled=1 ORDER BY rowid''')]
        for row in rows:
            row['aliases'] = json.loads(row.pop('aliases_json'))
            row['enabled'] = bool(row['enabled'])
        return rows

    def _topic(self, topic):
        wanted = self._normalize(topic)
        for meta in self.topics():
            if wanted in {self._normalize(meta['id']), self._normalize(meta['name']), *(self._normalize(alias) for alias in meta['aliases'])}:
                return meta['id']
        available = '、'.join(meta['name'] for meta in self.topics())
        raise LookupError(f'尚未建立“{topic}”的知识结构，可用主题：{available}')

    def _topic_meta(self, topic):
        topic = self._topic(topic)
        return next(meta for meta in self.topics() if meta['id'] == topic)

    def _snapshot(self, topic='fastapi'):
        topic = self._topic(topic)
        meta = self._topic_meta(topic)
        with self.repo._connect() as conn:
            points = [dict(row) for row in conn.execute('SELECT * FROM knowledge_points WHERE topic=? ORDER BY rowid', (topic,))]
            questions = [dict(row) for row in conn.execute('''SELECT id,title,tags_json,category_id,difficulty
                FROM questions WHERE review_status!='deleted' ORDER BY id''')]
            categories = {row['id']: row for row in self.repo._directory(conn)}
            relations = [dict(row) for row in conn.execute('''SELECT r.* FROM knowledge_relations r
                JOIN knowledge_points p ON p.id=r.target
                JOIN knowledge_points source_point ON source_point.id=r.source
                WHERE p.topic=? AND source_point.topic=?''', (topic, topic))]
        for row in categories.values():
            row['aliases'] = json.loads(row['aliases_json'])
        topic_terms = [meta['name'], *meta['aliases']]
        anchor_ids = {key for key, row in categories.items()
                      if any(self._normalize(term) in {self._normalize(row['name']), *(self._normalize(alias) for alias in row['aliases'])}
                             for term in topic_terms)}
        links = {p['id']: [] for p in points}
        for point in points:
            point['aliases'] = json.loads(point.pop('aliases_json'))
        for question in questions:
            tags = json.loads(question.pop('tags_json'))
            category = categories.get(question['category_id'])
            category_anchored = bool(category and anchor_ids.intersection([category['id'], *category['ancestors']]))
            topic_tag_match = any(self._normalize(t) in {self._normalize(term) for term in topic_terms} for t in tags)
            topic_title_match = any(mentions(question['title'], term) for term in topic_terms)
            if not (topic_title_match or topic_tag_match or category_anchored):
                continue
            for point in points:
                matched = list(dict.fromkeys(term for term in [point['name'], *point['aliases']] if mentions(question['title'], term)))
                tag_matches = [term for term in [point['name'], *point['aliases']] if any(term.casefold() == t.casefold() for t in tags)]
                if not matched and not tag_matches:
                    continue
                links[point['id']].append({**question, 'evidence': {
                    'method': 'title-rule-v1' if matched else 'tag-rule-v1',
                    'matched': matched or tag_matches, 'text': question['title'] if matched else '、'.join(tags),
                    'confidence': 0.9 if matched else 0.75,
                }})
        return points, links, relations, categories

    def find(self, query='', topic='fastapi'):
        points, links, _, _ = self._snapshot(topic)
        return [{**p, 'question_count': len(links[p['id']])} for p in points
                if not query or any(mentions(query, t) or mentions(t, query) for t in [p['name'], *p['aliases']])]

    def _point(self, key, points):
        point = next((p for p in points if p['id'] == key or p['name'] == key
                      or any(a.casefold() == key.casefold() for a in p['aliases'])), None)
        if point is None:
            raise LookupError('知识点不存在')
        return point

    @staticmethod
    def _distribution(rows):
        return {level: sum(q['difficulty'] == level for q in rows)
                for level in ('basic', 'advanced', 'expert', 'unknown')}

    def _sources(self, ids):
        result = {key: [] for key in ids}
        if ids:
            with self.repo._connect() as conn:
                # The UI limits question nodes, but a knowledge detail may have many questions.
                for offset in range(0, len(ids), 400):
                    batch = ids[offset:offset + 400]
                    rows = conn.execute('''SELECT id,question_id,platform,source_url,source_title,
                        evidence_location,evidence_asset_sha256,original_text FROM candidates
                        WHERE question_id IN (''' + ','.join('?' for _ in batch) + ') ORDER BY id', batch)
                    for row in rows:
                        if len(result[row['question_id']]) < 3:
                            result[row['question_id']].append(dict(row))
        return result

    def detail(self, key, topic='fastapi'):
        topic = self._topic(topic)
        meta = self._topic_meta(topic)
        points, links, relations, categories = self._snapshot(topic)
        point = self._point(key, points)
        questions = links[point['id']]
        sources = self._sources([q['id'] for q in questions])
        canonical = next((c for c in categories.values() if any(self._normalize(t) in {self._normalize(c['name']), *(self._normalize(a) for a in c['aliases'])}
                         for t in [meta['name'], *meta['aliases']])), None)
        return {**point, 'topic': topic, 'scope': meta['scope'], 'category': {'id': canonical['id'], 'path': canonical['path']} if canonical else None,
                'questions': [{**q, 'sources': sources[q['id']]} for q in questions],
                'difficulty': self._distribution(questions), 'question_count': len(questions),
                'prerequisites': [next(p for p in points if p['id'] == r['source'])
                                  for r in relations if r['target'] == point['id'] and r['kind'] == 'prerequisite'],
                'relation_note': '前置关系为策划学习顺序，官方链接供核对相关概念；不是强制依赖。'}

    def prerequisites(self, key, topic='fastapi'):
        topic = self._topic(topic)
        points, _, relations, _ = self._snapshot(topic)
        point = self._point(key, points)
        relevant = [r for r in relations if r['target'] == point['id'] and r['kind'] == 'prerequisite']
        return {'point': point, 'relations': relevant,
                'points': [p for p in points if any(r['source'] == p['id'] for r in relevant)],
                'note': '建议学习顺序，不代表框架强制依赖'}

    def coverage(self, topic='fastapi'):
        topic = self._topic(topic)
        meta = self._topic_meta(topic)
        points, links, _, _ = self._snapshot(topic)
        rows = [{**p, 'question_count': len(links[p['id']]), 'difficulty': self._distribution(links[p['id']]),
                 'status': 'missing' if not links[p['id']] else 'sparse' if len(links[p['id']]) < p['target_count'] else 'covered'}
                for p in points]
        return {'topic': topic, 'scope': meta['scope'], 'target_per_point': 3,
                'note': '覆盖仅衡量题库相对当前主题大纲的题量，不代表个人掌握程度。规则关联需要核对。',
                'total': len(rows), **{status: sum(p['status'] == status for p in rows) for status in ('missing', 'sparse', 'covered')},
                'points': rows}

    def graph(self, key, hops=1, limit=40, topic='fastapi'):
        if hops not in (1, 2) or not 5 <= limit <= 80:
            raise ValueError('图谱只支持 1–2 跳，节点上限为 5–80')
        topic = self._topic(topic)
        meta = self._topic_meta(topic)
        points, links, relations, categories = self._snapshot(topic)
        point = self._point(key, points)
        nodes = {f'topic:{topic}': {'id': f'topic:{topic}', 'kind': 'topic', 'name': meta['name']}}
        edges = []
        for p in points:
            nodes[p['id']] = {'id': p['id'], 'name': p['name'], 'kind': 'knowledge'}
            edges.append({'source': p['id'], 'target': f'topic:{topic}', 'kind': 'belongs_to',
                          'method': p['method'], 'confidence': 1.0, 'reference': p['reference']})
            for q in links[p['id']]:
                qkey = f"question:{q['id']}"
                nodes[qkey] = {'id': qkey, 'name': q['title'], 'kind': 'question', 'question_id': q['id']}
                edges.append({'source': qkey, 'target': p['id'], 'kind': 'assesses', **q['evidence']})
        edges.extend(relations)
        # Add provenance only to questions that may be reached in this local graph.
        nearby = {point['id']}
        for _ in range(hops):
            nearby |= {e['target'] if e['source'] in nearby else e['source'] for e in edges
                       if e['source'] in nearby or e['target'] in nearby}
        qids = [n['question_id'] for n in nodes.values() if n['id'] in nearby and n['kind'] == 'question'][:80]
        for qid, sources in self._sources(qids).items():
            for source in sources:
                skey = f"source:{source['id']}"
                nodes[skey] = {'id': skey, 'kind': 'source', 'name': source['source_title'] or source['platform'],
                               'url': source['source_url'], 'location': source['evidence_location']}
                edges.append({'source': f'question:{qid}', 'target': skey, 'kind': 'source_evidence',
                              'method': 'stored-source', 'confidence': 1.0, 'text': source['original_text'],
                              'location': source['evidence_location'], 'reference': source['source_url']})
        adjacency = {}
        for edge in edges:
            adjacency.setdefault(edge['source'], []).append(edge['target'])
            adjacency.setdefault(edge['target'], []).append(edge['source'])
        queue = deque([(point['id'], 0)]); selected = {}; visited = set()
        while queue:
            current, depth = queue.popleft()
            if current in visited:
                continue
            visited.add(current)
            if len(selected) < limit:
                selected[current] = {**nodes[current], 'hop': depth}
            if depth < hops:
                queue.extend((other, depth + 1) for other in adjacency.get(current, []) if other not in visited)
        return {'center': point['id'], 'hops': hops, 'nodes': list(selected.values()),
                'edges': [e for e in edges if e['source'] in selected and e['target'] in selected],
                'truncated': len(visited) > limit, 'limit': limit}

    def context(self, query):
        topic = next((meta['id'] for meta in self.topics()
                      if any(mentions(query, term) for term in [meta['name'], *meta['aliases']])), None)
        if not topic:
            return []
        points = self.find(query, topic)[:2]
        return [{**p, 'prerequisites': self.prerequisites(p['id'], topic)['points'],
                 'note': '策划的学习提示，不作为题目答案证据'} for p in points]
