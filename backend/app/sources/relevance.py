import re


TECHNICAL_TERMS = (
    "云原生", "数据库", "kubernetes", "docker",
    "springboot", "fastapi", "langgraph", "langchain", "postgresql", "django", "flask",
    "mysql", "redis", "python", "java", "rag", "mcp", "agent",
)

TOPIC_SUPPORT = {
    "云原生": ("cloud native","kubernetes","k8s","docker","pod","容器","镜像","cni","csi","helm","ingress","service mesh","服务网格","istio","sidecar","服务发现","微服务","声明式","调度","探针","滚动更新"),
    "kubernetes": ("k8s","pod","docker","容器","镜像","cni","csi","helm","ingress","etcd","控制器","调度","探针","service","服务发现","deployment","statefulset","kubelet","滚动更新"),
    "docker": ("容器","镜像","cgroups","namespace","命名空间","overlayfs","unionfs","containerd","runc","dockerfile","compose","volume","镜像仓库"),
    "数据库": ("mysql","postgresql","postgres","redis","sql","innodb","mongodb","sqlite","事务","隔离级别","索引","mvcc","事务死锁","行锁","表锁","间隙锁","意向锁","范式","主从","复制","分库","分表","慢查询","查询优化","b+树","持久化"),
}

TERM_ALIASES = {
    "云原生": ("云原生", "cloud native", "cloud-native"),
    "数据库": ("数据库", "database", "databases"),
    "kubernetes": ("kubernetes", "k8s"),
    "docker": ("docker",),
    "springboot": ("springboot", "spring boot", "spring-boot"),
    "fastapi": ("fastapi", "fast api"),
    "langgraph": ("langgraph", "lang graph"),
    "langchain": ("langchain", "lang chain"),
    "postgresql": ("postgresql", "postgres"),
    "aiagent": ("ai agent", "ai-agent", "aiagent"),
}


def focused_term(query: str) -> str | None:
    return next((term for term in TECHNICAL_TERMS if mentions_term(query, term)), None)


def collection_context(source: dict, override: str | None = None) -> str | None:
    if override:
        return override
    topic = source.get("topic")
    query = source.get("discovery_query") or (
        source.get("keywords") if source.get("source_type") in {"keyword", "agent_keyword"} else None
    )
    if topic in {None, "通用"}:
        return query if query and focused_term(query) else None
    return " ".join(filter(None, [topic, query]))


def search_label(term: str) -> str:
    return {"springboot": "Spring Boot", "fastapi": "FastAPI"}.get(term, term)


def mentions_term(text: str, term: str) -> bool:
    aliases = TERM_ALIASES.get(term.casefold(), (term,))
    return any(
        re.search(rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])", text, re.I)
        for alias in aliases
    )


def post_matches_focus(title: str, text: str, term: str | None) -> bool:
    if term is None or mentions_term(title, term):
        return True
    # Repositories and long-form interview posts often put the topic in a
    # README heading or paragraph instead of repeating it in every question.
    # A direct body mention is sufficient after the source query has already
    # been constrained to the requested topic.
    if any(mentions_term(text, word) for word in (term,*TOPIC_SUPPORT.get(term,()))):
        return True
    questions = re.findall(r"[^?？\n]{2,180}[?？]", text)
    relevant = sum(mentions_term(question, term) for question in questions)
    return bool(questions) and relevant * 2 >= len(questions)


def post_matches_interview_intent(title: str, text: str, source_query: str) -> bool:
    if not re.search(r"面试|面经|真题|interview", source_query, re.I):
        return True
    return bool(re.search(r"面试|面经|真题|interview", title, re.I)) or (
        len(text) <= 500 and bool(re.search(r"[?？]", text))
    )
