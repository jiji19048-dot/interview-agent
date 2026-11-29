import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse, urlunparse

PAGE_EXTRACT = """() => ({
  title: document.title,
  url: location.href,
  text: document.body.innerText.slice(0, 100000),
  images: [...document.images].filter(img => {
    const box = img.getBoundingClientRect();
    return box.width >= 220 && box.height >= 170 && img.complete;
  }).slice(0, 30).map(img => ({
    src: img.currentSrc || img.src,
    alt: img.alt,
    width: img.naturalWidth,
    height: img.naturalHeight
  }))
})"""

PROFILE_LINK_EXTRACT = """() => ({
  links: [...document.querySelectorAll('a[href]')].map(a => ({
    href: a.href,
    region: a.closest('[data-e2e]')?.getAttribute('data-e2e') || ''
  }))
})"""

CREATOR_POST_EXTRACT = """() => ({
  title: document.title,
  url: location.href,
  text: document.body.innerText.slice(0, 100000),
  author_url: document.querySelector('[data-e2e="user-info"] a[href*="/user/"]')?.href || '',
  images: [...document.querySelectorAll('[data-e2e="player-container"] [class~="dySwiperSlide"]')]
    .slice(0, 30).map(slide => slide.querySelector('img'))
    .filter(Boolean).map(img => ({
      src: img.currentSrc || img.src,
      alt: img.alt,
      width: img.naturalWidth,
      height: img.naturalHeight
    }))
})"""


def creator_post_links(links: list[dict], limit: int) -> list[str]:
    result = []
    seen = set()
    for item in links:
        if item.get("region") != "scroll-list":
            continue
        link = item.get("href", "")
        parsed = urlparse(link)
        if parsed.scheme != "https" or parsed.hostname != "www.douyin.com":
            continue
        parts = parsed.path.strip("/").split("/")
        if len(parts) != 2 or parts[0] not in {"note", "video"} or not parts[1].isdigit():
            continue
        canonical = urlunparse(("https", "www.douyin.com", parsed.path, "", "", ""))
        if canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
        if len(result) >= limit:
            break
    return result


def extract_json(content) -> dict:
    for item in content:
        if item.type != "text":
            continue
        text = item.text.split("### Ran Playwright code", 1)[0]
        first = text.find("{")
        last = text.rfind("}")
        if first >= 0 and last > first:
            try:
                return json.loads(text[first:last + 1])
            except json.JSONDecodeError:
                pass
    raise ValueError("Browser MCP did not return structured page data")


def profile_for_url(url: str, root: Path) -> Path:
    host = urlparse(url).hostname or ""
    if host == "feishu.cn" or host.endswith(".feishu.cn"):
        platform_dir = "cdp_feishu_user_data_dir"
    elif host == "douyin.com" or host.endswith(".douyin.com"):
        platform_dir = "cdp_dy_user_data_dir"
    else:
        platform_dir = "cdp_xhs_user_data_dir"
    return root / "MediaCrawler_MCP_Server" / "browser_data" / platform_dir


async def probe(url: str, profile: Path) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(
        command="cmd.exe",
        args=[
            "/c", "npx", "-y", "@playwright/mcp", "--browser", "msedge",
            "--headless", "--user-data-dir", str(profile), "--snapshot-mode", "none",
        ],
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            if not {"browser_navigate", "browser_evaluate"} <= tools:
                raise RuntimeError("Browser MCP lacks navigation or evaluation tools")
            await session.call_tool("browser_navigate", {"url": url})
            await asyncio.sleep(3)
            result = await session.call_tool("browser_evaluate", {"function": PAGE_EXTRACT})
            if result.isError:
                raise RuntimeError("Browser MCP page evaluation failed")
            if result.structuredContent:
                return result.structuredContent
            try:
                return extract_json(result.content)
            except ValueError as exc:
                raise ValueError(f"Browser MCP output: {str(result.content)[:500]}") from exc


async def probe_creator(url: str, profile: Path, limit: int) -> list[dict]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(
        command="cmd.exe",
        args=[
            "/c", "npx", "-y", "@playwright/mcp", "--browser", "msedge",
            "--headless", "--user-data-dir", str(profile), "--snapshot-mode", "none",
        ],
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await session.call_tool("browser_navigate", {"url": url})
            await asyncio.sleep(3)
            links_result = await session.call_tool("browser_evaluate", {"function": PROFILE_LINK_EXTRACT})
            if links_result.isError:
                raise RuntimeError("Browser MCP could not read creator links")
            payload = links_result.structuredContent or extract_json(links_result.content)
            links = creator_post_links(payload.get("links", []), limit)
            pages = []
            for link in links:
                navigation = await session.call_tool("browser_navigate", {"url": link})
                if navigation.isError:
                    continue
                await asyncio.sleep(2)
                result = await session.call_tool("browser_evaluate", {"function": CREATOR_POST_EXTRACT})
                if result.isError:
                    continue
                page = result.structuredContent or extract_json(result.content)
                pages.append(page)
            return pages


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect a public source via browser MCP")
    parser.add_argument("--url", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--creator-limit", type=int, default=0)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2] / "local-data"
    profile = profile_for_url(args.url, root)
    result = (
        {"pages": asyncio.run(probe_creator(args.url, profile, min(max(args.creator_limit, 1), 50)))}
        if args.creator_limit else asyncio.run(probe(args.url, profile))
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = (
        {"page_count": len(result["pages"])} if args.creator_limit else
        {"title": result["title"], "image_count": len(result["images"])}
    )
    print(json.dumps(summary, ensure_ascii=True))


if __name__ == "__main__":
    main()
