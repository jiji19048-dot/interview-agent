import re
from difflib import SequenceMatcher

from app.processing.taxonomy import CATEGORY_RULES
from app.questions.repository import QuestionRepository


TAG_PATTERNS = {
    "Agent": r"(?<![a-z])agent(?![a-z])|智能体",
    "多 Agent": r"多\s*(?:个\s*)?agent|multi[- ]?agent|子\s*agent|subagent|多智能体",
    "Workflow": r"workflow|工作流(?!程)|编排|orchestrat|节点间|节点执行|节点.*(?:传递|异常)|checkpoint",
    "LangGraph": r"langgraph",
    "规划与路由": (
        r"(?<![a-z])(?:plan(?:[-\s]*(?:and|&))?[-\s]*execute(?:[-\s]*replan)?|replan|planner|plan)(?![a-z])"
        r"|任务(?:分解|拆分|规划|路由)|拆任务|规划(?:器|算法|执行|动作|步骤)|重规划|动态路由|路由任务"
        r"|(?:agent|智能体|ai|模型).{0,18}(?:规划|路由)|(?:规划|路由).{0,18}(?:agent|智能体|ai|模型)"
        r"|用户问题.{0,8}路由"
    ),
    "ReAct": r"(?<![a-z])react(?![a-z])|思考.*行动|thought.*action",
    "Reflection": r"reflection|反思|critic|评审 agent",
    "Agent 优化": r"自进化|越用越聪明",
    "Agent 架构": r"agent.*(?:架构|框架)|智能体.*(?:架构|框架)|langchain|\badk\b|autogpt|human.in.the.loop|computer use|loop engineering|openmanus|\bmanus\b",
    "工具调用": r"工具(?:循环)?调用|工具参数|多工具调度|tool.?call|function.?call|action schema|(?<![a-z])(?:skills?|tools?)(?![a-z])|\bcli\b",
    "工具幻觉": r"工具幻觉|编造不存在的工具调用",
    "Skills": r"(?<![a-z])skills?(?![a-z])|智能体技能",
    "A2A": r"(?<![a-z])a2a(?![a-z])|agent\s*到\s*agent",
    "ACP": r"(?<![a-z])acp(?![a-z])",
    "MCP": r"(?<![a-z])mcp(?![a-z])|模型上下文协议",
    "Memory": r"memory|记忆|长期记忆|短期记忆|对话历史|滑动窗口",
    "Context": r"context|上下文|上下文窗口|token 预算",
    "Compaction": r"compaction|上下文压缩|压缩.*上下文",
    "RAG": r"(?<![a-z])rag(?![a-z])|graphrag|raptor|query rewrite|文档分块|检索增强|知识库|文档切片|长文档.*oom|图数据库.*向量检索|语义.*切割|表格.*(?:切碎|切片)|(?<![a-z])overlap(?![a-z])",
    "检索": r"检索|retriev|召回|重排|rerank|向量.*(?:文本|图片).*混合",
    "向量数据库": r"向量数据库|向量库|embedding|pgvector|milvus|faiss|chroma",
    "Prompt": r"prompt|chat template|(?<![a-z])cot(?![a-z])|tree of thoughts|思维链|思维树|自洽性|提示词|提示工程|few[- ]?shot|提示注入",
    "结构化输出": r"结构化输出|structured outputs?|json\s*格式|json\s*schema|格式化输出",
    "幻觉": r"幻觉|hallucinat",
    "LLM": r"(?<![a-z])llm(?![a-z])|大模型|语言模型|模型能力",
    "模型推理": r"模型推理|推理服务|inference",
    "评测": r"评测|评估|benchmark|\beval\b|pass[@^]k|成功率|准确率",
    "安全": r"(?<!线程)安全|权限|沙箱|越权|提示注入|敏感信息|护栏|风险等级",
    "可靠性": r"可靠性|幂等|降级|故障|超时|重试",
    "可观测性": r"可观测|链路追踪|tracing|监控指标",
    "Coding Agent": r"coding agent|ai\s*coding|ai\s*编程|编程 agent|代码生成|代码审查|自动修复循环|claude\.md|codex|claude code|vibe coding|aicoding",
    "Context Engineering": r"context engineering|上下文工程",
    "Harness": r"(?<![a-z])(?:agent\s*)?harness(?![a-z])",
    "AI 工具": r"ai\s*工具|ai\s*应用|ai\s*开发|ai\s*生成|ai\s*辅助开发|openclaw|opencode|cursor",
    "模型基础": r"transformer|attention masking|self.attention|hierarchical softmax|\b(?:bert|word2vec|lstm|gru|cbow|llama|vilt|vit|moe|rope|alibi|bpe|wordpiece|sentencepiece|elmo|csa|hca|mla)\b|temperature|top[- ]?[pk]|线性注意力|稀疏注意力|分词器|多模态模型|多模型动态切换|chatglm|自回归|注意力机制|残差连接|多头注意力|梯度消失|文本分类|文本.{0,2}相似度|\b[QK]\s*(?:和|与|and)\s*[QK]\b",
    "模型训练": r"(?<![a-z])(?:grpo|ppo|sft|rlvp|rlhf|rl)(?![a-z])|distillation|mid.training|模型训练|训练效果|混合精度|过程奖励|结果奖励|量化",
    "模型微调": r"(?<![a-z])(?:qlora|lora)(?![a-z])|微调",
    "模型部署": r"端侧部署|模型部署|模型推理服务",
    "Python": r"(?<![a-z])python(?![a-z])|pythonic|深拷贝|浅拷贝|装饰器|修饰器",
    "FastAPI": r"fastapi",
    "ASGI": r"\basgi\b|uvicorn|gunicorn",
    "异步": r"异步|asyncio|async\b|await\b",
    "LLM API": r"llm\s*api|模型\s*api|大模型接口|openai api|deepseek\s*api|responses api|chat completions api",
    "超时": r"超时|timeout",
    "重试": r"重试|retry",
    "数据库": r"数据库|mysql|postgresql|sqlite|(?<![a-z])sql(?![a-z])",
    "缓存": r"缓存|redis|cache",
    "分布式": r"分布式|一致性|消息队列|微服务|分布式锁|kafka|高并发写热点",
    "网络与系统": r"网络|http|tcp|进程|线程|操作系统|linux|流式响应|sse|websocket|arp|ip\s*地址|路由器|路由表|地址转换",
    "并发与线程": r"线程安全|死锁|(?<![a-z])cas(?![a-z])|(?<![a-z])aba(?![a-z])|并发|线程池",
    "Java": r"(?<![a-z])java(?![a-z])|jvm|spring|springboot",
    "HashMap": r"hashmap|负载因子|哈希表",
    "数据结构": r"数据结构|链表|(?:二叉|红黑|b\+?)树|图算法|图结构|队列|栈|索引",
    "算法": r"算法|复杂度|二叉树|动态规划|排序|搜索",
    "系统设计": r"订单(?:对账|id)|资源.*选择|存储组件选型|需求文档|技术方案|大文件|中间件.*选型",
    "性能优化": r"性能提升|性能优化|高并发写热点|写热点|吞吐|大文件.*优化",
    "项目经历": r"项目经历|项目经验|项目场景|项目架构|简历|你(?:主要)?负责|技术挑战|star 法则",
    "行为面试": r"实习|求职|职业规划|\d+\s*[-~到]\s*\d+\s*年规划|公司印象|对.*公司.*了解",
    "项目背景": r"项目|工作中|开发工作|业务场景",
}


def suggest_classification(text: str) -> dict[str, object]:
    tags = [name for name, pattern in TAG_PATTERNS.items() if re.search(pattern, text, re.I)]
    if "HashMap" in tags:
        tags.extend(tag for tag in ("Java", "数据结构") if tag not in tags)
    if "FastAPI" in tags and "Python" not in tags:
        tags.append("Python")
    category = "待分类"
    scores = [
        (sum(rule["weights"].get(tag, 0) for tag in tags), rule["name"])
        for rule in CATEGORY_RULES
    ]
    scores.sort(reverse=True)
    if scores and scores[0][0] > 0 and (len(scores) == 1 or scores[0][0] > scores[1][0]):
        category = scores[0][1]
    return {"category": category, "tags": tags}


def _comparison_text(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", text.casefold())


def suggest_similar(repository: QuestionRepository, candidate_id: int, limit: int = 5) -> list[dict]:
    candidate = repository.get_candidate(candidate_id)
    if candidate is None:
        raise ValueError("Candidate does not exist")
    target = _comparison_text(candidate["normalized_text"])
    matches = []
    for question in repository.list_questions():
        score = SequenceMatcher(None, target, _comparison_text(question["title"])).ratio()
        if score >= 0.45:
            matches.append({"question_id": question["id"], "title": question["title"], "score": round(score, 3)})
    return sorted(matches, key=lambda item: item["score"], reverse=True)[:limit]
