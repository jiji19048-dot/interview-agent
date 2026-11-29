PROMPT_VERSION = 'knowledge-extraction-v1'


def extraction_prompt(text: str, topic: str, directory: list[dict]) -> str:
    names = '、'.join(point['name'] for point in directory[:80]) or '暂无正式知识点'
    return (
        '你是知识图谱抽取器。请从下面的原文中抽取可验证的知识点和关系。\n'
        '只输出 JSON 对象，不要 Markdown，不要解释。JSON 必须包含 knowledge_points 和 relations 两个数组。\n'
        '每个知识点必须有 name、aliases、topic、description、evidence、confidence；'
        '每个关系必须有 source_name、target_name、kind、evidence、confidence。\n'
        '证据必须逐字来自原文；没有证据就不要抽取。不要把完整面试题或答案当成知识点，不要编造链接。\n'
        '关系 kind 只能是 parent_of、prerequisite、related_to、contrasts_with、implements、used_with、assesses、evidence_from。\n'
        f'当前主题：{topic}\n已有知识点目录：{names}\n原文：\n{text}'
    )
