"""Conservative text identity shared by admission and transactional publication."""

import re
import unicodedata


def concept_key(text: str) -> str:
    value = unicodedata.normalize("NFKC", text).casefold()
    value = re.sub(r"[\s?？。!！.,，、：:]", "", value)
    value = re.sub(r"^(?:请)?(?:解释|介绍|说明)(?:一下)?", "", value)
    value = re.sub(r"^(?:什么是|何为)", "", value)
    value = re.sub(r"(?:是什么|的概念|的定义)$", "", value)
    return value
