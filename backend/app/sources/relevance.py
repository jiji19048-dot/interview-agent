import re


TECHNICAL_TERMS = (
    "springboot", "fastapi", "langgraph", "langchain", "postgresql", "django", "flask",
    "mysql", "redis", "python", "java", "rag", "mcp", "agent",
)

TERM_ALIASES = {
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
    if mentions_term(text, term):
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
