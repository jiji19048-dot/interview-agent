import re


def practice_request(content):
    if re.search(r'采集|爬取|搜集|收集|删除|清空',content):return None
    if re.search(r'我.*(?:薄弱|弱项|不熟悉|没掌握)|分析.*薄弱|薄弱点分析|查看.*薄弱|复习建议|复习计划|该复习|待复习|复习什么|(?:安排|开始).*复习|针对性练习',content):return 'review'
    if re.search(r'(查看|看看|最近|统计).*(练习|答题).*(记录|历史|情况|怎么样|统计)?',content):return 'summary'
    if re.search(r'(我要|开始|帮我|给我).*(练习|答题)|出.*题.*练习',content):return 'guidance'
    return None


def practice_create_request(content):
    """Parse an explicit request to start a practice set, without broad LLM routing."""
    if re.search(r'采集|爬取|搜集|收集|删除|清空', content):
        return None
    if re.search(r'针对性练习|复习建议|复习计划|安排复习|待复习|复习什么', content):
        return None
    if not re.search(r'(我要|开始|帮我|给我|安排).*(练习|答题)|出.*题.*练习', content):
        return None
    difficulty = 'any'
    for name, value in (('高级', 'expert'), ('进阶', 'advanced'), ('基础', 'basic')):
        if name in content:
            difficulty = value
            break
    amount = re.search(r'(\d{1,2})\s*道', content)
    topic_match = re.search(r'(?:练习|答题)(?:一下|一些|相关)?\s*(?:\d{1,2}\s*道\s*)?([A-Za-z][A-Za-z0-9+#.-]{1,30})', content)
    return {'limit': min(int(amount.group(1)), 20) if amount else 5,
            'difficulty': difficulty, 'topic': topic_match.group(1) if topic_match else None,
            'require_answer': True}


def format_summary(summary,sessions):
    labels={'again':'还需重练','partial':'部分掌握','confident':'比较熟悉'}
    ratings='、'.join(f'{labels[key]} {count} 次' for key,count in summary['self_assessments'].items()) or '暂无自评'
    return (f"练习记录：{summary['sessions']} 次练习，已提交 {summary['answers']} 次；"
            f"其中盲答 {summary['blind_answers']} 次，先看参考 {summary['reference_first']} 次，暂时不会 {summary['gave_up']} 次。\n"
            f'自评：{ratings}。\n'
            + ('最近练习：'+'；'.join(f"{s['answered']}/{s['total']} 道" for s in sessions[:3])+'。\n' if sessions else '')
            + '可在左侧“答题练习”恢复会话或查看参考和反馈。这里只汇总记录，不推断你的薄弱点或能力水平。')


def format_review(report):
    if not report['unique_questions']:
        return '目前没有可用于分析的练习记录，不能判断你的薄弱点。请在左侧“答题练习”先独立作答并自评；题库题量少不代表你不熟悉。原题变化或不可用的历史会保留，但不用于当前建议。'
    hints=[g for g in report['groups'] if g['kind'] in {'point','category'} and g['status']=='needs_review']
    text=f"复习依据：{report['unique_questions']} 道不同题的最近记录，{report['due_count']} 道已到复习时间。\n"
    text+='建议重点复习：'+'；'.join(f"{g['name']}（{g['reason']}）" for g in hints[:3])+'\n' if hints else '当前记录尚不足以发现集中的薄弱点，先按单题依据安排复习。\n'
    if report['recommendations']:
        text+='优先复习：\n'+'\n'.join(f"- {q['title']}：{q['reason']}" for q in report['recommendations'][:5])+'\n'
    if report['unassessed_count']:text+=f"还有 {report['unassessed_count']} 道未自评，可以先补充感受。\n"
    return text+'打开左侧“答题练习 → 复习建议”，点击“练习待复习题”后才会创建练习。这是记录与自评驱动的建议，不是能力分数；AI 点评单独供参考。'
