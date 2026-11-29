from .discovery_schemas import RELATION_KINDS


def validate_point(point, text: str, known_topics: set[str]) -> list[str]:
    errors = []
    if point.topic not in known_topics:
        errors.append('unknown_topic')
    if point.evidence not in text:
        errors.append('evidence_not_found')
    if len(point.name) > 80 or '?' in point.name or '？' in point.name:
        errors.append('looks_like_question')
    return errors


def validate_relation(relation, text: str, known_names: set[str]) -> list[str]:
    errors = []
    if relation.kind not in RELATION_KINDS:
        errors.append('unknown_relation_kind')
    if relation.source_name.casefold() == relation.target_name.casefold():
        errors.append('self_relation')
    if relation.source_name not in known_names or relation.target_name not in known_names:
        errors.append('unresolved_endpoint')
    if relation.evidence not in text:
        errors.append('evidence_not_found')
    return errors
