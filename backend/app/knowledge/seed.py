"""Versioned pilot outline. Prerequisites express a suggested learning order."""

BASE = 'https://fastapi.tiangolo.com/'
# stable id, name, aliases/terms, brief explanation, official reference, learning prerequisites
POINTS = [
    ('routing', '路由与请求参数', ['路由', '路径参数', '查询参数', 'APIRouter', 'Path', 'Query'],
     '用路由声明请求方法和路径，通过类型声明解析、校验请求参数。', 'tutorial/path-params/', []),
    ('validation', '请求模型与数据校验', ['Pydantic', '数据校验', '请求模型', 'BaseModel', '请求体'],
     '用 Pydantic 模型描述输入结构，让框架完成类型转换与校验。', 'tutorial/body/', ['routing']),
    ('dependency-injection', '依赖注入', ['依赖注入', 'Depends', '依赖缓存', '依赖覆盖'],
     '把数据库连接、认证等公共逻辑声明成依赖，由框架解析并注入。', 'tutorial/dependencies/', ['routing']),
    ('async', '异步与阻塞', ['异步', 'async', 'await', '阻塞', '线程池', '事件循环'],
     '异步接口适合等待异步 I/O；阻塞操作要避免直接阻塞事件循环。', 'async/', ['routing']),
    ('response', '响应模型与序列化', ['响应模型', 'response_model', '序列化', '响应状态码'],
     '用响应模型约束返回字段与类型，明确接口输出契约。', 'tutorial/response-model/', ['validation']),
    ('middleware', '中间件', ['中间件', 'middleware', 'CORS', '跨域'],
     '在请求前后统一处理日志、跨域等逻辑，注意执行顺序与耗时。', 'tutorial/middleware/', ['routing']),
    ('errors', '异常处理', ['异常处理', '异常处理器', 'HTTPException', '错误处理'],
     '通过 HTTPException 或异常处理器返回一致的错误响应。', 'tutorial/handling-errors/', ['routing']),
    ('security', '认证与授权', ['认证', '授权', 'OAuth2', 'JWT', '鉴权'],
     '用安全依赖提取凭证并校验身份，区分认证和访问权限。', 'tutorial/security/', ['dependency-injection']),
    ('database', '数据库会话', ['数据库会话', 'SQLAlchemy', 'Session', '数据库连接', '事务'],
     '通过依赖管理数据库会话的创建和释放，按业务边界处理事务。', 'tutorial/sql-databases/', ['dependency-injection']),
    ('lifecycle', '生命周期与资源管理', ['生命周期', 'lifespan', 'startup', 'shutdown', 'yield'],
     '在生命周期中初始化和释放共享资源，用 yield 依赖管理请求级资源。', 'advanced/events/', ['dependency-injection']),
    ('testing', '接口测试', ['接口测试', 'TestClient', 'dependency_overrides', 'pytest'],
     '使用 TestClient 测试接口，并覆盖外部依赖以隔离网络和数据库。', 'tutorial/testing/', ['dependency-injection']),
    ('background', '后台任务与部署', ['后台任务', 'BackgroundTasks', 'Uvicorn', 'worker', '部署'],
     '轻量后台任务可在响应后运行；耗时任务需独立队列，并关注部署进程与资源。', 'tutorial/background-tasks/', ['async']),
]


def _point(key, name, aliases, explanation, reference, prerequisites=()):
    return (key, name, aliases, explanation, reference, list(prerequisites))


TOPICS = {
    'fastapi': {
        'id': 'fastapi', 'name': 'FastAPI', 'aliases': ['Fast API'],
        'scope': 'FastAPI 试点大纲', 'reference': BASE, 'points': POINTS,
    },
    'agent': {
        'id': 'agent', 'name': 'AI Agent 应用开发', 'aliases': ['Agent', 'AI Agent', '智能体'],
        'scope': 'AI Agent 应用开发大纲', 'reference': 'https://python.langchain.com/docs/concepts/agents/',
        'points': [
            _point('agent-architecture', 'Agent 架构与状态', ['Agent 架构', '智能体架构', '状态机'], '理解模型、状态、工具和执行循环如何组成一个可恢复的 Agent。', 'https://langchain-ai.github.io/langgraph/concepts/low_level/'),
            _point('agent-tools', '工具调用与权限', ['工具调用', 'Function Calling', 'MCP', '工具权限'], '把外部动作封装为有输入约束、权限等级和审计记录的工具。', 'https://modelcontextprotocol.io/introduction', ['agent-architecture']),
            _point('agent-memory', '记忆与上下文', ['Agent 记忆', '短期记忆', '长期记忆', '上下文管理'], '区分会话状态、长期记忆和检索上下文，控制信息边界与成本。', 'https://python.langchain.com/docs/concepts/memory/', ['agent-architecture']),
            _point('agent-planning', '规划与执行', ['Agent 规划', 'Plan and Execute', 'ReAct', '任务拆解'], '将目标拆成可验证步骤，支持工具结果反馈、重试、暂停和恢复。', 'https://arxiv.org/abs/2210.03629', ['agent-architecture']),
            _point('agent-evaluation', '评测与安全护栏', ['Agent 评测', '幻觉评测', '提示注入', '安全护栏'], '用任务成功率、工具准确率、成本和安全用例评估 Agent，而不是只看模型回答。', 'https://docs.smith.langchain.com/evaluation', ['agent-tools', 'agent-planning']),
        ],
    },
    'rag': {
        'id': 'rag', 'name': 'RAG 检索增强生成', 'aliases': ['RAG', '检索增强生成'],
        'scope': 'RAG 应用开发大纲', 'reference': 'https://python.langchain.com/docs/concepts/retrieval/',
        'points': [
            _point('rag-chunking', '文档切分与解析', ['文档切分', 'Chunking', '解析文档', 'OCR'], '将 PDF、网页和图片转成带来源定位的可检索片段。', 'https://python.langchain.com/docs/concepts/text_splitters/'),
            _point('rag-embedding', 'Embedding 与向量索引', ['Embedding', '向量化', '向量数据库', 'Milvus'], '把文本映射成向量并建立可更新、可过滤的索引。', 'https://platform.openai.com/docs/guides/embeddings', ['rag-chunking']),
            _point('rag-hybrid', '混合检索与重排', ['混合检索', 'BM25', '向量检索', '重排', 'Rerank'], '结合关键词、向量和重排模型，提升召回覆盖与结果精度。', 'https://www.elastic.co/guide/en/elasticsearch/reference/current/rrf.html', ['rag-embedding']),
            _point('rag-citation', '引用、评测与幻觉', ['RAG 引用', '检索评测', 'Faithfulness', '幻觉'], '让答案绑定可追溯证据，并分别评估检索质量和生成忠实度。', 'https://docs.ragas.io/en/stable/concepts/metrics/overview/', ['rag-hybrid']),
        ],
    },
    'redis': {
        'id': 'redis', 'name': 'Redis 工程实践', 'aliases': ['Redis', '缓存'],
        'scope': 'Redis 工程实践大纲', 'reference': 'https://redis.io/docs/latest/develop/',
        'points': [
            _point('redis-data-types', '数据结构与使用场景', ['String', 'Hash', 'List', 'Set', 'Sorted Set', '数据结构'], '根据访问模式选择 Redis 数据结构，并明确复杂度和内存代价。', 'https://redis.io/docs/latest/develop/data-types/'),
            _point('redis-persistence', '持久化与高可用', ['RDB', 'AOF', '持久化', '主从复制', '哨兵'], '理解数据持久化、复制和故障转移之间的恢复目标与代价。', 'https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/', ['redis-data-types']),
            _point('redis-cache', '缓存策略与一致性', ['缓存穿透', '缓存击穿', '缓存雪崩', '缓存一致性'], '设计过期、回源、互斥和降级策略，处理缓存与数据库的一致性。', 'https://redis.io/docs/latest/develop/use/patterns/', ['redis-data-types']),
            _point('redis-lock', '分布式锁与 Streams', ['分布式锁', 'Redlock', 'Stream', '消息队列'], '在并发控制和轻量消息场景下正确设置租约、幂等和消费确认。', 'https://redis.io/docs/latest/develop/data-types/streams/', ['redis-data-types']),
        ],
    },
    'backend': {
        'id': 'backend', 'name': '后端工程基础', 'aliases': ['后端', 'Backend', '服务端'],
        'scope': '后端工程基础大纲', 'reference': 'https://12factor.net/',
        'points': [
            _point('backend-http', 'HTTP 与接口设计', ['HTTP', 'REST', '接口设计', '幂等'], '围绕资源、状态码、幂等和错误契约设计可演进的接口。', 'https://www.rfc-editor.org/rfc/rfc9110.html'),
            _point('backend-database', '事务与数据一致性', ['事务', 'ACID', '数据库一致性', '隔离级别'], '在业务边界内选择事务、锁和补偿策略，处理并发更新。', 'https://www.postgresql.org/docs/current/transaction-iso.html'),
            _point('backend-messaging', '消息队列与异步任务', ['消息队列', '异步任务', 'Kafka', 'RabbitMQ'], '用确认、重试、幂等和死信处理跨服务异步流程。', 'https://www.rabbitmq.com/docs/reliability', ['backend-http']),
            _point('backend-observability', '可观测性与部署', ['可观测性', '日志', '指标', '链路追踪', 'Docker'], '通过结构化日志、指标和追踪定位线上问题，并保持部署可重复。', 'https://opentelemetry.io/docs/concepts/observability-primer/', ['backend-http']),
        ],
    },
}

# Backwards-compatible alias used by the existing FastAPI intent tests.
TOPIC_DEFINITIONS = TOPICS
