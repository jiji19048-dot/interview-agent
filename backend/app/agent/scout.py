import asyncio
import base64
import time
import threading
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx

from app.questions.repository import QuestionRepository
from app.sources.relevance import focused_term, mentions_term, post_matches_interview_intent, search_label, TOPIC_SUPPORT


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str


class _ResultLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.current_url: str | None = None
        self.current_title: list[str] = []
        self.hits: list[SearchHit] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "a" and "result-link" in (values.get("class") or "").split():
            self.current_url = values.get("href")
            self.current_title = []

    def handle_data(self, data: str) -> None:
        if self.current_url:
            self.current_title.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self.current_url:
            return
        href = self.current_url
        if href.startswith("//"):
            href = "https:" + href
        parsed = urlsplit(href)
        if parsed.hostname and parsed.hostname.endswith("duckduckgo.com"):
            href = parse_qs(parsed.query).get("uddg", [""])[0]
            parsed = urlsplit(href)
        title = " ".join("".join(self.current_title).split())
        if parsed.scheme in {"http", "https"} and parsed.hostname and title:
            self.hits.append(SearchHit(href, title))
        self.current_url = None
        self.current_title = []


def _fetch_search(query: str) -> str:
    with httpx.Client(timeout=20, follow_redirects=True) as client:
        response = client.get(
            "https://lite.duckduckgo.com/lite/", params={"q": query},
            headers={"User-Agent": "Mozilla/5.0 InterviewBank/0.1"},
        )
        response.raise_for_status()
        if len(response.content) > 1024 * 1024:
            raise RuntimeError("Search results page is too large")
        return response.text


class _HeadingLinks(HTMLParser):
    """Public result headings only; navigation links are not search hits."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.heading=0;self.href=None;self.title=[];self.hits=[]
    def handle_starttag(self,tag,attrs):
        if tag in {'h2','h3'}:self.heading+=1
        if tag=='a' and self.heading:
            self.href=dict(attrs).get('href');self.title=[]
    def handle_data(self,data):
        if self.href:self.title.append(data)
    def handle_endtag(self,tag):
        if tag=='a' and self.href:
            href=self.href;self.href=None
            if href.startswith('//'):href='https:'+href
            parsed=urlsplit(href)
            if parsed.hostname and parsed.hostname.endswith('bing.com') and parsed.path=='/ck/a':
                encoded=parse_qs(parsed.query).get('u',[''])[0]
                if encoded.startswith('a1'):
                    try:href=base64.urlsafe_b64decode(encoded[2:]+'='*(-len(encoded[2:])%4)).decode()
                    except (ValueError,UnicodeError):return
            parsed=urlsplit(href);title=' '.join(''.join(self.title).split())
            if parsed.scheme in {'https','http'} and parsed.hostname and title:self.hits.append(SearchHit(href,title))
        if tag in {'h2','h3'}:self.heading=max(0,self.heading-1)


def _provider_page(endpoint,parameter,query):
    with httpx.Client(timeout=httpx.Timeout(8,connect=4),follow_redirects=True) as client:
        response=client.get(endpoint,params={parameter:query},headers={'User-Agent':'Mozilla/5.0 InterviewBank/0.1'})
        response.raise_for_status()
        if len(response.content)>1024*1024:raise httpx.HTTPError('SEARCH_RESPONSE_TOO_LARGE')
        return response.text


def _sogou_search(query):return _provider_page('https://www.sogou.com/web','query',query)
def _bing_search(query):return _provider_page('https://cn.bing.com/search','q',query)


class SearchUnavailable(httpx.HTTPError):
    def __init__(self,failures):
        super().__init__('SEARCH_PROVIDERS_UNAVAILABLE')
        self.failures=failures


class WebSearch:
    def __init__(self,fetch=None,*,providers=None):
        # Injected legacy fetches keep their existing HTML parser contract.
        self.providers=providers if providers is not None else (
            [('injected',fetch,'duckduckgo')] if fetch else
            [('sogou',_sogou_search,'heading'),('bing',_bing_search,'heading')])
        self._cooldown={};self._lock=threading.Lock()

    def search_with_diagnostics(self,query):
        failures=[];had_results_page=False
        for name,fetch,format in self.providers:
            with self._lock:unavailable=self._cooldown.get(name,0)>time.monotonic()
            if unavailable:
                failures.append({'provider':name,'code':'SEARCH_PROVIDER_COOLDOWN'});continue
            try:
                page=fetch(query)
                parser=_ResultLinks() if format=='duckduckgo' else _HeadingLinks()
                parser.feed(page)
                if not parser.hits and (re.search(r'<title>[^<]*(?:安全验证|验证码|验证中心|captcha)',page,re.I) or
                        re.search(r'请输入验证码|访问过于频繁|verify you are human|unusual traffic',page,re.I)):
                    raise httpx.HTTPError('SEARCH_CHALLENGE')
                # A page without results and without an explicit zero-result
                # marker may be a changed layout; do not silently claim no hits.
                if not parser.hits and not re.search(r'没有找到|未找到|找不到|no results|did not match|没有相关',page,re.I):
                    raise httpx.HTTPError('SEARCH_FORMAT_UNSUPPORTED')
                had_results_page=True
                unique={}
                for hit in parser.hits:unique.setdefault(hit.url,hit)
                hits=list(unique.values())
                if name!='injected':hits=[hit for hit in hits if SourceScout._eligible(hit,query)]
                if hits:return {'hits':hits[:10],'provider':name,'provider_errors':failures}
            except (httpx.HTTPError,TimeoutError) as error:
                failures.append({'provider':name,'code':'SEARCH_TIMEOUT' if isinstance(error,(httpx.TimeoutException,TimeoutError)) else 'SEARCH_UNAVAILABLE'})
                with self._lock:self._cooldown[name]=time.monotonic()+60
        if not had_results_page:raise SearchUnavailable(failures)
        return {'hits':[],'provider':None,'provider_errors':failures}

    def __call__(self,query):return self.search_with_diagnostics(query)['hits']


class SourceScout:
    def __init__(
        self, repository: QuestionRepository, source_service, *, search=None, model=None,
        max_searches: int = 6, max_new_sources: int = 10,
    ):
        self.repository = repository
        self.source_service = source_service
        self.search = search or WebSearch()
        self.model = model
        self.max_searches = max_searches
        self.max_new_sources = max_new_sources

    async def _queries(self, source: dict) -> list[str]:
        base = source["keywords"].strip()
        focus = focused_term(base)
        label = search_label(focus) if focus else base
        previous_queries = self.repository.recent_search_queries(source["id"])
        previous = set(previous_queries)
        last_scout = self.repository.recent_scout_run(source["id"])
        if last_scout and last_scout["created_count"] > 0:
            productive = next((query for query in previous_queries if query != base), None)
            if productive:
                return [base, productive]
        variants = (
            f"{label} 面经 真题", f"{label} 高频面试题 答案",
            f"{label} {datetime.now().astimezone().year} 面试题",
            f"{label} 项目面试题", f"{label} 原理面试题",
        )
        fallback = next((item for item in variants if item not in previous and item != base), variants[0])
        if last_scout and last_scout["created_count"] == 0 and previous_queries:
            self.repository.record_agent_decision(
                source["id"], "keyword_changed",
                "上次网页发现没有产生新来源，改用未尝试的搜索词", query=fallback,
            )
        if self.model is None:
            return list(dict.fromkeys((base, fallback)))
        recent = self.repository.recent_source_runs(source["id"])
        prompt = (
            "你正在寻找可靠的技术面试题网页。提出一个与原主题一致、不同于已有搜索词的搜索词。"
            "只返回 JSON：{\"query\":\"...\"}，不要网址或解释。\n"
            f"原主题：{base}\n最近采集："
            f"{[(run['status'], run['candidate_count']) for run in recent]}\n"
            f"上次网页发现新增来源：{last_scout['created_count'] if last_scout else '暂无记录'}\n"
            f"已搜索：{', '.join(previous_queries[:10]) or base}"
        )
        try:
            value = json.loads(await asyncio.to_thread(self.model.answer, prompt))["query"]
            if (
                isinstance(value, str) and 2 <= len(value) <= 60
                and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 _+#.-]+", value)
                and value != base and value not in previous
                and (focus is None or mentions_term(value, focus))
                and re.search(r"面试|面经|真题|interview", value, re.I)
            ):
                return [base, value]
        except (ValueError, KeyError, TypeError, RuntimeError):
            pass
        return list(dict.fromkeys((base, fallback)))

    @staticmethod
    def _eligible(hit: SearchHit, query: str) -> bool:
        host = (urlsplit(hit.url).hostname or "").lower()
        if not host or host.endswith(("duckduckgo.com", "google.com", "bing.com", "sogou.com", "baidu.com")):
            return False
        if host.endswith(("douyin.com", "xiaohongshu.com")):
            return False
        focus = focused_term(query)
        return (focus is None or any(mentions_term(hit.title,term) for term in (focus,*TOPIC_SUPPORT.get(focus,())))) and post_matches_interview_intent(
            hit.title, "", query,
        )

    def _domain_scores(self) -> dict[str, tuple[int, float]]:
        scores: dict[str, list[int]] = {}
        cutoff = datetime.now(timezone.utc) - timedelta(days=14)
        for source in self.repository.list_agent_sources(limit=1000):
            if source["quality_override"] is None and (
                source["quality_score"] is None or not source["assessed_at"]
                or datetime.fromisoformat(source["assessed_at"]) < cutoff
            ):
                continue
            host = (urlsplit(source["keywords"]).hostname or "").lower()
            scores.setdefault(host, []).append(
                source["quality_override"] if source["quality_override"] is not None else source["quality_score"]
            )
        return {host: (len(values), sum(values) / len(values)) for host, values in scores.items()}

    async def run_due(self, *, local_date: str | None = None) -> list[dict]:
        local_date = local_date or datetime.now().astimezone().date().isoformat()
        used_searches, created = self.repository.scout_usage(local_date)
        domain_scores = self._domain_scores()
        runs = []
        seeds = [source for source in self.repository.list_sources(enabled_only=True)
                 if source["source_type"] == "keyword"]
        seeds.sort(
            key=lambda source: source["quality_override"] if source["quality_override"] is not None
            else source["quality_score"] if source["quality_score"] is not None else 50,
            reverse=True,
        )
        for seed in seeds:
            if used_searches >= self.max_searches or created >= self.max_new_sources:
                continue
            if not self.repository.claim_scout_run(seed["id"], local_date):
                continue
            query_count = 0
            created_count = 0
            errors = []
            domain_counts: Counter[str] = Counter()
            try:
                for query in await self._queries(seed):
                    if used_searches >= self.max_searches or created >= self.max_new_sources:
                        break
                    used_searches += 1
                    query_count += 1
                    self.repository.record_agent_decision(seed["id"], "searched", "搜索公开网页", query=query)
                    try:
                        hits = await asyncio.to_thread(self.search, query)
                    except Exception as exc:
                        errors.append(str(exc))
                        self.repository.record_agent_decision(seed["id"], "search_failed", str(exc), query=query)
                        continue
                    for hit in sorted(
                        hits,
                        key=lambda item: domain_scores.get((urlsplit(item.url).hostname or "").lower(), (0, 50))[1],
                        reverse=True,
                    ):
                        if created >= self.max_new_sources:
                            break
                        if not self._eligible(hit, query) or self.repository.has_captured_url(hit.url):
                            continue
                        host = (urlsplit(hit.url).hostname or "").lower()
                        sample_size, average = domain_scores.get(host, (0, 50))
                        if sample_size >= 3 and average < 30:
                            continue
                        if domain_counts[host] >= 2:
                            continue
                        try:
                            page, is_new = self.repository.create_agent_page(
                                hit.url, hit.title, seed["topic"], seed["id"], query,
                            )
                        except ValueError:
                            continue
                        if not is_new:
                            continue
                        domain_counts[host] += 1
                        created += 1
                        created_count += 1
                        self.repository.record_agent_decision(
                            page["id"], "discovered", f"由主题 {seed['topic']} 的搜索结果发现", query=query,
                        )
                        runs.append(await self.source_service.run(page["id"], local_date=local_date))
            finally:
                self.repository.finish_scout_run(
                    seed["id"], local_date, query_count, created_count,
                    "; ".join(errors)[:500] or None,
                )
        return runs
