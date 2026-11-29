import os
import sys
from pathlib import Path


def configured_limit() -> int:
    return max(1, min(int(os.getenv("INTERVIEW_BANK_CRAWLER_LIMIT", "10")), 50))


def main() -> None:
    crawler_root = Path(__file__).resolve().parents[2] / "local-data" / "MediaCrawler_MCP_Server"
    if not (crawler_root / "main.py").exists():
        raise SystemExit(f"MediaCrawler MCP source is missing: {crawler_root}")
    sys.path.insert(0, str(crawler_root))

    import config
    import main as crawler_main

    config.ENABLE_GET_MEIDAS = True
    config.ENABLE_GET_COMMENTS = False
    config.ENABLE_CDP_MODE = True
    config.CUSTOM_BROWSER_PATH = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    config.CRAWLER_MAX_NOTES_COUNT = configured_limit()
    config.MAX_CONCURRENCY_NUM = 1

    original_set_config = crawler_main.set_config

    def set_config_with_mode(crawler_type: str, platform: str, **kwargs) -> None:
        config.CRAWLER_TYPE = crawler_type
        original_set_config(crawler_type=crawler_type, platform=platform, **kwargs)

    crawler_main.set_config = set_config_with_mode
    crawler_main.mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
