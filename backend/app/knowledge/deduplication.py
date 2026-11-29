from .embeddings import cosine


def _norm(text):
    return ''.join(str(text or '').casefold().split())


def _grams(text):
    value = _norm(text)
    return {value[i:i + 2] for i in range(max(0, len(value) - 1))} or {value}


def candidate_match(candidate, existing, embedder):
    wanted = {_norm(candidate.name), *(_norm(alias) for alias in candidate.aliases)}
    best = None
    for point in existing:
        if point.get('topic') and point['topic'] != candidate.topic:
            continue
        known = {_norm(point['name']), *(_norm(alias) for alias in point['aliases'])}
        if wanted & known:
            return point['id'], 1.0, '名称或别名完全命中'
        left = embedder.embed(' '.join([candidate.name, *candidate.aliases, candidate.description]))
        right = embedder.embed(' '.join([point['name'], *point['aliases'], point['explanation']]))
        score = cosine(left, right)
        overlap = len(_grams(candidate.name) & _grams(point['name'])) / max(1, len(_grams(candidate.name)))
        # Embeddings narrow the search; lexical evidence prevents adjacent concepts
        # from being merged merely because they share a broad domain vector.
        if score >= 0.92 and overlap >= 0.5 and (best is None or score > best[1]):
            best = (point['id'], score, 'Embedding 相似度达到合并候选阈值')
    return best
