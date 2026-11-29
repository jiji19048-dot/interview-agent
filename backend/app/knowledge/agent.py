"""Read tools and narrow operational intents; technical explanations stay with RAG."""
import re

from pydantic import BaseModel, ConfigDict, Field

from app.knowledge.service import mentions
from app.knowledge.seed import POINTS, TOPICS


class KnowledgeQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(default='', max_length=500)
    topic: str = Field(default='fastapi', min_length=1, max_length=80)


class CoverageQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    topic: str = Field(default='fastapi', min_length=1, max_length=80)


def knowledge_request(content):
    if re.search(r'采集|搜集|收集|爬取|删除|新增|修改|定时|更换|搜索|搜一些|找一些|补题|补齐|补充', content):
        return None
    if re.search(r'什么是|是什么|怎么设计|如何实现|有什么用|如何设计|怎么构建', content) and not re.search(r'查看|看看|列出|我的|题库', content):
        return None
    coverage = bool(re.search(r'(题库|知识点|知识图谱).*(覆盖|缺口|缺少|缺哪些)|覆盖(情况|缺口)|缺少哪些知识点', content))
    prerequisites = bool(re.search(r'前置知识|前置依赖|先学什么|学习顺序', content))
    lookup = bool(re.search(r'知识(图谱|地图)|关联(哪些|的)?题目|知识点(列表|目录)', content))
    if lookup and not re.search(r'查看|看看|展示|列出|打开|我的|题库|有哪些|关联|Fast\s*API', content, re.I):
        lookup = False
    if not (coverage or prerequisites or lookup):
        return None
    # An explicit unsupported topic must never silently become FastAPI.
    topic = 'fastapi'
    topic_terms = {term.casefold(): key for key, meta in TOPICS.items() for term in [meta['id'], meta['name'], *meta['aliases']]}
    for term, key in topic_terms.items():
        if mentions(content, term):
            topic = key
            break
    explicit_terms = re.findall(r'(?<![A-Za-z])[A-Za-z][A-Za-z0-9+#.]*', content)
    concept_terms = {alias.casefold() for meta in TOPICS.values() for point in meta['points'] for alias in point[2]}
    for term in [*explicit_terms, '操作系统']:
        if term.casefold() in topic_terms or term.casefold() in {'fast', 'api', *concept_terms}:
            continue
        if mentions(content, term) and not any(mentions(content, known) for known in topic_terms):
            topic = term
            break
    if coverage:
        return 'knowledge_coverage_gaps', {'topic': topic}
    return ('query_prerequisites' if prerequisites else 'query_knowledge'), {'query': content, 'topic': topic}


def knowledge_discovery_request(content):
    """Recognize explicit full-bank knowledge discovery requests, not ordinary collection."""
    if re.search(r'采集|搜集|收集|爬取|补题', content):
        return None
    if not re.search(r'知识点|知识图谱|概念', content):
        return None
    if not re.search(r'扫描|遍历|分析|发现|挖掘|提取|全库|全量|整个题库', content):
        return None
    limit_match = re.search(r'(?:最多|扫描|分析|提取)\s*(\d{1,2})\s*(?:道|题)', content)
    limit = max(1, min(int(limit_match.group(1)), 50)) if limit_match else 20
    topic = 'all'
    topic_terms = {term.casefold(): key for key, meta in TOPICS.items() for term in [meta['id'], meta['name'], *meta['aliases']]}
    for term, key in topic_terms.items():
        if mentions(content, term):
            topic = key
            break
    return {'topic': topic, 'limit': limit, 'query': content}


def knowledge_discovery_full_scan_request(content: str) -> bool:
    """Whether a discovery instruction asks for the whole remaining bank.

    An explicit numeric limit always wins, so ``最多 20 道`` remains a small
    bounded run even when the sentence also contains ``整个题库``.
    """
    if re.search(r'(?:最多|扫描|分析|提取)\s*\d{1,2}\s*(?:道|题)', content):
        return False
    return bool(re.search(r'整个题库|全库|全量|全部题库|所有题目', content))


def knowledge_discovery_read_request(content):
    if knowledge_discovery_request(content):
        return None
    if not re.search(r'知识候选|待审核知识|知识发现.*(进度|结果|记录)|图谱版本|版本历史', content):
        return None
    return 'knowledge_graph_versions' if re.search(r'图谱版本|版本历史', content) else 'knowledge_candidate_summary'


def format_knowledge_discovery_read(tool, result):
    if tool == 'knowledge_graph_versions':
        items = result if isinstance(result, list) else result.get('items', [])
        return '知识图谱版本：\n' + ('\n'.join(f"- v{row['version']}：{row['change'].get('kind', row['status'])}" for row in items[:8]) or '暂无版本记录。')
    pending = result.get('total', 0) if isinstance(result, dict) else len(result)
    return f'当前有 {pending} 条知识候选待审核。请打开知识地图的“知识发现候选”查看证据、校验结果并批准或拒绝；扫描不会自动发布正式图谱。'


def register_knowledge_tools(registry, service):
    def query(args):
        service._topic(args['topic'])
        points = service.find(args['query'], args['topic'])
        if not points and ('知识图谱' in args['query'] or '知识地图' in args['query'] or '知识点列表' in args['query'] or not args['query']):
            points = service.find('', args['topic'])
        meta = service._topic_meta(args['topic'])
        return {'scope': meta['scope'], 'topic': meta['id'], 'points': [service.detail(p['id'], meta['id']) for p in points[:12]]}

    def prerequisites(args):
        service._topic(args['topic'])
        points = service.find(args['query'], args['topic'])
        meta = service._topic_meta(args['topic'])
        return {'scope': meta['scope'], 'topic': meta['id'], 'points': [service.prerequisites(p['id'], meta['id']) for p in points[:4]]}

    registry.register('query_knowledge', 'read', query, input_model=KnowledgeQuery)
    registry.register('query_prerequisites', 'read', prerequisites, input_model=KnowledgeQuery)
    registry.register('knowledge_coverage_gaps', 'read', lambda args: service.coverage(args['topic']), input_model=CoverageQuery)


def format_knowledge_result(tool, result):
    if tool == 'knowledge_coverage_gaps':
        gaps = [p for p in result['points'] if p['status'] != 'covered']
        return (f"FastAPI 试点大纲：{result['total']} 个知识点，已覆盖 {result['covered']} 个，题量较少 {result['sparse']} 个，待补齐 {result['missing']} 个。\n"
                + '\n'.join(f"- {p['name']}：{p['question_count']}/{p['target_count']} 道" for p in gaps)
                + '\n每点目标 3 道；只衡量题库覆盖，不代表你的掌握程度。可在“知识地图”查看详情。')
    if tool == 'query_prerequisites':
        return f"{result.get('scope', '知识图谱')}前置学习建议：\n" + ('\n'.join(
            f"- {p['point']['name']}：先了解{'、'.join(k['name'] for k in p['points']) or '基本请求处理'}。"
            for p in result['points']) or '未匹配到明确知识点，请指定名称，例如“依赖注入”。') + '\n这是策划学习顺序，参考依据见知识地图。'
    return f"{result.get('scope', '知识图谱')}：\n" + ('\n'.join(
        f"- {p['name']}：{p['question_count']} 道关联题。{p['explanation']}" for p in result['points']) or '未匹配到明确知识点。') + '\n可在“知识地图”展开局部关系、题目与原始来源。'
