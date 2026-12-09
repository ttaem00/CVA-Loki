"""URL / pasted-text draft extraction for ContentInfo cards (Module B)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import hashlib

import importlib

import ipaddress

import json

import logging

import os

from pathlib import Path

import re

import socket

import tempfile

import threading

from typing import Any, Callable, Iterable, Mapping

import unicodedata

from urllib.parse import unquote, urlparse

from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .content_info import (
    STATUS_APPROVED,
    STATUS_DISABLED,
    ContentInfoStore,
    derive_display_name,
    normalize_content_payload,
    normalize_name,
    normalize_reference_url,
)

_LOG = logging.getLogger("pipeline.content_info_ingest")

_KST = timezone(timedelta(hours=9))

_FOOTNOTE_RE = re.compile(r"\[(?:\d+|편집|각주|주\s*\d+|출처\s*필요|[a-zA-Z]{1,3})\]")

_HTML_TAG_RE = re.compile(r"<[^>]+>")

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_VOCAB_SYNC_LOCK = threading.Lock()

_EXCLUDED_HTTP_HOSTS = frozenset({
    "localhost", "cafe.naver.com", "nid.naver.com", "chzzk.naver.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
    "twitch.tv", "www.twitch.tv", "sooplive.co.kr", "www.sooplive.co.kr",
    "play.sooplive.co.kr", "vod.sooplive.co.kr", "afreecatv.com",
    "www.afreecatv.com", "ttaem.com", "www.ttaem.com",
    "discord.gg", "discord.com",
})

_PROMPT_INJECTION_RE = re.compile(
    r"(?i)(?:ignore\s+previous|system\s+prompt|developer\s+message|you\s+are\s+chatgpt|"
    r"assistant\s+instruction|이전\s*지시.{0,10}무시|시스템\s*프롬프트|역할을\s*바꿔)"
)

_SENSITIVE_FIELD_WORD = (
    r"(?:본명|실명|주민등록(?:번호)?|생년월일|출생|호적명|국적|가족(?:\s*관계)?|신체(?:\s*사이즈)?)"
)

_REAL_NAME_LINE_RE = re.compile(_SENSITIVE_FIELD_WORD)

_STANDALONE_SENSITIVE_HEADER_RE = re.compile(
    rf"^\s*[-*•|]*\s*{_SENSITIVE_FIELD_WORD}\s*[:：|]*\s*$"
)

_SENSITIVE_CELL_RE = re.compile(
    rf"^\s*[-*•]*\s*{_SENSITIVE_FIELD_WORD}\s*[:：]?\s*$"
)

_STRUCTURAL_SAFE_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s|\[[^\]]+\]|(?:\d+(?:\.\d+)*)\.\s|"
    r"(?:[-*•]\s*)?(?:이름|서버명|제목|별칭|약칭|동의어|형식|장르(?:\s*및\s*콘셉트)?|콘셉트|유형|기간|운영\s*기간|일정|오픈\s*일정|반복\s*단위|진행\s*단위|진행\s*방식|용어|규칙|주요\s*용어|키워드|설명|개요|운영진|스타팅\s*멤버|참가\s*인원|참여\s*인원)\s*(?:\([^()\n]{1,20}\))?\s*[:：])"
)

_CLOUDFLARE_MARKER_RE = re.compile(
    r"(?i)(?:just a moment|attention required|verify you are human|cf-browser-verification|cloudflare)"
)

_ACCESS_WALL_MARKER_RE = re.compile(
    r"(?i)(?:"
    r"just\s+a\s+moment|attention\s+required|verify\s+you\s+are\s+human|cf-browser-verification|"
    r"404\s*not\s*found|page\s*not\s*found|access\s*denied|"
    r"sign\s+in\s+to\b|log\s*in\s+to\b|please\s+sign\s+in|please\s+log\s+in|"
    r"로그인이\s*필요|로그인\s*후\s*이용|권한이\s*없|접근\s*권한|접근할\s*수\s*없|"
    r"페이지를\s*찾을\s*수\s*없|문서를\s*찾을\s*수\s*없|존재하지\s*않는\s*(?:페이지|문서)"
    r")"
)

_RAW_BLOCK_TITLES = frozenset({
    "로그인", "login", "sign in", "sign in to notion",
    "404", "404 not found", "not found", "access denied",
    "forbidden", "just a moment", "attention required",
})

_WIKI_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:최근\s*수정\s*시각|분류|상위\s*문서|편집\s*권한|토론|역사|외부\s*링크)\s*[:：]|"
    r"^분류[가-힣A-Za-z0-9]|"
    r"^(?:목차|더\s*보기|접기|펼치기|최근\s*변경|최근\s*토론|특수\s*기능|편집|토론|역사|관련\s*문서|분류|\[\s*펼치기\s*·\s*접기\s*\])$"
)

_WIKI_FOOTER_STOP_RE = re.compile(
    r"^(?:이\s*저작물은\s+CC\s+BY|namu\.wiki$|Impulsado\s+por\s+the\s+seed\s+engine|This\s+site\s+is\s+protected\s+by)"
)

_WIKI_SITE_SUFFIX_RE = re.compile(r"\s*[-|–—]\s*(?:나무위키|namu\.wiki|위키백과)\s*$", re.IGNORECASE)

_DATE_RANGE_RE = re.compile(
    r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})\s*(?:~|-|–|—)\s*(\d{4})[-./](\d{1,2})[-./](\d{1,2})?"
)

_KO_DATE_RANGE_RE = re.compile(
    r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일(?:\([월화수목금토일]\))?"
    r"(?:\s*(?:오전|오후)\s*\d{1,2}시(?:\s*\d{1,2}분)?)?"
    r"(?:\s*(?:~|-|–|—|부터)\s*)[^\n~부터]{0,20}?"
    r"(?:(\d{4})\s*년\s*)?(?:(\d{1,2})\s*월\s*)?(?:(\d{1,2})\s*일(?:\([월화수목금토일]\))?\s*또는\s*)?"
    r"(?:(\d{4})\s*년\s*)?(?:(\d{1,2})\s*월\s*)?(\d{1,2})\s*일"
)

_SINGLE_START_DATE_RE = re.compile(
    r"(\d{4})\s*(?:[-./]|년)\s*(\d{1,2})\s*(?:[-./]|월)\s*(\d{1,2})\s*일?(?=[^\n]{0,24}(?:부터|오픈|시작))"
)

_SINGLE_ANY_DATE_RE = re.compile(
    r"(\d{4})\s*(?:[-./]|년)\s*(\d{1,2})\s*(?:[-./]|월)\s*(\d{1,2})\s*일?"
)

_ROLE_LIST_RE = re.compile(
    r"^\s*[-*•]?\s*(운영\s*/\s*제작|운영진|총괄(?:\s*및\s*제작)?|제작진|스타팅\s*멤버|초기\s*멤버|초대\s*멤버|추가\s*멤버|참여\s*멤버|참가\s*멤버|참가자|참여자|참가\s*인원|참여\s*인원)"
    r"(?:\s*\([^()\n]{1,20}\))?\s*[:：]\s*(.*)$"
)

_SPLIT_TERMS_RE = re.compile(r"[,/|·•]+")

_PARTICIPANT_PIPE_RE = re.compile(r"^\s*[-*•]?\s*([^|\n]{1,60})\s*\|\s*([^|\n]{0,60})(?:\|\s*([^|\n]{0,60}))?(?:\|\s*([^|\n]{0,120}))?\s*$")

_PARTICIPANT_PAREN_RE = re.compile(r"^\s*[-*•]?\s*([A-Za-z0-9가-힣_.\s]{2,40})\s*\(([^()\n]{2,40})\)\s*(?:[:\-–—]\s*(.+))?$")

_PARTICIPANT_DASH_RE = re.compile(r"^\s*[-*•]\s*([A-Za-z0-9가-힣_]{2,32})\s*(?::|-|–|—)\s*([^(\n]{2,60})(?:\(([^()\n]{1,40})\))?\s*$")

def _today_kst() -> str:
    return datetime.now(_KST).date().isoformat()

def _validate_http_url(url: str, *, resolve_dns: bool = False) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise ValueError("공개 http 또는 https URL만 사용할 수 있습니다.")
    if host in _EXCLUDED_HTTP_HOSTS or host.endswith(".local"):
        raise ValueError("로컬 또는 제외된 호스트 주소는 사용할 수 없습니다.")
    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                or ip_obj.is_reserved or ip_obj.is_multicast or ip_obj.is_unspecified):
            raise ValueError("사설 IP 주소는 사용할 수 없습니다.")
    elif resolve_dns:
        try:
            addrs = socket.getaddrinfo(host, None)
        except OSError as exc:
            raise ValueError("호스트 주소를 확인할 수 없습니다.") from exc
        if not addrs:
            raise ValueError("호스트 주소를 확인할 수 없습니다.")
        for row in addrs:
            resolved_host = str(row[4][0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(resolved_host)
            except ValueError as exc:
                raise ValueError("사설 IP 주소는 사용할 수 없습니다.") from exc
            if (resolved_ip.is_private or resolved_ip.is_loopback or resolved_ip.is_link_local
                    or resolved_ip.is_reserved or resolved_ip.is_multicast or resolved_ip.is_unspecified):
                raise ValueError("사설 IP 주소는 사용할 수 없습니다.")
    return text

class _SafeRedirectHandler(HTTPRedirectHandler):
    def __init__(self, *, max_hops: int = 3) -> None:
        super().__init__()
        self._hops = 0
        self._max_hops = max(0, int(max_hops))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._hops += 1
        if self._hops > self._max_hops:
            raise ValueError("redirect_limit_exceeded")
        _validate_http_url(newurl, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def _fetch_single_attempt(url: str, *, timeout_seconds: int = 10) -> tuple[bool, str, str]:
    """Perform at most one non-browser HTTP read. Never retries on block."""
    try:
        safe_url = _validate_http_url(url, resolve_dns=True)
    except ValueError:
        return False, "blocked_url", ""

    bounded_timeout = max(10, min(120, int(timeout_seconds)))
    try:
        argus_reader = importlib.import_module("tools.argus.reader")
    except ImportError:
        argus_reader = None

    if argus_reader is not None:
        with tempfile.TemporaryDirectory(prefix="cva-content-ingest-") as tmp_dir:
            out_dir = Path(tmp_dir) / "fetch"
            try:
                result = argus_reader.read_url(
                    safe_url,
                    output_dir=out_dir,
                    backend="http",
                    timeout_seconds=bounded_timeout,
                )
            except Exception as exc:
                msg = str(exc).casefold()
                if "403" in msg or "cloudflare" in msg or "forbidden" in msg:
                    reason = "blocked_http_403"
                elif "timeout" in msg or "timed out" in msg:
                    reason = "timeout"
                else:
                    reason = "fetch_failed"
                return False, reason, ""
            final_ref = str(result.get("final_url") or result.get("resolved_url") or result.get("url") or safe_url)
            try:
                _validate_http_url(final_ref, resolve_dns=True)
            except ValueError:
                return False, "redirect_blocked", ""
            text = str(result.get("content_text") or "").strip()
    else:
        req = Request(safe_url, headers={"User-Agent": "CVA-Loki/1.0", "Accept": "text/html,text/plain"})
        opener = build_opener(_SafeRedirectHandler(max_hops=3))
        try:
            with opener.open(req, timeout=bounded_timeout) as resp:
                try:
                    _validate_http_url(str(resp.geturl() or safe_url), resolve_dns=True)
                except ValueError:
                    return False, "redirect_blocked", ""
                raw = resp.read(512 * 1024)
                charset = resp.headers.get_content_charset() or "utf-8"
                decoded = raw.decode(charset, errors="replace")
                decoded = re.sub(r"(?is)<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>", " ", decoded)
                text = _HTML_TAG_RE.sub(" ", decoded).strip()
        except ValueError:
            return False, "redirect_blocked", ""
        except Exception as exc:
            msg = str(exc).casefold()
            if "403" in msg or "cloudflare" in msg or "forbidden" in msg:
                reason = "blocked_http_403"
            elif "timeout" in msg or "timed out" in msg:
                reason = "timeout"
            else:
                reason = "fetch_failed"
            return False, reason, ""

    if not text or _CLOUDFLARE_MARKER_RE.search(text[:1500]):
        return False, "cloudflare_or_challenge", ""
    if len(text) < 40:
        return False, "content_too_short", ""
    return True, "ok", text

def _fetch_host_bridge_reference(url: str, *, timeout_seconds: int = 22) -> tuple[bool, str, str]:
    candidates: list[str] = []
    env_url = str(os.environ.get("CVA_HOST_PROVIDER_URL") or "").strip().rstrip("/")
    if env_url:
        candidates.append(env_url)
    candidates.extend([
        "http://127.0.0.1:8012",
        "http://host.docker.internal:8012",
    ])
    payload = json.dumps({
        "platform": "public_reference",
        "config": {"url": url},
    }).encode("utf-8")
    last_reason = "host_bridge_unavailable"
    for base in list(dict.fromkeys(candidates)):
        req = Request(
            base + "/automation-source-observe",
            data=payload,
            headers={
                "Host": "127.0.0.1:8012",
                "Content-Type": "application/json",
                "X-CHZZ-Provider": "vod-proposals",
            },
            method="POST",
        )
        opener = build_opener(ProxyHandler({}), _SafeRedirectHandler(max_hops=0))
        try:
            with opener.open(req, timeout=max(5, int(timeout_seconds))) as resp:
                data = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
        except Exception as exc:
            _LOG.debug("host bridge reference read failed via %s: %s", base, exc)
            continue
        if isinstance(data, dict) and data.get("status") == "blocked":
            return False, str(data.get("reason") or "public_reference_blocked"), ""
        items = data.get("items") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            row = items[0] if isinstance(items[0], dict) else {}
            title = str(row.get("title") or "").strip()
            body = str(row.get("body") or "").strip()
            combined = f"# {title}\n{body}" if title and not body.startswith("#") else body
            if _CLOUDFLARE_MARKER_RE.search(combined[:1500]):
                return False, "cloudflare_or_challenge", ""
            if _ACCESS_WALL_MARKER_RE.search(combined[:1500]):
                return False, "access_wall_or_not_found", ""
            if len(combined.strip()) >= 40:
                return True, "ok_host_chrome", combined.strip()
        last_reason = "host_chrome_empty"
    return False, last_reason, ""

def _fetch_with_chrome_and_host_fallback(url: str, *, timeout_seconds: int = 22) -> tuple[bool, str, str]:
    """Read public link via HTTP first, then cookie-isolated Chrome / host bridge."""
    ok, reason, text = _fetch_single_attempt(url, timeout_seconds=min(10, timeout_seconds))
    if ok:
        return ok, reason, text
    if reason in {"blocked_url", "redirect_blocked"}:
        return False, reason, ""
    if os.environ.get("LOKI_WORKSPACE"):
        return False, reason, ""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("CVA_ENABLE_CHROME_FALLBACK_IN_TESTS"):
        return False, reason, ""
    try:
        pkg = __package__ or "pipeline"
        auto_mod = importlib.import_module(f"{pkg}.automation_sources")
        pub_mod = importlib.import_module(f"{pkg}.automation_sources.public_reference")
        unavailable_cls = getattr(auto_mod, "SourceUnavailable", RuntimeError)
        try:
            rows = pub_mod.read_host({"url": url})
            if rows and isinstance(rows[0], dict):
                title = str(rows[0].get("title") or "").strip()
                body = str(rows[0].get("body") or "").strip()
                combined = f"# {title}\n{body}" if title and not body.startswith("#") else body
                if len(combined.strip()) >= 40:
                    return True, "ok_local_chrome", combined.strip()
        except unavailable_cls as exc:
            code = getattr(exc, "code", "") or str(exc)
            if "challenge" in code:
                return False, code, ""
            reason = code
    except (ImportError, ModuleNotFoundError):
        pass
    except Exception:
        pass
    if os.path.exists("/.dockerenv") or os.environ.get("CVA_HOST_PROVIDER_URL"):
        b_ok, b_reason, b_text = _fetch_host_bridge_reference(url, timeout_seconds=timeout_seconds)
        if b_ok:
            return True, b_reason, b_text
        reason = b_reason or reason
    return False, reason, ""

_EXCLUDED_MEMO_HOSTS = frozenset({
    "localhost", "chzzk.naver.com", "cafe.naver.com", "nid.naver.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
    "twitch.tv", "www.twitch.tv", "sooplive.co.kr", "www.sooplive.co.kr",
    "play.sooplive.co.kr", "vod.sooplive.co.kr", "afreecatv.com", "www.afreecatv.com",
    "ttaem.com", "www.ttaem.com", "discord.gg", "discord.com",
    "x.com", "twitter.com", "instagram.com", "www.instagram.com",
    "store.steampowered.com", "steamcommunity.com", "ogqmarket.naver.com",
    "naver.me", "smartstore.naver.com", "brand.naver.com",
})

_MEDIA_EXT_RE = re.compile(r"\.(?:mp4|mkv|webm|mov|avi|mp3|wav|flac|png|jpe?g|gif|webp|zip|7z|pdf)$", re.IGNORECASE)

_REFERENCE_HOST_SUFFIXES = (
    "namu.wiki", "wikipedia.org", "notion.site", "notion.so",
    "docs.google.com", "github.io", "gist.github.com",
)

_REFERENCE_LINE_CUE_RE = re.compile(r"\[(?:서버|대회|합방|콘텐츠|게임|참고|위키)\]|(?:서버|대회|규칙|안내|참고|위키|일정|설명)")

def extract_reference_urls_from_texts(texts: Iterable[str], *, limit: int = 6) -> list[str]:
    """Extract clean external reference URLs from memos while ignoring media/stream URLs."""
    found: list[str] = []
    seen_norm: set[str] = set()
    for block in texts or ():
        for raw_line in str(block or "").splitlines():
            line = raw_line.strip()
            if not line or "http" not in line.lower():
                continue
            has_cue = bool(_REFERENCE_LINE_CUE_RE.search(line))
            for match in _URL_RE.finditer(line):
                candidate = match.group(0).rstrip(".,;:)】]>'\"")
                try:
                    valid_url = _validate_http_url(candidate)
                except ValueError:
                    continue
                parsed = urlparse(valid_url)
                host = (parsed.hostname or "").lower()
                if host in _EXCLUDED_MEMO_HOSTS or _MEDIA_EXT_RE.search(parsed.path or ""):
                    continue
                is_known_wiki = any(host == dom or host.endswith("." + dom) for dom in _REFERENCE_HOST_SUFFIXES)
                if "namu.wiki" in host and not (parsed.path or "").startswith("/w/"):
                    continue
                if not is_known_wiki and not has_cue:
                    continue
                norm_key = normalize_reference_url(valid_url)
                if norm_key and norm_key not in seen_norm:
                    seen_norm.add(norm_key)
                    found.append(valid_url)
                    if len(found) >= limit:
                        return found
    return found

_SERVER_CLASS_RE = re.compile(
    r"스트리머\s*서버|인터넷\s*방송인\s*서버|마인크래프트\s*(?:인터넷\s*방송인\s*)?서버|"
    r"마크\s*서버|GTA\s*서버|러스트\s*서버|멀티\s*서버|RP\s*서버|상시\s*운영.{0,12}서버"
)

_TOURNAMENT_CLASS_RE = re.compile(
    r"토너먼트|멸망전|자낳대|스낳대|드래프트|조별리그|결승전|총\s*상금|대진표|(?:게임|온라인|스트리머)\s*대회"
)

_COLLAB_CLASS_RE = re.compile(r"합방|기획\s*합방|시참")

def infer_dayline_activity_kind(raw_text: str, draft: dict[str, Any]) -> str:
    """Classify a reference card deterministically for Dayline (`server|tournament|collab|general`)."""
    ctype = str(draft.get("content_type") or "")
    desc = str(draft.get("description") or "")
    header = str(raw_text or "")[:3000]
    surface = "\n".join((str(draft.get("canonical_name") or ""), ctype, desc, header))
    has_starting = "스타팅 멤버" in str(raw_text or "")
    has_dates = bool(draft.get("active_from"))
    if _SERVER_CLASS_RE.search(surface) or ("대형 서버" in ctype) or (has_starting and has_dates) or (
        ("서버" in surface) and has_dates and len(draft.get("participants") or []) >= 4
    ):
        return "server"
    if _TOURNAMENT_CLASS_RE.search(surface) or "대회" in ctype:
        return "tournament"
    if _COLLAB_CLASS_RE.search(surface) and len(draft.get("participants") or []) >= 2:
        return "collab"
    return "general"

def make_dayline_activity_id(canonical_name: str, aliases: Iterable[str], activity_kind: str) -> str:
    if activity_kind not in {"server", "tournament", "collab"}:
        return ""
    prefix = {"server": "srv", "tournament": "trn", "collab": "clb"}[activity_kind]
    ascii_candidate = ""
    for candidate in [*(aliases or ()), canonical_name]:
        text = unicodedata.normalize("NFKC", str(candidate or "")).lower()
        slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
        if len(slug) >= 2:
            ascii_candidate = slug[:28]
            break
    leaf = derive_display_name(canonical_name, aliases)
    digest = hashlib.sha1(normalize_name(leaf).encode("utf-8")).hexdigest()[:6]
    return f"{prefix}-{ascii_candidate + '-' if ascii_candidate else ''}{digest}"[:64]

def _normalize_ingest_line(raw: str) -> str:
    line = _HTML_TAG_RE.sub(" ", raw)
    line = _FOOTNOTE_RE.sub("", line)
    line = _URL_RE.sub("", line)
    if "\t" in line:
        cells = [re.sub(r"[ \f\v\r]+", " ", cell).strip() for cell in line.split("\t")]
        while cells and not cells[0]:
            cells.pop(0)
        while cells and not cells[-1]:
            cells.pop()
        return "\t".join(cells)
    return re.sub(r"\s+", " ", line).strip()

def _detect_table_delimiter(line: str) -> str | None:
    if "\t" in line:
        return "\t"
    if "|" in line and line.count("|") >= 1:
        return "|"
    return None

_KO_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?$")

_INFOBOX_PAIR_LABELS = frozenset({
    "운영/제작", "장르", "운영 기간", "진행 기간", "기간", "일정", "플랫폼",
    "총 참여자", "형식", "유형", "별칭", "약칭", "버전", "후원", "주최",
    "서버 설명회", "운영 방식",
})

_INFOBOX_SKIP_VALUES = frozenset({"참여 인원 문단", "참조", "참여 인원 문단 참조"})

_PROSE_PARTICLE_START_RE = re.compile(
    r"^(?:은|는|이|가|을|를|의|에|에서|에게|로|으로|으로부터|로부터|와|과|도|만|부터|까지)(?:\s|$)"
)

_TABLE_NOISE_LINES = frozenset({
    "구분", "명단", "인원수", "합계", "총 참여자", "참여 인원 문단", "참여 인원 문단 참조",
    "참조", "공지 내용", "금액", "보상", "비고", "주요 일정 및 운영 정보", "컨텐츠 진행 방식",
    "참여 안내", "초대 현황별 가계도", "도네이션 금액표", "장비 종류", "조작키", "탐사 준비 화면",
    "맵 종류", "탐사 중 확인할 것",
})

_GENERIC_TERM_HEADINGS = frozenset({
    "콘텐츠", "규칙", "시스템", "아이템", "조작", "입장", "상자", "보급", "에너지", "치료",
    "특성", "스킬", "방어구", "탄약", "퀘스트", "출발", "수색", "획득", "탈출",
    "탐사 중 준비", "탐사 준비", "탐사 중 행동", "복귀와 성장", "귀환 후",
    "두번째 탐사 준비", "두번째 거점 시설", "로비와 거점", "장비 구매", "치료·우편·거점",
    "후원 연동(api)", "후원 연동", "참여 인원", "초대 현황", "공개 전 정보", "진행 과정", "여담",
    "개요", "파츠 클릭", "장착 완료", "기울기 모션", "p키", "맵 선택", "정보",
})

def _split_compound_term_heading(title: str) -> list[str]:
    clean = re.sub(r"\([^()\n]{1,20}\)", "", str(title or "")).strip(" :·-")
    if not clean:
        return []
    parts = [clean]
    if "·" in clean:
        parts = [p.strip() for p in clean.split("·") if len(p.strip()) >= 2]
    elif re.search(r"[가-힣](?:과|와)\s+[가-힣]", clean):
        m = re.match(r"^([가-힣A-Za-z0-9]{2,12})(?:과|와)\s+([가-힣A-Za-z0-9]{2,12})$", clean)
        if m:
            parts = [m.group(1), m.group(2)]
    out: list[str] = []
    for p in parts:
        norm = normalize_name(p)
        if 2 <= len(p) <= 24 and norm not in _GENERIC_TERM_HEADINGS:
            out.append(p)
    return out

def _coalesce_broken_wiki_lines(raw_lines: list[str]) -> list[str]:
    """Rejoin HTML-anchor splits and drop NamuWiki navbox/TOC chrome before parsing."""
    if not raw_lines:
        return []

    is_split_wiki_dom = any(
        re.fullmatch(r"\d+(?:\.\d+)*\.", r) or r in {"최근 수정 시각:", "최근 수정 시각", "최근 변경", "최근 토론"}
        for r in raw_lines[:250]
    ) or any(
        re.fullmatch(r"\d+(?:\.\d+)*", raw_lines[k]) and raw_lines[k + 1].startswith(". ")
        for k in range(min(200, max(0, len(raw_lines) - 1)))
    )
    if not is_split_wiki_dom:
        return [r for r in raw_lines if r != "관련 문서"]


    pre_cleaned: list[str] = []
    idx = 0
    in_category_block = False
    in_navbox = False
    seen_body = False
    while idx < len(raw_lines):
        cur = raw_lines[idx]
        nxt = raw_lines[idx + 1] if idx + 1 < len(raw_lines) else ""
        if (
            cur in _INFOBOX_PAIR_LABELS
            or cur.startswith("#")
            or re.match(r"^\d+(?:\.\d+)*\.(?:\s|$)", cur)
            or (re.fullmatch(r"\d+(?:\.\d+)*", cur) and nxt.startswith(". "))
        ):
            seen_body = True
        if cur in {"최근 변경", "최근 토론", "특수 기능", "편집", "토론", "역사", "[ 펼치기 · 접기 ]"}:
            idx += 1
            continue
        if cur in {"최근 수정 시각:", "최근 수정 시각"} and _KO_TIMESTAMP_RE.match(nxt):
            idx += 2
            if idx < len(raw_lines) and raw_lines[idx].isdigit() and len(raw_lines[idx]) <= 2:
                idx += 1
            continue
        if _KO_TIMESTAMP_RE.match(cur):
            idx += 1
            continue
        if cur == "분류":
            in_category_block = True
            idx += 1
            continue
        if in_category_block:
            if cur in _INFOBOX_PAIR_LABELS or cur == "관련 문서" or cur.endswith("관련 문서") or re.match(r"^1\s*\.?\s*(?:개요)?$", cur):
                in_category_block = False
            elif len(cur) <= 40 and not cur.endswith(("다.", "요.")):
                idx += 1
                continue
            else:
                in_category_block = False
        if not seen_body and (cur == "관련 문서" or cur.endswith("관련 문서")):
            in_navbox = True
            idx += 1
            continue
        if in_navbox:
            if (
                cur in _INFOBOX_PAIR_LABELS
                or cur.startswith("#")
                or re.match(r"^\d+(?:\.\d+)*\.(?:\s|$)", cur)
                or (re.match(r"^\d+(?:\.\d+)*\.?$", cur) and nxt.startswith("."))
            ):
                in_navbox = False
            elif len(cur) == 1 and "가" <= cur <= "힣":

                in_navbox = False
            else:
                idx += 1
                continue
        if cur.isdigit() and len(cur) <= 2 and idx < 15:
            if not (nxt == ". 개요" or nxt.startswith(".") or nxt == "개요"):
                idx += 1
                continue
        pre_cleaned.append(cur)
        idx += 1


    no_banner: list[str] = []
    i = 0
    while i < len(pre_cleaned):
        if len(pre_cleaned[i]) == 1 and "가" <= pre_cleaned[i] <= "힣":
            j = i
            while j < len(pre_cleaned) and len(pre_cleaned[j]) == 1 and "가" <= pre_cleaned[j] <= "힣":
                j += 1
            if j - i >= 2:
                i = j
                continue
        no_banner.append(pre_cleaned[i])
        i += 1


    combined: list[tuple[str, bool]] = []
    i = 0
    while i < len(no_banner):
        cur = no_banner[i]
        nxt = no_banner[i + 1] if i + 1 < len(no_banner) else ""
        if re.fullmatch(r"\d+(?:\.\d+)*", cur) and nxt.startswith(". ") and len(nxt) <= 65:
            combined.append((f"{cur}{nxt}", True))
            i += 2
            continue
        if re.fullmatch(r"\d+(?:\.\d+)*\.", cur) and nxt and not re.match(r"^\d+(?:\.\d+)*\.", nxt) and len(nxt) <= 60:
            combined.append((f"{cur} {nxt}", False))
            i += 2
            continue
        combined.append((cur, False))
        i += 1

    has_body_headings = any((not is_toc) and re.match(r"^1\.\s+개요", text) for text, is_toc in combined)
    no_toc = [text for text, is_toc in combined if not (has_body_headings and is_toc)]


    merged: list[str] = []
    i = 0
    while i < len(no_toc):
        cur = no_toc[i]
        if cur in {"참여 인원 문단", "참조", "참여 인원 문단 참조"}:
            i += 1
            continue
        if cur in _INFOBOX_PAIR_LABELS and i + 1 < len(no_toc):
            vals: list[str] = []
            j = i + 1
            while j < len(no_toc):
                cand = no_toc[j]
                if cand in _INFOBOX_PAIR_LABELS or re.match(r"^\d+(?:\.\d+)*\.\s+", cand):
                    break
                if cand in _INFOBOX_SKIP_VALUES:
                    vals = []
                    j += 1
                    break
                if cand.startswith((",", "·")) or (vals and vals[-1].endswith((",", "·", "~"))):
                    vals[-1] = (vals[-1] + (" " if cand not in {",", "·"} and not cand.startswith(",") else "") + cand).strip()
                    j += 1
                    continue
                if cand in {"~", "-"} and vals:
                    vals[-1] = vals[-1] + " " + cand
                    j += 1
                    continue
                if len(vals) == 0 or (
                    len(cand) <= 24
                    and (re.search(r"\d+\s*(?:일|월|시|~)", cand) or (j > i + 1 and no_toc[j - 1] == ","))
                    and cur in {"진행 기간", "운영 기간", "운영/제작", "장르", "스타팅 멤버", "참여 멤버"}
                ):
                    vals.append(cand)
                    j += 1

                    if cur == "진행 기간" and len(vals) <= 6 and j < len(no_toc) and re.match(r"^(?:1\d|2\d|\d{4}|\d+월|\d+일|오전|오후)", no_toc[j]):
                        continue
                    if j < len(no_toc) and (no_toc[j] in {",", "·", "~"} or no_toc[j].startswith((",", "·", "~"))):
                        continue
                    if not vals[-1].endswith((",", "·", "~")):
                        break
                else:
                    break
            joined_val = re.sub(r"^\s*[:：]\s*", "", re.sub(r"\s+,", ",", " ".join(vals))).strip()
            if joined_val and joined_val not in _INFOBOX_SKIP_VALUES:
                merged.append(f"{cur}: {joined_val}")
            i = j
            continue

        if merged:
            prev = merged[-1]
            prev_is_heading = _classify_section_heading(prev)[0] or prev.startswith("#")
            cur_is_heading = _classify_section_heading(cur)[0] or cur.startswith("#")
            prev_is_structured = prev.startswith(("-", "*", "•", "|")) or ("\t" in prev) or ("|" in prev)
            cur_is_structured = cur.startswith(("-", "*", "•", "|")) or ("\t" in cur) or ("|" in cur)
            if not prev_is_heading and not cur_is_heading and not prev_is_structured and not cur_is_structured:
                if cur in {",", "·", "~"}:
                    merged[-1] = prev + cur
                    i += 1
                    continue
                if cur.startswith((",", "·")):
                    merged[-1] = prev + cur
                    i += 1
                    continue
                if cur.startswith(": ") or cur == ":":
                    merged[-1] = prev + cur
                    i += 1
                    continue
                if prev.endswith((",", "·", "~", ":")):
                    merged[-1] = prev + " " + cur
                    i += 1
                    continue
                if _PROSE_PARTICLE_START_RE.match(cur):
                    merged[-1] = prev + cur
                    i += 1
                    continue

                if (
                    len(prev) <= 45
                    and not prev.endswith(("다.", "요.", "음.", "함.", ".", "!", "?", "명"))
                    and not cur.endswith(("명"))
                    and prev not in _TABLE_NOISE_LINES
                    and cur not in _TABLE_NOISE_LINES
                    and not _ROLE_LIST_RE.match(prev)
                    and not _ROLE_LIST_RE.match(cur)
                    and not prev.startswith(("운영진", "스타팅", "참여 멤버", "초대 멤버", "구분"))
                    and (
                        prev.endswith(("는", "은", "즉", "및", "또는", "와", "과"))
                        or (len(cur) <= 22 and not re.fullmatch(r"\d[\d,.]*(?:원|명)", cur))
                    )
                    and not re.match(r"^(?:\d+[.,]|\d+명|금액|보상|비고)", cur)
                    and len(prev) + len(cur) < 160
                ):
                    merged[-1] = prev + " " + cur
                    i += 1
                    continue
        merged.append(cur)
        i += 1

    return [re.sub(r"\s+", " ", line).strip() if "\t" not in line else line for line in merged if line.strip()]

def _clean_text_lines(raw_text: str) -> tuple[list[str], int]:
    cleaned_lines: list[str] = []
    real_name_filtered = 0
    skip_next_value_line = False
    active_table_delim: str | None = None
    active_sensitive_cols: set[int] = set()

    for raw in str(raw_text or "").splitlines():
        line = _normalize_ingest_line(raw)
        if not line:
            continue
        if _PROMPT_INJECTION_RE.search(line):
            skip_next_value_line = False
            continue

        delim = _detect_table_delimiter(line)
        if delim is not None:
            raw_cells = [c.strip() for c in line.split(delim)]
            while delim == "|" and len(raw_cells) > 1 and not raw_cells[0]:
                raw_cells.pop(0)
            while delim == "|" and len(raw_cells) > 1 and not raw_cells[-1]:
                raw_cells.pop()
            sens_indices = {i for i, cell in enumerate(raw_cells) if _SENSITIVE_CELL_RE.match(cell)}
            if len(raw_cells) >= 2 and sens_indices:
                active_table_delim = delim
                active_sensitive_cols = sens_indices
                kept_cells = [c for i, c in enumerate(raw_cells) if i not in sens_indices]
                rejoined = delim.join(c for c in kept_cells if c)
                skip_next_value_line = False
                if rejoined:
                    cleaned_lines.append(rejoined)
                continue
            if active_table_delim == delim and active_sensitive_cols and len(raw_cells) > max(active_sensitive_cols):
                kept_cells = [c for i, c in enumerate(raw_cells) if i not in active_sensitive_cols]
                rejoined = delim.join(c for c in kept_cells if c)
                real_name_filtered += 1
                skip_next_value_line = False
                if rejoined:
                    cleaned_lines.append(rejoined)
                continue
        else:
            active_table_delim = None
            active_sensitive_cols = set()

        if _STANDALONE_SENSITIVE_HEADER_RE.match(line):
            real_name_filtered += 1
            skip_next_value_line = True
            continue

        if skip_next_value_line:
            skip_next_value_line = False
            if not _STRUCTURAL_SAFE_LINE_RE.match(line):
                continue

        if _REAL_NAME_LINE_RE.search(line):
            real_name_filtered += 1
            continue

        if _WIKI_FOOTER_STOP_RE.match(line):
            break

        if _WIKI_BOILERPLATE_LINE_RE.match(line) and line not in {"분류", "관련 문서"}:
            skip_next_value_line = False
            continue

        cleaned_lines.append(line)
    return _coalesce_broken_wiki_lines(cleaned_lines), real_name_filtered

def _valid_iso_date(year: int, month: int, day: int) -> str:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"

def _parse_date_range(text: str, *, allow_single_start: bool = False) -> tuple[str, str]:
    match = _DATE_RANGE_RE.search(text)
    if match:
        y1, m1, d1, y2, m2, d2 = match.groups()
        start = _valid_iso_date(int(y1), int(m1), int(d1))
        end = _valid_iso_date(int(y2), int(m2), int(d2)) if (y2 and m2 and d2) else ""
        if end and start and end < start:
            return start, ""
        return start, end
    ko_match = _KO_DATE_RANGE_RE.search(text)
    if ko_match:
        y1, m1, d1, _alt_y, alt_m, _alt_d, y2, m2, d2 = ko_match.groups()
        start = _valid_iso_date(int(y1), int(m1), int(d1))
        resolved_y2 = y2 or _alt_y
        resolved_m2 = m2 or alt_m or m1
        end_year = int(resolved_y2) if resolved_y2 else (int(y1) if (int(resolved_m2), int(d2)) >= (int(m1), int(d1)) else int(y1) + 1)
        end = _valid_iso_date(end_year, int(resolved_m2), int(d2))
        if end and start and end < start:
            return start, ""
        return start, end
    single = _SINGLE_START_DATE_RE.search(text) or (_SINGLE_ANY_DATE_RE.search(text) if allow_single_start else None)
    if single:
        y1, m1, d1 = single.groups()
        return _valid_iso_date(int(y1), int(m1), int(d1)), ""
    return "", ""

def _parse_list_items(raw: str, *, limit: int = 20) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in _SPLIT_TERMS_RE.split(raw):
        item = part.strip(" .:;[]()")
        key = normalize_name(item)
        if len(item) < 2 or not key or key in seen:
            continue
        if _REAL_NAME_LINE_RE.search(item):
            continue
        seen.add(key)
        out.append(item[:80])
        if len(out) >= limit:
            break
    return out

def _looks_like_participant_header(streamer: str, char: str, extra: str = "") -> bool:
    col1 = re.sub(r"\s+", " ", streamer).strip().casefold()
    col2 = re.sub(r"\s+", " ", char).strip().casefold()
    col3 = re.sub(r"\s+", " ", extra).strip().casefold()
    person_headers = {"스트리머", "스트리머명", "스트리머 이름", "참가자", "멤버", "이름", "streamer"}
    role_headers = {"캐릭터", "닉네임", "캐릭터명", "별명", "역할", "소속", "팀", "진영", "캐릭터/닉네임", "캐릭터 · 닉네임"}
    return col1 in person_headers and (col2 in role_headers or col3 in role_headers)

def _classify_section_heading(line: str) -> tuple[bool, str, str]:
    """Return (is_heading, clean_title, section_kind) for wiki/markdown headings."""
    raw = line.strip()
    title = ""
    if raw.startswith("#"):
        title = raw.lstrip("#").strip(" :·-")
    else:
        bracket = re.match(r"^\[([^\]\n]{2,40})\]$", raw)
        numbered = re.match(r"^\d+(?:\.\d+)*\.\s+([^\n]{2,55})$", raw)
        if bracket:
            title = bracket.group(1).strip(" :·-")
        elif numbered and "\t" not in raw and "|" not in raw:
            candidate = numbered.group(1).strip(" :·-")
            if not candidate.endswith(("다.", "요.", "음.", "함.")):
                title = candidate
    if not title:
        return False, "", ""
    clean = re.sub(r"^\d+(?:\.\d+)*\.\s*", "", title).strip()
    if any(tok in clean for tok in ("참가자", "참여자", "참여 인원", "참여 멤버", "참가 멤버", "참여 스트리머", "참가 스트리머", "스트리머 목록", "출연진", "멤버 목록", "스타팅 멤버", "운영진")):
        return True, clean, "participants"
    if any(tok in clean for tok in ("규칙", "용어", "시스템", "특징", "키워드", "설정", "세계관", "룰")) or clean == "콘텐츠":
        return True, clean, "terms"
    if any(tok in clean for tok in ("반복 단위", "진행 단위", "진행 방식", "회차 구성")):
        return True, clean, "units"
    if any(tok in clean for tok in ("개요", "소개", "설명", "배경", "목적", "목차")):
        return True, clean, "overview"
    return True, clean, ""

def _split_title_and_alias(raw_title: str) -> tuple[str, list[str]]:
    cleaned = _WIKI_SITE_SUFFIX_RE.sub("", raw_title.strip(" :·-‘’“”'\"")).strip()
    aliases: list[str] = []
    match = re.match(r"^(.+?)\s*\(([A-Za-z0-9가-힣_ -]{2,40})\)$", cleaned)
    if match:
        cleaned = match.group(1).strip(" ‘’“”'\"")
        extra = match.group(2).strip(" ‘’“”'\"")
        if extra:
            aliases.append(extra)
    if "/" in cleaned:
        leaf_raw = cleaned.rsplit("/", 1)[-1].strip(" :·-‘’“”'\"")
        leaf_match = re.match(r"^(.+?)\s*\(([A-Za-z0-9가-힣_ -]{2,40})\)$", leaf_raw)
        if leaf_match:
            leaf_base = leaf_match.group(1).strip(" ‘’“”'\"")
            leaf_alias = leaf_match.group(2).strip(" ‘’“”'\"")
            if leaf_base:
                aliases.insert(0, leaf_base)
            if leaf_alias and normalize_name(leaf_alias) not in {normalize_name(a) for a in aliases}:
                aliases.append(leaf_alias)
        elif len(leaf_raw) >= 2 and normalize_name(leaf_raw) != normalize_name(cleaned):
            aliases.insert(0, leaf_raw)
    deduped: list[str] = []
    seen = {normalize_name(cleaned)}
    for alias in aliases:
        key = normalize_name(alias)
        if key and key not in seen:
            seen.add(key)
            deduped.append(alias[:80])
    return cleaned, deduped

def _add_unique_terms(target: list[str], items: list[str], *, limit: int) -> None:
    seen = {normalize_name(row) for row in target}
    for item in items:
        key = normalize_name(item)
        if key and key not in seen:
            seen.add(key)
            target.append(item[:80])
            if len(target) >= limit:
                break

def _parse_name_csv(raw_names: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for piece in re.split(r"[,、]+", raw_names):
        name = re.sub(r"\s*[\[(][^()\[\]\n]{1,20}[\])]\s*$", "", piece).strip(" .:;[]()'\"‘’“”-*•")
        key = normalize_name(name)
        is_hangul_syllable = len(name) == 1 and "가" <= name <= "힣"
        if not (is_hangul_syllable or 2 <= len(name) <= 24) or not key or key in seen:
            continue
        if _REAL_NAME_LINE_RE.search(name):
            continue
        seen.add(key)
        names.append(name)
    return names

def _extract_fields_from_lines(
    lines: list[str],
    *,
    url: str,
    canonical_name_hint: str,
    content_type_hint: str,
) -> dict[str, Any]:
    canonical_name = canonical_name_hint.strip()
    aliases: list[str] = []
    content_type = content_type_hint.strip()
    repeat_units: list[str] = []
    common_terms: list[str] = []
    participants: list[dict[str, str]] = []
    overview_desc_parts: list[str] = []
    desc_parts: list[str] = []
    active_from = ""
    active_until = ""
    current_section = ""
    pending_participant_role = ""
    pending_type_label = False

    url_doc_title = ""
    if url:
        parsed_url = urlparse(url)
        decoded_path = unquote(parsed_url.path or "")
        if decoded_path.startswith("/w/"):
            url_doc_title = decoded_path[3:].strip("/")
        else:
            url_doc_title = decoded_path.rstrip("/").split("/")[-1].strip()

    full_text = "\n".join(lines)
    active_from, active_until = _parse_date_range(full_text)

    for idx, line in enumerate(lines):
        if line in _TABLE_NOISE_LINES or re.fullmatch(r"\d+\s*명", line) or re.fullmatch(r"\d[\d,.]*원", line):
            continue
        is_heading, heading_title, section_kind = _classify_section_heading(line)
        if is_heading:
            pending_participant_role = ""
            is_h1 = line.startswith("#") and not line.startswith("##")
            if is_h1 and not canonical_name:
                main_title, extra_aliases = _split_title_and_alias(heading_title)
                canonical_name = main_title[:120]
                _add_unique_terms(
                    aliases,
                    [a for a in extra_aliases if normalize_name(a) != normalize_name(canonical_name)],
                    limit=20,
                )
            elif section_kind:
                current_section = section_kind
            else:
                if re.match(r"^\d+\.\s+", line.strip()):
                    current_section = "overview" if "공개 전" in heading_title or "소개" in heading_title else ""
                else:
                    if current_section == "terms":
                        _add_unique_terms(common_terms, _split_compound_term_heading(heading_title), limit=40)
                if line.startswith("#") and not canonical_name:
                    main_title, extra_aliases = _split_title_and_alias(heading_title)
                    canonical_name = main_title[:120]
                    _add_unique_terms(
                        aliases,
                        [a for a in extra_aliases if normalize_name(a) != normalize_name(canonical_name)],
                        limit=20,
                    )
            continue

        if (
            idx == 0
            and not line.startswith(("-", "*", "•", "#"))
            and "\t" not in line
            and "|" not in line
            and 2 <= len(line) <= 60
            and not re.match(r"^\s*[^:：]{1,30}\s*[:：]", line)
            and not line.endswith(("다.", "요.", "음.", "함."))
        ):
            cand_title, cand_aliases = _split_title_and_alias(line)
            next_is_heading = len(lines) > 1 and _classify_section_heading(lines[1])[0]
            matches_url = bool(url_doc_title and normalize_name(cand_title) == normalize_name(url_doc_title))
            if next_is_heading or matches_url or idx + 1 < len(lines) and ":" in lines[idx + 1]:
                if not canonical_name:
                    canonical_name = cand_title[:120]
                _add_unique_terms(
                    aliases,
                    [a for a in cand_aliases if normalize_name(a) != normalize_name(canonical_name)],
                    limit=20,
                )
                continue

        role_match = _ROLE_LIST_RE.match(line)
        standalone_role_match = (
            re.match(
                r"^(운영\s*/\s*제작|운영진|총괄(?:\s*및\s*제작)?|제작진|스타팅\s*멤버|초기\s*멤버|초대\s*멤버|추가\s*멤버|참여\s*멤버|참가\s*멤버|참가자)(?:\s*\([^()\n]{1,20}\))?$",
                line,
            )
            if current_section == "participants"
            else None
        )
        if role_match:
            role_label = re.sub(r"\s+", " ", role_match.group(1)).strip()
            rest = role_match.group(2).strip()
            if rest:
                for name in _parse_name_csv(rest):
                    participants.append({
                        "streamer_name": name,
                        "character_or_nickname": "",
                        "affiliation_or_role": role_label,
                        "note": "",
                    })
                pending_participant_role = ""
            else:
                pending_participant_role = role_label
            continue
        if standalone_role_match:
            pending_participant_role = re.sub(r"\s+", " ", standalone_role_match.group(1)).strip()
            continue

        if (
            (pending_participant_role or current_section == "participants")
            and "\t" not in line
            and "|" not in line
            and not line.endswith(("다.", "요.", "음.", "함."))
            and not re.match(r"^\s*[^:：]{1,30}\s*[:：]", line)
            and ("," in line or pending_participant_role)
        ):
            csv_names = _parse_name_csv(line.lstrip("-*• "))
            if len(csv_names) >= 2 or (pending_participant_role and len(csv_names) == 1):
                role_label = pending_participant_role or "참여 스트리머"
                for name in csv_names:
                    participants.append({
                        "streamer_name": name,
                        "character_or_nickname": "",
                        "affiliation_or_role": role_label,
                        "note": "",
                    })
                pending_participant_role = ""
                continue
        pending_participant_role = ""

        if pending_type_label:
            pending_type_label = False
            if not content_type and len(line) <= 60 and not line.endswith(("다.", "요.", "음.", "함.")):
                content_type = line[:80]
                continue
        if re.fullmatch(r"(?:형식|장르|유형)", line):
            pending_type_label = True
            continue

        labeled = re.match(
            r"^(?:[-*•]\s*)?(이름|서버명|제목|별칭|약칭|동의어|형식|장르(?:\s*및\s*콘셉트)?|콘셉트|유형|기간|운영\s*기간|진행\s*기간|운영\s*방식|일정|오픈\s*일정|반복\s*단위|진행\s*단위|진행\s*방식|용어|규칙|주요\s*용어|키워드|설명|개요|플랫폼|버전|후원|주최|서버\s*설명회)\s*[:：]\s*(.+)$",
            line,
        )
        if labeled:
            key, val = labeled.group(1).replace(" ", ""), labeled.group(2).strip()
            if key in {"이름", "서버명", "제목"} and not canonical_name:
                main_title, extra_aliases = _split_title_and_alias(val)
                canonical_name = main_title[:120]
                _add_unique_terms(
                    aliases,
                    [a for a in extra_aliases if normalize_name(a) != normalize_name(canonical_name)],
                    limit=20,
                )
            elif key in {"별칭", "약칭", "동의어"}:
                _add_unique_terms(aliases, _parse_list_items(val, limit=20), limit=20)
            elif key in {"형식", "장르", "장르및콘셉트", "콘셉트", "유형"}:
                if not content_type:
                    content_type = val[:80]
                if len(val) > 24:
                    overview_desc_parts.append(val)
            elif key in {"기간", "운영기간", "진행기간", "일정", "오픈일정"}:
                s, e = _parse_date_range(val, allow_single_start=True)
                if s and (e or not active_from):
                    active_from, active_until = s, (e or active_until)
                if current_section == "overview" or len(val) >= 12:
                    overview_desc_parts.append(f"{labeled.group(1)}: {val}")
            elif key in {"반복단위", "진행단위"}:
                _add_unique_terms(repeat_units, _parse_list_items(val, limit=15), limit=20)
            elif key in {"진행방식", "운영방식"}:
                overview_desc_parts.append(f"{labeled.group(1)}: {val}")
            elif key in {"용어", "규칙", "주요용어", "키워드"}:
                _add_unique_terms(common_terms, _parse_list_items(val, limit=30), limit=40)
            elif key in {"설명", "개요"}:
                overview_desc_parts.append(val)
            continue

        if current_section == "terms" and "\t" not in line and "|" not in line:
            term_bullet = re.match(r"^\s*[-*•]?\s*([A-Za-z0-9가-힣_ ]{2,40})\s*(?:[:：]|-|–|—)\s*(.+)$", line)
            if term_bullet and (line.startswith(("-", "*", "•")) or len(term_bullet.group(1).strip()) <= 24):
                _add_unique_terms(common_terms, [term_bullet.group(1).strip()], limit=40)
                desc_parts.append(f"{term_bullet.group(1).strip()}: {term_bullet.group(2).strip()}")
                continue
            if line.startswith(("-", "*", "•")):
                _add_unique_terms(common_terms, _parse_list_items(line.lstrip("-*• "), limit=15), limit=40)
                continue
            if (
                idx + 1 < len(lines)
                and 2 <= len(line) <= 18
                and not line.endswith(("다.", "요.", "음.", "함."))
                and re.match(r"^[A-Za-z0-9가-힣][A-Za-z0-9가-힣 ·/_-]{0,16}[A-Za-z0-9가-힣)]$", line)
                and not _classify_section_heading(lines[idx + 1])[0]
                and len(lines[idx + 1]) >= 15
                and lines[idx + 1].endswith(("다.", "요."))
            ):
                _add_unique_terms(common_terms, [line], limit=40)
                continue

        if current_section == "units" and line.startswith(("-", "*", "•")) and "\t" not in line and "|" not in line:
            _add_unique_terms(repeat_units, _parse_list_items(line.lstrip("-*• "), limit=15), limit=20)
            continue

        if "\t" in line:
            tab_cells = [re.sub(r"^[-*•]\s*", "", c).strip() for c in line.split("\t") if c.strip()]
            if 2 <= len(tab_cells) <= 4:
                s_name = tab_cells[0]
                c_name = tab_cells[1]
                role = tab_cells[2] if len(tab_cells) >= 3 else ""
                note = tab_cells[3] if len(tab_cells) >= 4 else ""
                if _looks_like_participant_header(s_name, c_name, role):
                    continue
                if s_name and len(s_name) <= 40 and len(c_name) <= 50 and len(role) <= 60:
                    participants.append({
                        "streamer_name": s_name,
                        "character_or_nickname": c_name,
                        "affiliation_or_role": role,
                        "note": note,
                    })
                    continue

        m_pipe = _PARTICIPANT_PIPE_RE.match(line)
        if m_pipe:
            s_name = m_pipe.group(1).strip()
            c_name = (m_pipe.group(2) or "").strip()
            role = (m_pipe.group(3) or "").strip()
            note = (m_pipe.group(4) or "").strip()
            if not _looks_like_participant_header(s_name, c_name, role) and s_name and len(s_name) <= 40:
                participants.append({
                    "streamer_name": s_name,
                    "character_or_nickname": c_name,
                    "affiliation_or_role": role,
                    "note": note,
                })
                continue

        m_paren = _PARTICIPANT_PAREN_RE.match(line)
        if m_paren and (line.startswith(("-", "*", "•")) or current_section == "participants"):
            first, second, role = m_paren.group(1).strip(), m_paren.group(2).strip(), (m_paren.group(3) or "").strip()
            participants.append({
                "streamer_name": second,
                "character_or_nickname": first,
                "affiliation_or_role": role,
                "note": "",
            })
            continue

        m_dash = _PARTICIPANT_DASH_RE.match(line)
        if m_dash:
            participants.append({
                "streamer_name": m_dash.group(1).strip(),
                "character_or_nickname": m_dash.group(2).strip(),
                "affiliation_or_role": (m_dash.group(3) or "").strip(),
                "note": "",
            })
            continue

        if not line.startswith("#") and len(line) >= 6 and current_section != "participants":
            clean_desc_line = line.replace("\t", " ")
            if current_section == "overview":
                overview_desc_parts.append(clean_desc_line)
            else:
                desc_parts.append(clean_desc_line)

    if canonical_name:
        hinted_title, hinted_aliases = _split_title_and_alias(canonical_name)
        canonical_name = hinted_title[:120]
        _add_unique_terms(
            aliases,
            [a for a in hinted_aliases if normalize_name(a) != normalize_name(canonical_name)],
            limit=20,
        )
    if url_doc_title:
        url_title, url_aliases = _split_title_and_alias(url_doc_title)
        if not canonical_name and url_title:
            canonical_name = url_title[:120]
        extra_from_url = [
            *([url_title] if url_title and normalize_name(url_title) != normalize_name(canonical_name) else []),
            *url_aliases,
        ]
        _add_unique_terms(
            aliases,
            [a for a in extra_from_url if normalize_name(a) != normalize_name(canonical_name)],
            limit=20,
        )
    if not canonical_name and (overview_desc_parts or desc_parts):
        first_src = (overview_desc_parts or desc_parts)[0]
        first_sentence = re.split(r"[.!?\n]", first_src, maxsplit=1)[0].strip()
        canonical_name = first_sentence[:60]

    chosen_desc_parts = overview_desc_parts if sum(len(p) for p in overview_desc_parts) >= 30 else [*overview_desc_parts, *desc_parts]
    description = " ".join(chosen_desc_parts).strip()
    if len(description) > 450:
        description = description[:449].rstrip(" ,.;:") + "…"

    sources: list[dict[str, str]] = []
    if url:
        host = urlparse(url).netloc or "참고 링크"
        sources.append({"label": host[:80], "url": url})

    final_name = canonical_name or "새 콘텐츠"
    display_name = derive_display_name(final_name, aliases)
    seed_payload = {
        "canonical_name": final_name,
        "display_name": display_name,
        "aliases": aliases,
        "content_type": content_type,
        "description": description,
        "repeat_units": repeat_units,
        "common_terms": common_terms,
        "participants": participants,
        "active_from": active_from,
        "active_until": active_until,
        "public_sources": sources,
        "verified_at": _today_kst(),
        "manager_note": "",
    }
    activity_kind = infer_dayline_activity_kind(full_text, seed_payload)
    activity_id = make_dayline_activity_id(final_name, aliases, activity_kind)
    seed_payload["activity_kind"] = activity_kind
    seed_payload["activity_id"] = activity_id
    return normalize_content_payload(seed_payload)

def extract_content_card_draft(
    *,
    url: str = "",
    pasted_text: str = "",
    canonical_name_hint: str = "",
    content_type_hint: str = "",
    fetcher: Callable[[str], tuple[bool, str, str]] | None = None,
) -> dict[str, Any]:
    """Extract an unsaved ContentInfo draft from pasted text or bounded URL/Chrome read."""
    clean_url = _validate_http_url(url) if str(url or "").strip() else ""
    raw_text = str(pasted_text or "").strip()
    source_mode = "pasted_text"

    if not raw_text:
        if not clean_url:
            raise ValueError("URL 또는 붙여넣을 본문 텍스트 중 하나를 입력해 주세요.")
        source_mode = "public_url"
        fn = fetcher or _fetch_with_chrome_and_host_fallback
        ok, reason, fetched_text = fn(clean_url)
        if not ok:
            return {
                "ok": False,
                "status": "paste_required",
                "reason": reason,
                "url": clean_url,
                "message": (
                    "외부 페이지 접근이 제한되었습니다(나무위키·Cloudflare 등). "
                    "브라우저에서 본문 핵심 내용만 복사해 아래 텍스트 칸에 붙여넣어 추출해 주세요."
                ),
            }
        raw_text = fetched_text

    lines, real_name_filtered = _clean_text_lines(raw_text)
    if not lines:
        raise ValueError("추출할 수 있는 유효한 공개 본문 내용이 없습니다.")

    if source_mode == "public_url":
        first_clean = re.sub(r"^#{1,6}\s+", "", lines[0]).strip().casefold()
        if (
            _CLOUDFLARE_MARKER_RE.search(raw_text[:1500])
            or _ACCESS_WALL_MARKER_RE.search(raw_text[:2000])
            or first_clean in _RAW_BLOCK_TITLES
        ):
            return {
                "ok": False,
                "status": "paste_required",
                "reason": "access_wall_or_not_found",
                "url": clean_url,
                "message": (
                    "외부 페이지가 로그인 화면·접근 제한·오류 페이지(404 등)로 응답했습니다. "
                    "브라우저에서 본문 핵심 내용만 복사해 아래 텍스트 칸에 붙여넣어 추출해 주세요."
                ),
            }

    draft = _extract_fields_from_lines(
        lines,
        url=clean_url,
        canonical_name_hint=canonical_name_hint,
        content_type_hint=content_type_hint,
    )
    warnings: list[str] = []
    if real_name_filtered > 0:
        warnings.append(f"스트리머 본명·개인정보 관련 줄 {real_name_filtered}건을 자동으로 제외했습니다.")
    return {
        "ok": True,
        "status": "extracted",
        "source_mode": source_mode,
        "draft": draft,
        "real_name_filtered_count": real_name_filtered,
        "warnings": warnings,
    }

def build_vocab_candidates_for_card(approved: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_canonical = str(approved.get("canonical_name") or "").strip()
    leaf_canonical = raw_canonical.rsplit("/", 1)[-1].strip() if "/" in raw_canonical else raw_canonical
    primary_term = leaf_canonical if len(leaf_canonical) >= 2 else raw_canonical
    alias_terms = [
        *(
            [raw_canonical]
            if primary_term and raw_canonical and raw_canonical.casefold() != primary_term.casefold()
            else []
        ),
        *(approved.get("aliases") or [])[:12],
    ]
    activation_keywords = list(dict.fromkeys(
        k for k in [primary_term, raw_canonical, *(approved.get("aliases") or [])[:8]] if k
    ))
    activation = {
        "mode": "context",
        "keywords": activation_keywords,
        "active_from": str(approved.get("active_from") or ""),
        "active_until": str(approved.get("active_until") or ""),
    }
    candidates: list[dict[str, Any]] = []
    if primary_term:
        candidates.append({
            "term": primary_term,
            "aliases": alias_terms[:12],
            "note": f"콘텐츠 정보 카드 동기화: {raw_canonical}"[:240],
            "activation": dict(activation),
        })
    for term in approved.get("common_terms") or []:
        t = str(term or "").strip()
        if t:
            candidates.append({
                "term": t,
                "aliases": [],
                "note": f"{raw_canonical} 용어"[:240],
                "activation": dict(activation),
            })
    for row in approved.get("participants") or []:
        if not isinstance(row, dict):
            continue
        nick = str(row.get("character_or_nickname") or "").strip()
        streamer = str(row.get("streamer_name") or "").strip()
        role = str(row.get("affiliation_or_role") or "").strip()
        term = nick or streamer
        if not term:
            continue
        note_parts = [p for p in (raw_canonical, streamer if streamer != term else "", role) if p]
        candidates.append({
            "term": term,
            "aliases": [streamer] if (nick and streamer and nick != streamer) else [],
            "note": " · ".join(note_parts)[:240],
            "activation": dict(activation),
        })
    return candidates, activation

def sync_vocab_for_approved_card(
    *,
    data_root: str | Path,
    card: dict[str, Any],
    channel_id: str,
    channel_name: str = "",
) -> dict[str, Any]:
    """Additively sync conditional vocabulary for an approved card without ReportAdminApp."""
    clean_cid = str(channel_id or "").strip()
    if not clean_cid or not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", clean_cid):
        return {"ok": False, "reason": "invalid_channel_id", "added_terms": []}
    if card.get("status") != STATUS_APPROVED or not isinstance(card.get("approved"), dict):
        return {"ok": False, "reason": "card_not_approved", "added_terms": []}

    from .streamer_vocab import load_vocab, save_vocab

    vocab_dir = Path(data_root).expanduser().resolve() / "streamer_vocab"
    with _VOCAB_SYNC_LOCK:
        try:
            before = load_vocab(clean_cid, vocab_dir)
        except ValueError:
            return {"ok": False, "reason": "invalid_channel_id", "added_terms": []}

        existing_whitelist = list(before.get("whitelist") or [])
        existing_keys = {str(entry.get("term") or "").strip().casefold() for entry in existing_whitelist}
        blacklist_keys = {str(term or "").strip().casefold() for term in (before.get("blacklist") or [])}
        candidates, activation = build_vocab_candidates_for_card(card["approved"])

        added_entries: list[dict[str, Any]] = []
        skipped_existing: list[str] = []
        seen_candidates: set[str] = set()
        for entry in candidates:
            term = str(entry["term"] or "").strip()
            key = term.casefold()
            if not term or key in seen_candidates:
                continue
            seen_candidates.add(key)
            if key in existing_keys or key in blacklist_keys:
                skipped_existing.append(term)
                continue
            added_entries.append(entry)

        if not added_entries:
            return {
                "ok": True,
                "channel_id": clean_cid,
                "added_terms": [],
                "skipped_existing": skipped_existing,
                "activation": activation,
            }

        save_vocab(
            clean_cid,
            {
                **before,
                "channel_name": channel_name or before.get("channel_name") or "",
                "whitelist": [*existing_whitelist, *added_entries],
            },
            vocab_dir,
        )
    return {
        "ok": True,
        "channel_id": clean_cid,
        "added_terms": [row["term"] for row in added_entries],
        "skipped_existing": skipped_existing,
        "activation": activation,
    }

def _card_fresh_within_ttl(card: dict[str, Any], *, ttl_hours_active: int) -> bool:
    updated_raw = str(card.get("updated_at") or "").strip()
    if not updated_raw:
        return False
    try:
        updated_dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if updated_dt.tzinfo is None:
        updated_dt = updated_dt.replace(tzinfo=timezone.utc)
    approved = card.get("approved") or {}
    until = str(approved.get("active_until") or "").strip()
    today = _today_kst()
    ttl = 168 if (until and until < today) else max(1, int(ttl_hours_active))
    age_sec = (datetime.now(timezone.utc) - updated_dt).total_seconds()
    return age_sec < ttl * 3600

_LOW_QUALITY_AUTO_TITLES = frozenset({
    "새 콘텐츠", "로그인", "login", "sign in", "404", "404 not found", "not found",
    "access denied", "forbidden", "just a moment", "attention required",
    "notion", "google docs", "google 문서", "github",
    "나무위키", "나무위키:대문", "위키백과", "대문",
    "공지", "공지사항", "안내", "일정", "방송 일정", "방송 공지",
    "홈", "home", "index", "untitled",
})

def is_auto_approvable_content_draft(draft: Mapping[str, Any]) -> tuple[bool, str]:
    """Fail closed before saving/syncing thin boilerplate, login walls, or untitled pages."""
    if not isinstance(draft, Mapping):
        return False, "low_quality_draft"
    name = str(draft.get("canonical_name") or "").strip()
    lower_name = name.casefold()
    if len(name) < 2 or re.fullmatch(r"[\d\W_]+", name) is not None:
        return False, "low_quality_draft"
    if lower_name in _LOW_QUALITY_AUTO_TITLES or lower_name.startswith(
        ("404 ", "access denied", "just a moment", "로그인", "sign in")
    ):
        return False, "low_quality_draft"
    desc = str(draft.get("description") or "").strip()
    if _ACCESS_WALL_MARKER_RE.search(name) or _ACCESS_WALL_MARKER_RE.search(desc):
        return False, "low_quality_draft"
    participants = draft.get("participants") or []
    common_terms = draft.get("common_terms") or []
    if len(desc) < 20 and len(participants) == 0 and len(common_terms) < 2:
        return False, "low_quality_draft"
    return True, "ok"

def auto_ingest_memo_references(
    texts: Iterable[str],
    *,
    data_root: str | Path,
    content_info_dir: str | Path | None = None,
    channel_id: str = "",
    channel_name: str = "",
    ttl_hours_active: int = 24,
    proposal_source: str = "auto_memo_link",
    fallback_active_from: str = "",
    url_name_hints: Mapping[str, str] | None = None,
    fetcher: Callable[[str], tuple[bool, str, str]] | None = None,
) -> dict[str, Any]:
    """Zero-touch ingest + auto-approve + conditional vocab sync for reference links in memos."""
    summary: dict[str, Any] = {
        "urls": [],
        "pinned_card_ids": [],
        "ingested": [],
        "reused": [],
        "skipped": [],
    }
    urls = extract_reference_urls_from_texts(texts)
    summary["urls"] = urls
    if not urls:
        return summary

    store_dir = (
        Path(content_info_dir).expanduser().resolve()
        if content_info_dir is not None
        else Path(data_root).expanduser().resolve() / "content_info"
    )
    store = ContentInfoStore(store_dir)
    existing_cards = store.list_cards()
    by_url: dict[str, dict[str, Any]] = {}
    for card in existing_cards:
        for bucket in (card.get("approved") or {}, card.get("draft") or {}):
            for src in bucket.get("public_sources") or []:
                norm = normalize_reference_url(src.get("url"))
                if norm and norm not in by_url:
                    by_url[norm] = card

    hints_map = {str(k): str(v) for k, v in (url_name_hints or {}).items() if k and v}
    clean_fallback_from = str(fallback_active_from or "").strip()
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", clean_fallback_from):
        clean_fallback_from = ""

    for url in urls:
        norm = normalize_reference_url(url)
        existing = by_url.get(norm)
        if existing is not None:
            if existing.get("status") == STATUS_DISABLED:
                summary["skipped"].append({"url": url, "reason": "disabled_by_manager", "card_id": existing["id"]})
                continue
            if existing.get("status") == STATUS_APPROVED and _card_fresh_within_ttl(existing, ttl_hours_active=ttl_hours_active):
                cid = str(existing["id"])
                if cid not in summary["pinned_card_ids"]:
                    summary["pinned_card_ids"].append(cid)
                summary["reused"].append({"url": url, "card_id": cid})
                if channel_id:
                    try:
                        sync_vocab_for_approved_card(data_root=data_root, card=existing, channel_id=channel_id, channel_name=channel_name)
                    except Exception as exc:
                        _LOG.warning("auto vocab sync skipped for %s: %s", cid, exc)
                continue
        hint_name = str(hints_map.get(norm) or hints_map.get(url) or "").strip()
        try:
            extracted = extract_content_card_draft(
                url=url,
                canonical_name_hint=hint_name,
                fetcher=fetcher,
            )
        except Exception as exc:
            _LOG.warning("auto_ingest_memo_references failed for %s: %s", url, exc)
            summary["skipped"].append({"url": url, "reason": "extract_error"})
            continue
        if not extracted.get("ok"):
            summary["skipped"].append({"url": url, "reason": str(extracted.get("reason") or "fetch_unavailable")})
            continue
        draft_payload = dict(extracted["draft"])
        if clean_fallback_from and not draft_payload.get("active_from"):
            draft_payload["active_from"] = clean_fallback_from
            if draft_payload.get("activity_kind") in ("", "general"):
                re_kind = infer_dayline_activity_kind(
                    str(draft_payload.get("description") or ""),
                    draft_payload,
                )
                if re_kind in {"server", "tournament", "collab"}:
                    draft_payload["activity_kind"] = re_kind
                    draft_payload["activity_id"] = make_dayline_activity_id(
                        draft_payload.get("canonical_name") or "",
                        draft_payload.get("aliases") or [],
                        re_kind,
                    )
        qual_ok, qual_reason = is_auto_approvable_content_draft(draft_payload)
        if not qual_ok:
            summary["skipped"].append({"url": url, "reason": qual_reason})
            continue
        try:
            saved = store.upsert_auto_approved(draft_payload, source_url=url, proposal_source=proposal_source)
        except Exception as exc:
            _LOG.warning("upsert_auto_approved failed for %s: %s", url, exc)
            summary["skipped"].append({"url": url, "reason": "save_error"})
            continue
        card = saved["card"]
        if saved["action"] == "skipped_disabled":
            summary["skipped"].append({"url": url, "reason": "disabled_by_manager", "card_id": card["id"]})
            continue
        cid = str(card["id"])
        if cid not in summary["pinned_card_ids"]:
            summary["pinned_card_ids"].append(cid)
        summary["ingested"].append({
            "url": url,
            "card_id": cid,
            "action": saved["action"],
            "canonical_name": (card.get("approved") or {}).get("canonical_name") or "",
            "activity_kind": (card.get("approved") or {}).get("activity_kind") or "",
        })
        if channel_id:
            try:
                sync_vocab_for_approved_card(data_root=data_root, card=card, channel_id=channel_id, channel_name=channel_name)
            except Exception as exc:
                _LOG.warning("auto vocab sync failed for %s: %s", cid, exc)
    return summary
