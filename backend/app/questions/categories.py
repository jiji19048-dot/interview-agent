"""Persistent taxonomy, compatible legacy names and reversible directory changes."""

import json
import re
import uuid
from contextlib import closing
from pathlib import Path


SCHEMA='''
CREATE TABLE IF NOT EXISTS categories (
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, parent_id INTEGER REFERENCES categories(id),
 aliases_json TEXT NOT NULL DEFAULT '[]', keywords_json TEXT NOT NULL DEFAULT '[]',
 weights_json TEXT NOT NULL DEFAULT '{}', origin TEXT NOT NULL DEFAULT 'custom',
 sort_order INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, seed_key TEXT
);
CREATE TABLE IF NOT EXISTS category_meta (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS category_changes (
 id TEXT PRIMARY KEY, action TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, restored_at TEXT
);
'''

QUESTION_TYPES={'concept':'概念解释','principle':'原理分析','implementation':'代码实现','design':'场景设计',
    'troubleshooting':'故障排查','experience':'项目经历','unknown':'未标注'}


def infer_question_type(text):
    for kind,pattern in [('troubleshooting',r'排查|定位|诊断|故障'),('design',r'设计|架构|方案|选型'),
            ('implementation',r'代码|实现|编写'),('principle',r'原理|机制|为什么|区别|比较|底层'),
            ('experience',r'你的项目|项目经历|你负责'),('concept',r'什么是|是什么|作用|概念')]:
        if re.search(pattern,text):
            return kind
    return 'unknown'


def taxonomy_request(text):
    if re.search(r'采集|搜集|爬取|抓取',text):
        return None
    if re.search(r'(?:查看|列出|显示|检查|分析|看看).{0,15}(?:题库分类|分类目录|现有分类|分类建议|分类情况)|^(?:分类目录|分类建议|目录建议)[？?。！!]*$',text):
        return 'suggestions' if re.search(r'建议|检查|分析',text) else 'list'
    return None


class CategoryRepository:
    def update_question_type(self,question_id,question_type):
        if question_type not in QUESTION_TYPES:
            raise ValueError('不支持的题型')
        with closing(self._connect()) as conn,conn:
            return conn.execute("UPDATE questions SET question_type=? WHERE id=? AND review_status!='deleted'",
                (question_type,question_id)).rowcount==1

    def initialize_taxonomy(self):
        with closing(self._connect()) as conn,conn:
            conn.executescript(SCHEMA)
            if 'snapshots_initialized' not in {r['name'] for r in conn.execute('PRAGMA table_info(category_meta)')}:
                conn.execute('ALTER TABLE category_meta ADD COLUMN snapshots_initialized INTEGER NOT NULL DEFAULT 0')
            fields={r['name'] for r in conn.execute('PRAGMA table_info(questions)')}
            for name,definition in [('category_id','INTEGER REFERENCES categories(id)'),('original_category','TEXT'),
                    ('classification_method',"TEXT NOT NULL DEFAULT 'legacy'"),('question_type',"TEXT NOT NULL DEFAULT 'unknown'")]:
                if name not in fields:
                    conn.execute(f'ALTER TABLE questions ADD COLUMN {name} {definition}')
            if 'question_type' not in fields:
                for row in conn.execute('SELECT id,title FROM questions').fetchall():
                    conn.execute('UPDATE questions SET question_type=? WHERE id=?',(infer_question_type(row['title']),row['id']))
            if not conn.execute('SELECT 1 FROM category_meta').fetchone():
                seed_path = Path(__file__).with_name('data') / 'categories.json'
                seed = json.loads(seed_path.read_text(encoding='utf-8'))
                if seed['version'] != 1:
                    raise ValueError('不支持的内置分类配置版本')
                conn.execute('INSERT INTO category_meta(id,revision) VALUES(1,0)')
                for category in seed['categories']:
                    conn.execute('''INSERT INTO categories
                        (id,name,aliases_json,keywords_json,weights_json,origin,sort_order,active,seed_key)
                        VALUES(?,?,?,?,?,?,?,?,?)''',
                        (category['id'],category['name'],json.dumps(category['aliases'],ensure_ascii=False),
                         json.dumps(category['keywords'],ensure_ascii=False),
                         json.dumps(category['weights'],ensure_ascii=False),category['origin'],
                         category['sort_order'],int(category['active']),category['seed_key']))
                for category in seed['categories']:
                    conn.execute('UPDATE categories SET parent_id=? WHERE id=?',
                                 (category['parent_id'],category['id']))
            for row in conn.execute('SELECT id,category FROM questions WHERE category_id IS NULL').fetchall():
                category=self._resolve_category(conn,row['category'],create=True)
                conn.execute('''UPDATE questions SET category_id=?,original_category=COALESCE(original_category,category)
                    WHERE id=?''',(category['id'],row['id']))
            conn.execute('CREATE INDEX IF NOT EXISTS questions_category_id ON questions(category_id)')
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS categories_sibling_name ON categories(COALESCE(parent_id,0),name COLLATE NOCASE)')
            if not conn.execute('SELECT snapshots_initialized FROM category_meta WHERE id=1').fetchone()[0]:
                self._upgrade_quality_metadata(conn)
                conn.execute('UPDATE category_meta SET snapshots_initialized=1 WHERE id=1')

    def _upgrade_quality_metadata(self,conn):
        """Add only new-column defaults to pre-upgrade audit snapshots, preserving original evidence."""
        tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        def augment(saved):
            q=saved['question']
            if 'category_id' not in q:
                try:
                    category=self._resolve_category(conn,q['category'])
                    q['category_id']=category['id']
                except ValueError:
                    q['category_id']=None
                q['original_category']=q['category']
                q['classification_method']='legacy'
                q['question_type']=infer_question_type(q['title'])
            return saved
        if 'question_audit_items' in tables:
            for row in conn.execute('SELECT audit_id,question_id,snapshot_json FROM question_audit_items').fetchall():
                saved=json.loads(row['snapshot_json'])
                if 'category_id' not in saved['question']:
                    conn.execute('UPDATE question_audit_items SET snapshot_json=? WHERE audit_id=? AND question_id=?',
                        (json.dumps(augment(saved),ensure_ascii=False),row['audit_id'],row['question_id']))
            for row in conn.execute('SELECT id,corpus_json FROM question_audits').fetchall():
                corpus=json.loads(row['corpus_json'])
                if any('category_id' not in saved['question'] for saved in corpus.values()):
                    conn.execute('UPDATE question_audits SET corpus_json=? WHERE id=?',
                        (json.dumps({key:augment(saved) for key,saved in corpus.items()},ensure_ascii=False),row['id']))
        if 'question_audit_applications' in tables:
            for row in conn.execute('SELECT id,before_json,after_json FROM question_audit_applications').fetchall():
                for field in ('before_json','after_json'):
                    records=json.loads(row[field])
                    if any('category_id' not in saved['question'] for saved in records.values()):
                        conn.execute(f'UPDATE question_audit_applications SET {field}=? WHERE id=?',
                            (json.dumps({key:augment(saved) for key,saved in records.items()},ensure_ascii=False),row['id']))

    @staticmethod
    def _rows(conn):
        return [dict(r) for r in conn.execute('SELECT * FROM categories ORDER BY sort_order,id')]

    def _directory(self,conn):
        rows=self._rows(conn);byid={r['id']:r for r in rows}
        for row in rows:
            ancestors=[];parent=row
            while parent:
                if parent['id'] in ancestors:
                    raise ValueError('分类目录存在循环')
                ancestors.append(parent['id']);parent=byid.get(parent['parent_id'])
            row['ancestors']=list(reversed(ancestors))
            row['path']=' / '.join(byid[i]['name'] for i in row['ancestors'])
            row['depth']=len(ancestors)-1
        return rows

    def list_categories(self,include_inactive=False):
        with closing(self._connect()) as conn:
            rows=self._directory(conn);byid={r['id']:r for r in rows}
            revision=conn.execute('SELECT revision FROM category_meta WHERE id=1').fetchone()[0]
            counts=dict(conn.execute("SELECT category_id,count(*) FROM questions WHERE review_status!='deleted' GROUP BY category_id"))
            result=[]
            for row in rows:
                if not include_inactive and not row['active']:
                    continue
                result.append({**{k:row[k] for k in ('id','name','parent_id','path','depth','active','origin','sort_order')},
                    'parent':byid[row['parent_id']]['name'] if row['parent_id'] else None,
                    'aliases':json.loads(row['aliases_json']),'keywords':json.loads(row['keywords_json']),
                    'direct_count':counts.get(row['id'],0),
                    'question_count':sum(counts.get(r['id'],0) for r in rows if row['id'] in r['ancestors']),
                    'revision':revision})
            return result

    def _resolve_category(self,conn,name=None,*,category_id=None,create=False):
        rows=[r for r in self._directory(conn) if r['active']]
        if category_id is not None:
            matches=[r for r in rows if r['id']==category_id]
        else:
            name=(name or '').strip()
            if not name:
                raise ValueError('分类不能为空')
            matches=[r for r in rows if r['path'].casefold()==name.casefold()]
            if not matches:
                matches=[r for r in rows if name.casefold() in [r['name'].casefold(),*[a.casefold() for a in json.loads(r['aliases_json'])]]]
            if not matches and create:
                if any(name.casefold() in [r['name'].casefold(),*[a.casefold() for a in json.loads(r['aliases_json'])]] for r in self._rows(conn)):
                    # A historical name can point to a merged destination through its alias.
                    raise ValueError('该分类已停用，请选择现有分类')
                cid=conn.execute('INSERT INTO categories(name,origin) VALUES(?,?)',(name,'legacy')).lastrowid
                conn.execute('UPDATE category_meta SET revision=revision+1 WHERE id=1')
                return dict(conn.execute('SELECT * FROM categories WHERE id=?',(cid,)).fetchone())
        if len(matches)!=1:
            raise ValueError('分类不存在或名称有歧义，请选择完整路径或分类ID')
        return matches[0]

    def category_ids(self,conn,category_id):
        row=self._resolve_category(conn,category_id=category_id)
        return [r['id'] for r in self._directory(conn) if row['id'] in r['ancestors'] and r['active']]

    def _category_snapshot(self,conn):
        return {'categories':[dict(r) for r in conn.execute('SELECT * FROM categories ORDER BY id')],
            'questions':[dict(r) for r in conn.execute('''SELECT id,category,category_id,original_category,
                classification_method FROM questions ORDER BY id''')]}

    def category_change(self,action,category_id=None,*,expected_revision=None,**data):
        with closing(self._connect()) as conn,conn:
            conn.execute('BEGIN IMMEDIATE')
            revision=conn.execute('SELECT revision FROM category_meta WHERE id=1').fetchone()[0]
            if expected_revision is not None and expected_revision!=revision:
                raise ValueError('分类目录已变化，请刷新预览后再操作')
            before=self._category_snapshot(conn)
            rows=self._directory(conn);byid={r['id']:r for r in rows}
            current=byid.get(category_id)
            if action!='create' and not current:
                raise LookupError('分类不存在')
            if current and current['origin']=='system':
                raise ValueError('系统兜底分类受保护，不能修改、移动或停用')
            if action in ('create','edit'):
                name=data.get('name',current['name'] if current else '').strip()
                parent_id=data.get('parent_id',current['parent_id'] if current else None)
                if not name or len(name)>100 or '/' in name:
                    raise ValueError('分类名称应为1–100字，不能包含 /')
                if parent_id is not None and (parent_id not in byid or not byid[parent_id]['active']):
                    raise ValueError('父分类不存在或已停用')
                if current and parent_id is not None and current['id'] in byid[parent_id]['ancestors']:
                    raise ValueError('不能把分类移动到自身或其子分类')
                if parent_id is not None and byid[parent_id]['depth']>=5:
                    raise ValueError('分类最多支持六层，建议保持两到三层')
                if current:
                    subtree_depth=max(r['depth']-current['depth'] for r in rows if current['id'] in r['ancestors'])
                    if (byid[parent_id]['depth']+1 if parent_id else 0)+subtree_depth>5:
                        raise ValueError('移动后子分类超过六层，请调整目录')
                if any(r['id']!=category_id and r['parent_id']==parent_id and r['name'].casefold()==name.casefold() for r in rows):
                    raise ValueError('同一父分类下已有同名分类')
                aliases=list(dict.fromkeys(a.strip() for a in data.get('aliases',json.loads(current['aliases_json']) if current else []) if a.strip()))
                if current and current['name']!=name:
                    aliases=list(dict.fromkeys([*aliases,current['name']]))
                keywords=list(dict.fromkeys(a.strip() for a in data.get('keywords',json.loads(current['keywords_json']) if current else []) if a.strip()))
                order=data.get('sort_order',current['sort_order'] if current else 0)
                if action=='create':
                    category_id=conn.execute('''INSERT INTO categories(name,parent_id,aliases_json,keywords_json,sort_order)
                        VALUES(?,?,?,?,?)''',(name,parent_id,json.dumps(aliases,ensure_ascii=False),json.dumps(keywords,ensure_ascii=False),order)).lastrowid
                else:
                    if not current['active']:
                        raise ValueError('停用分类不能直接编辑，请先撤销停用')
                    conn.execute('UPDATE categories SET name=?,parent_id=?,aliases_json=?,keywords_json=?,sort_order=? WHERE id=?',
                        (name,parent_id,json.dumps(aliases,ensure_ascii=False),json.dumps(keywords,ensure_ascii=False),order,category_id))
                    conn.execute('UPDATE questions SET category=? WHERE category_id=?',(name,category_id))
            elif action in ('merge','deactivate','delete'):
                if data.get('confirm')!='确认调整分类':
                    raise ValueError('请确认分类调整的影响范围')
                if current['origin']=='system' or not current['active']:
                    raise ValueError('系统分类或已停用分类不能执行此操作')
                descendants=[r for r in rows if category_id in r['ancestors']]
                if action=='delete':
                    used=conn.execute('SELECT 1 FROM questions WHERE category_id=?',(category_id,)).fetchone()
                    if len(descendants)>1 or used:
                        raise ValueError('只能删除没有题目和子分类的空分类；否则请合并或迁移停用')
                    conn.execute('DELETE FROM categories WHERE id=?',(category_id,))
                else:
                    target_id=data.get('target_id')
                    used=conn.execute('SELECT 1 FROM questions WHERE category_id IN ('+','.join('?' for _ in descendants)+')',
                        [r['id'] for r in descendants]).fetchone()
                    if target_id is None and (used or action=='merge'):
                        raise ValueError('非空分类必须选择迁移目标')
                    if target_id is not None:
                        target=self._resolve_category(conn,category_id=target_id)
                        if category_id in target['ancestors']:
                            raise ValueError('迁移目标不能是自身或子分类')
                        for row in descendants:
                            conn.execute('UPDATE questions SET category_id=?,category=? WHERE category_id=?',
                                (target_id,target['name'],row['id']))
                        if action=='merge':
                            aliases=list(dict.fromkeys([*json.loads(target['aliases_json']),*[r['name'] for r in descendants],
                                *[a for r in descendants for a in json.loads(r['aliases_json'])]]))
                            conn.execute('UPDATE categories SET aliases_json=? WHERE id=?',(json.dumps(aliases,ensure_ascii=False),target_id))
                            weights=json.loads(target['weights_json'])
                            keywords=json.loads(target['keywords_json'])
                            for row in descendants:
                                for key,value in json.loads(row['weights_json']).items():
                                    weights[key]=max(weights.get(key,0),value)
                                keywords.extend(json.loads(row['keywords_json']))
                            conn.execute('UPDATE categories SET weights_json=?,keywords_json=? WHERE id=?',
                                (json.dumps(weights,ensure_ascii=False),json.dumps(list(dict.fromkeys(keywords)),ensure_ascii=False),target_id))
                    for row in descendants:
                        conn.execute('UPDATE categories SET active=0 WHERE id=?',(row['id'],))
            else:
                raise ValueError('不支持的分类操作')
            after=self._category_snapshot(conn)
            change_id=uuid.uuid4().hex
            conn.execute('INSERT INTO category_changes(id,action,before_json,after_json) VALUES(?,?,?,?)',
                (change_id,action,json.dumps(before,ensure_ascii=False),json.dumps(after,ensure_ascii=False)))
            conn.execute('UPDATE category_meta SET revision=revision+1 WHERE id=1')
        return {'id':category_id,'change_id':change_id}

    def restore_category_change(self,change_id,confirm):
        if confirm!='确认恢复分类':
            raise ValueError('请确认恢复分类')
        with closing(self._connect()) as conn,conn:
            conn.execute('BEGIN IMMEDIATE')
            change=conn.execute('SELECT * FROM category_changes WHERE id=? AND restored_at IS NULL',(change_id,)).fetchone()
            if not change:
                raise ValueError('记录不存在或已经撤销')
            if self._category_snapshot(conn)!=json.loads(change['after_json']):
                raise ValueError('目录或题目分类已有新变化，不能覆盖；请核查后调整')
            before=json.loads(change['before_json'])
            conn.execute('PRAGMA defer_foreign_keys=ON')
            conn.execute('DELETE FROM categories')
            for row in before['categories']:
                keys=list(row)
                conn.execute('INSERT INTO categories('+','.join(keys)+') VALUES('+','.join('?' for _ in keys)+')',[row[k] for k in keys])
            for row in before['questions']:
                conn.execute('''UPDATE questions SET category=?,category_id=?,original_category=?,classification_method=? WHERE id=?''',
                    (row['category'],row['category_id'],row['original_category'],row['classification_method'],row['id']))
            conn.execute('UPDATE category_changes SET restored_at=CURRENT_TIMESTAMP WHERE id=?',(change_id,))
            conn.execute('UPDATE category_meta SET revision=revision+1 WHERE id=1')
        return {'restored':True}

    def category_history(self):
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute('SELECT id,action,created_at,restored_at FROM category_changes ORDER BY rowid DESC LIMIT 30')]

    def suggest_category(self,text,context=None):
        from app.processing.review import suggest_classification
        base=suggest_classification(text)
        with closing(self._connect()) as conn:
            rows=[r for r in self._directory(conn) if r['active']]
            scores=[]
            for row in rows:
                terms=[row['name'],*json.loads(row['aliases_json'])]
                direct=max((len(term) for term in terms if re.search(r'(?<![a-z0-9])'+re.escape(term)+r'(?![a-z0-9])',text,re.I)),default=0)
                keywords=sum(4 for term in json.loads(row['keywords_json']) if term.casefold() in text.casefold())
                weights=sum(weight for tag,weight in json.loads(row['weights_json']).items() if tag in base['tags'])
                scores.append((100+direct+row['depth'] if direct else keywords+weights,row))
            scores=[(score,row) for score,row in scores if not any(other_score>0 and other['id']!=row['id']
                and row['id'] in other['ancestors'] for other_score,other in scores)]
            scores.sort(key=lambda pair:pair[0],reverse=True)
            best=scores[0] if scores else None
            if best and best[0]>0 and (len(scores)==1 or best[0]>scores[1][0]):
                row=best[1]
                extra=[k for k in json.loads(row['keywords_json']) if k.casefold() in text.casefold()]
                return {**base,'category':row['name'],'category_id':row['id'],'category_path':row['path'],
                    'tags':list(dict.fromkeys([*base['tags'],*extra]))}
            if context:
                return self.suggest_category(text+'\n'+context)
            row=next(r for r in rows if r['origin']=='system')
            return {**base,'category':row['name'],'category_id':row['id'],'category_path':row['path']}

    def category_suggestions(self):
        from collections import defaultdict,Counter
        groups=defaultdict(dict)
        directory=self.list_categories()
        known={term.casefold() for row in directory for term in [row['name'],*row['aliases']]}
        systems={r['id'] for r in directory if r['origin']=='system'}
        for question in self.list_questions():
            if question['classification_method']=='manual':
                continue
            for tag in question['tags']:
                if 2<=len(tag)<=40 and tag.casefold() not in known:
                    groups[tag][question['id']]={'id':question['id'],'title':question['title'],'category_id':question['category_id']}
        with closing(self._connect()) as conn:
            for row in conn.execute('''SELECT q.id,q.title,q.category_id,c.source_context,s.topic
                    FROM questions q JOIN candidates c ON c.question_id=q.id
                    LEFT JOIN source_configs s ON s.id=c.source_config_id
                    WHERE q.review_status!='deleted' AND q.classification_method!='manual' '''):
                topic=re.split(r'[，,；;\n]',row['topic'] or row['source_context'] or '')[0].strip()
                topic=re.sub(r'(?:面试题|面经|题库)$','',topic).strip()
                if (2<=len(topic)<=40 and topic not in {'通用','技术面试','面试'} and topic.casefold() not in known
                        and re.fullmatch(r'[\w\u4e00-\u9fff +.#/-]+',topic)):
                    groups[topic][row['id']]={'id':row['id'],'title':row['title'],'category_id':row['category_id']}
        result=[]
        for name,unique in sorted(groups.items(),key=lambda pair:len(pair[1]),reverse=True):
            items=list(unique.values())
            if len(items)<3:
                continue
            parent_id=Counter(item['category_id'] for item in items).most_common(1)[0][0]
            result.append({'name':name,'question_count':len(items),'examples':items[:3],
                'parent_id':None if parent_id in systems else parent_id,
                'reason':'多道题关联该标签或来源主题，目录中尚无同名分类；建议核查代表题目后决定是否新增'})
        return result[:20]
