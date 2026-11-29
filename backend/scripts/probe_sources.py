import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run_probe(args: argparse.Namespace) -> dict:
    root = Path(__file__).resolve().parents[2]
    crawler_root = root / "local-data" / "MediaCrawler_MCP_Server"
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).with_name("mediacrawler_server.py"))],
        cwd=crawler_root,
        env={
            **os.environ,
            "INTERVIEW_BANK_CRAWLER_LIMIT": str(args.limit),
            "CRAWLER_MAX_NOTES_COUNT": str(args.limit),
        },
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tool_name = "crawl_detail" if args.post_id else "crawl_creator" if args.creator_id else "crawl_search"
            parameters = {
                "platform": "dy" if args.platform == "douyin" else args.platform,
                "store_type": "json",
            }
            if args.post_id:
                parameters["video_id"] = [args.post_id]
            elif args.creator_id:
                parameters["creator_id"] = [args.creator_id]
            else:
                parameters["keywords"] = args.keywords
            result = await session.call_tool(tool_name, parameters)
            return {
                "platform": args.platform,
                "keywords": args.keywords if not args.post_id else None,
                "post_id": args.post_id,
                "creator_id": args.creator_id,
                "is_error": result.isError,
                "message": "\n".join(item.text for item in result.content if item.type == "text"),
            }


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe social sources via MediaCrawler MCP")
    parser.add_argument("--platform", required=True, choices=["xhs", "douyin"])
    parser.add_argument("--keywords", default="AI Agent 面试题")
    parser.add_argument("--post-id")
    parser.add_argument("--creator-id")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    outcome = asyncio.run(run_probe(args))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(outcome, ensure_ascii=False))


if __name__ == "__main__":
    main()
