from datetime import datetime, timezone

import pytest

from app.processing.review import suggest_classification, suggest_similar
from app.processing.taxonomy import CATEGORY_RULES
from app.questions.repository import QuestionRepository
from app.sources.contracts import SourcePost


def make_post(source_id: str) -> SourcePost:
    return SourcePost(
        platform="nowcoder",
        source_id=source_id,
        body_text="Interview questions",
        fetched_at=datetime.now(timezone.utc),
        content_kind="interview",
    )


def test_fastapi_timeout_question_gets_multiple_tags():
    suggestion = suggest_classification("FastAPI 中异步调用 LLM API 超时后如何重试？")

    assert suggestion["category"] == "Python、FastAPI 与异步编程"
    assert {"FastAPI", "异步", "LLM API", "超时", "重试"} <= set(suggestion["tags"])


def test_builtin_agent_taxonomy_matches_the_published_category_seed():
    import json
    from pathlib import Path
    seed = json.loads((Path(__file__).parents[1] / 'app/questions/data/categories.json').read_text(encoding='utf-8'))
    agent_root = next(row['id'] for row in seed['categories'] if row['name'] == 'Agent 核心题库')
    expected = {row['name'] for row in seed['categories'] if row['parent_id'] == agent_root}
    assert {rule['name'] for rule in CATEGORY_RULES if rule['origin'] == 'builtin'} == expected
    assert all('question_count' not in rule for rule in CATEGORY_RULES)


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("Skill、MCP 与 A2A 工具调用有什么差别？", "Tool Calling、MCP、Skills、A2A"),
        ("Agent 的沙箱权限与生产故障如何处理？", "安全、权限与生产可靠性"),
        ("Agent 的长期记忆和上下文压缩怎么做？", "Context、Memory 与 Compaction"),
        ("如何评测 Agent 的 Benchmark 并做可观测性？", "评测、Benchmark 与可观测性"),
        ("用 Ragas 评估时怎么测幻觉？", "评测、Benchmark 与可观测性"),
        ("Coding Agent Harness 如何做 Context Engineering？", "Coding Agent、Context Engineering 与 Harness"),
        ("AgentHarness 对大模型有什么作用？", "Coding Agent、Context Engineering 与 Harness"),
        ("Prompt 输出 JSON 结构化结果如何避免幻觉？", "Prompt、结构化输出与幻觉"),
        ("LLM 用 QLoRA 微调后怎么做推理？", "LLM 基础、训练、微调与推理"),
        ("Agent 基础框架与架构怎么选？", "Agent 基础、框架与架构"),
    ],
)
def test_builtin_agent_children_accept_representative_topics(text, category):
    assert suggest_classification(text)["category"] == category


def test_builtin_agent_taxonomy_assigns_specific_category_and_multiple_tags():
    suggestion = suggest_classification(
        "多个子 Agent 如何分工、路由任务，并通过 Workflow 合并全局状态？"
    )

    assert suggestion["category"] == "多 Agent、Workflow 与规划"
    assert {"Agent", "多 Agent", "Workflow", "规划与路由"} <= set(suggestion["tags"])


def test_workflow_planning_uses_builtin_category():
    suggestion = suggest_classification("Workflow 如何做任务分解与 replan？")

    assert suggestion["category"] == "多 Agent、Workflow 与规划"
    assert {"Workflow", "规划与路由"} <= set(suggestion["tags"])


def test_plan_execute_comparison_keeps_react_as_secondary_tag():
    suggestion = suggest_classification("Plan & Execute 和 ReAct 的应用场景和区别？")

    assert suggestion["category"] == "多 Agent、Workflow 与规划"
    assert {"规划与路由", "ReAct"} <= set(suggestion["tags"])


def test_specific_rag_topic_outweighs_generic_agent_mention():
    suggestion = suggest_classification("Agent 如何通过 RAG 检索知识库并重排结果？")

    assert suggestion["category"] == "RAG、检索与知识库"
    assert {"Agent", "RAG", "检索"} <= set(suggestion["tags"])


def test_specific_coding_agent_topic_outweighs_generic_agent_mention():
    suggestion = suggest_classification("Coding Agent 如何修改代码？")

    assert suggestion["category"] == "Coding Agent、Context Engineering 与 Harness"
    assert {"Agent", "Coding Agent"} <= set(suggestion["tags"])


def test_equally_specific_cross_topic_question_stays_unclassified():
    suggestion = suggest_classification("如何比较 RAG 和 FastAPI 的设计？")

    assert suggestion["category"] == "待分类"
    assert {"RAG", "FastAPI", "Python"} <= set(suggestion["tags"])


@pytest.mark.parametrize(
    ("text", "category", "tag"),
    [
        ("从Agent接收输入后如何执行任务？", "Agent 基础、框架与架构", "Agent"),
        ("讲一下ReAct的原理。", "Agent 基础、框架与架构", "ReAct"),
        ("Java八股：CAS是什么？", "Java、并发与 JVM", "Java"),
        ("LangGraph 的中断恢复怎么做？", "多 Agent、Workflow 与规划", "LangGraph"),
        ("节点间复杂数据怎么传递？", "多 Agent、Workflow 与规划", "Workflow"),
        ("Skills 和普通 Tool 调用有什么区别？", "Tool Calling、MCP、Skills、A2A", "工具调用"),
        ("为什么要单独 rerank，不用大模型直接选片段？", "RAG、检索与知识库", "检索"),
        ("向量库为什么选 Milvus？", "RAG、检索与知识库", "向量数据库"),
        ("知识库更新后怎么保证内容同步？", "RAG、检索与知识库", "RAG"),
        ("文档切片为什么要有 Overlap？", "RAG、检索与知识库", "RAG"),
        ("QLoRA 的 rank 怎么设置？", "LLM 基础、训练、微调与推理", "模型微调"),
        ("GRPO 和 PPO 的区别？", "LLM 基础、训练、微调与推理", "模型训练"),
        ("端侧部署的模型有哪些？", "LLM 基础、训练、微调与推理", "模型部署"),
        ("如何保证线程安全？", "Java、并发与 JVM", "并发与线程"),
        ("Kafka 如何保证消息顺序？", "分布式、网络与系统", "分布式"),
        ("流式响应的过程？", "分布式、网络与系统", "网络与系统"),
        ("深拷贝和浅拷贝的区别？", "Python、FastAPI 与异步编程", "Python"),
        ("使用 AI 工具的时候开发流程是怎样的？", "Agent 基础、框架与架构", "AI 工具"),
        ("底层 OpenCode 的 memory 模块怎么设计？", "Context、Memory 与 Compaction", "Memory"),
        ("Codex 和 Cursor 有什么区别？", "Coding Agent、Context Engineering 与 Harness", "Coding Agent"),
        ("针对高并发写热点有哪些优化思路？", "系统设计与性能优化", "性能优化"),
        ("表格不被切碎导致模型看不懂，怎么处理？", "RAG、检索与知识库", "RAG"),
        ("AI 应用或工具无法解决的场景有哪些？", "Agent 基础、框架与架构", "AI 工具"),
        ("不微调模型，怎么实现 Agent 自进化？", "Agent 基础、框架与架构", "Agent 优化"),
    ],
)
def test_real_pending_topics_get_specific_classification(text, category, tag):
    suggestion = suggest_classification(text)

    assert suggestion["category"] == category
    assert tag in suggestion["tags"]


def test_generic_words_do_not_override_specific_topic():
    suggestion = suggest_classification("项目里如何设计 RAG 知识库检索？")

    assert suggestion["category"] == "RAG、检索与知识库"
    assert "项目经历" not in suggestion["tags"]


def test_image_word_does_not_imply_graph_data_structure():
    suggestion = suggest_classification("图片向量和文本向量如何混合检索？")

    assert suggestion["category"] == "RAG、检索与知识库"
    assert "数据结构" not in suggestion["tags"]


@pytest.mark.parametrize(
    ("text", "category", "excluded_tag"),
    [
        (
            "除了 ARP 协议还有什么地址转换手段？仅凭 IP 地址能直接找到对应路由器吗？",
            "分布式、网络与系统", "规划与路由",
        ),
        (
            "你对拼多多的了解和整体印象如何？想在实习中获得什么？谈谈 0-3 年规划。",
            "项目经历与行为面试", "规划与路由",
        ),
        ("双层路由表是怎么实现的？", "分布式、网络与系统", "规划与路由"),
        ("多 Agent 并发会带来哪些性能问题？", "多 Agent、Workflow 与规划", None),
        ("工作流怎样拆任务？为什么拆？效果如何评估和提升？", "多 Agent、Workflow 与规划", None),
        ("线程池的内部工作流程是什么？", "Java、并发与 JVM", "Workflow"),
        ("比较 ReAct、Plan-and-Execute、Reflection 与 CoT 四种范式。", "Agent 基础、框架与架构", None),
    ],
)
def test_feishu_import_avoids_cross_domain_keyword_collisions(text, category, excluded_tag):
    suggestion = suggest_classification(text)

    assert suggestion["category"] == category
    if excluded_tag:
        assert excluded_tag not in suggestion["tags"]


def test_hashmap_question_is_classified_as_java_backend_topic():
    suggestion = suggest_classification("为什么 HashMap 的负载因子是 0.75？")

    assert suggestion["category"] == "Java、并发与 JVM"
    assert {"Java", "HashMap", "数据结构"} <= set(suggestion["tags"])


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("什么是 Google ADK？", "Agent 基础、框架与架构"),
        ("AutoGPT 如何实现自主决策？", "Agent 基础、框架与架构"),
        ("SFT 和 RL 的本质区别是什么？", "LLM 基础、训练、微调与推理"),
        ("Transformer 中 Attention Masking 的作用是什么？", "LLM 基础、训练、微调与推理"),
        ("BERT 和 Word2Vec 有什么区别？", "LLM 基础、训练、微调与推理"),
        ("RAPTOR 和 GraphRAG 分别擅长什么查询？", "RAG、检索与知识库"),
        ("Pass@k 和 Pass^k 有什么区别？", "评测、Benchmark 与可观测性"),
        ("MCP 协议安全性设计包含哪些层面？", "安全、权限与生产可靠性"),
        ("什么是 GPT Structured Outputs？", "Prompt、结构化输出与幻觉"),
        ("AI Coding 中 LSP 诊断注入解决什么问题？", "Coding Agent、Context Engineering 与 Harness"),
        ("滑动窗口对话历史有什么问题？", "Context、Memory 与 Compaction"),
        ("工具的风险等级怎么按参数动态判断？", "安全、权限与生产可靠性"),
        ("什么是护栏技术？", "安全、权限与生产可靠性"),
        ("图数据库怎样增强向量检索？", "RAG、检索与知识库"),
        ("处理长文档时怎样避免 OOM？", "RAG、检索与知识库"),
        ("Chat Template 是什么？", "Prompt、结构化输出与幻觉"),
        ("hierarchical softmax 的流程是什么？", "LLM 基础、训练、微调与推理"),
        ("在文本分类任务中如何处理类别不平衡？", "LLM 基础、训练、微调与推理"),
        ("self attention 中 K 和 Q 分别是什么？", "LLM 基础、训练、微调与推理"),
        ("代码生成场景下 AST 分析有什么用？", "Coding Agent、Context Engineering 与 Harness"),
        ("如何在 LangChain 中自定义 Tool 工具？", "Tool Calling、MCP、Skills、A2A"),
        ("Human-in-the-loop 怎么设计？", "Agent 基础、框架与架构"),
        ("Computer Use 是什么？", "Agent 基础、框架与架构"),
        ("多工具调度引擎怎么设计？", "Tool Calling、MCP、Skills、A2A"),
        ("AI 编程中的自动修复循环怎么实现？", "Coding Agent、Context Engineering 与 Harness"),
        ("文档分块策略怎么设计？", "RAG、检索与知识库"),
        ("什么是 Query Rewrite？", "RAG、检索与知识库"),
        ("MoE 混合专家模型是什么？", "LLM 基础、训练、微调与推理"),
        ("RoPE 和 ALiBi 有什么区别？", "LLM 基础、训练、微调与推理"),
        ("Temperature、Top-P、Top-K 分别是什么？", "LLM 基础、训练、微调与推理"),
        ("什么是 CoT 思维链？", "Prompt、结构化输出与幻觉"),
        ("CLAUDE.md 到底怎么写？", "Coding Agent、Context Engineering 与 Harness"),
        ("什么是 OpenManus？", "Agent 基础、框架与架构"),
        ("线性注意力和稀疏注意力有什么区别？", "LLM 基础、训练、微调与推理"),
        ("Responses API 和 Chat Completions API 有什么区别？", "LLM 基础、训练、微调与推理"),
        ("分词器 BPE、WordPiece 和 SentencePiece 有什么区别？", "LLM 基础、训练、微调与推理"),
        ("多模型动态切换怎样实现？", "LLM 基础、训练、微调与推理"),
        ("ELMo 能解决一词多义吗？", "LLM 基础、训练、微调与推理"),
        ("多模态模型和纯文本模型有什么区别？", "LLM 基础、训练、微调与推理"),
        ("DeepSeek V4 为什么用 CSA 和 HCA 替换 MLA？", "LLM 基础、训练、微调与推理"),
        ("什么是工具参数的静默转换？", "Tool Calling、MCP、Skills、A2A"),
        ("模型编造不存在的工具调用，工具幻觉怎么防？", "Tool Calling、MCP、Skills、A2A"),
        ("如何比较文本的相似度？", "LLM 基础、训练、微调与推理"),
        ("什么是自洽性？如何应用？", "Prompt、结构化输出与幻觉"),
        ("什么是 ACP 协议？", "Tool Calling、MCP、Skills、A2A"),
    ],
)
def test_long_github_question_list_uses_reference_categories(text, category):
    assert suggest_classification(text)["category"] == category


def test_similar_question_is_suggested_without_merging(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    first = repo.add_candidate(make_post("1"), "什么是 RAG？")
    question_id = repo.approve(first, "RAG、检索与知识库", ["RAG"])
    second = repo.add_candidate(make_post("2"), "RAG 是什么？")

    suggestions = suggest_similar(repo, second)

    assert suggestions[0]["question_id"] == question_id
    assert repo.get_candidate(second)["status"] == "pending"


def test_evaluation_question_is_not_auto_merged_with_definition(tmp_path):
    repo = QuestionRepository(tmp_path / "bank.db")
    first = repo.add_candidate(make_post("1"), "什么是 RAG？")
    repo.approve(first, "RAG、检索与知识库", ["RAG"])
    second = repo.add_candidate(make_post("2"), "如何评估 RAG 系统？")

    assert repo.get_candidate(second)["status"] == "pending"
