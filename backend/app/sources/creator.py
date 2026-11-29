import re
from urllib.parse import urlparse


def creator_id_from_url(platform: str, profile_url: str) -> str:
    parsed = urlparse(profile_url.strip())
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port:
        raise ValueError("Creator profile must be an HTTPS platform URL")
    patterns = {
        "douyin": ("www.douyin.com", r"/user/([A-Za-z0-9._-]+)"),
        "xhs": ("www.xiaohongshu.com", r"/user/profile/([A-Za-z0-9._-]+)"),
    }
    if platform not in patterns:
        raise ValueError("Only Douyin and Xiaohongshu creators are supported")
    host, pattern = patterns[platform]
    match = re.fullmatch(pattern, parsed.path.rstrip("/"))
    if parsed.hostname != host or match is None:
        raise ValueError("Creator profile URL does not match the selected platform")
    return match.group(1)
