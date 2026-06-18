#!/usr/bin/env python3
"""hr-mcp — 给一个技术/治疗领域，产出可招聘的科研候选人清单（dossier）。

私人用、纯公开学术数据、官方 API。一条链路把"论文署名"变成"现任 XX 的真人"：

  OpenAlex(高引论文+作者+h-index+活跃度+履历)
    → ORCID(唯一身份消歧 + 现任雇主/职位/入职年)
    → Europe PMC / PubMed(通讯作者邮箱，若论文公开了)
    → NIH RePORTER(在研经费 $ 信号)
    → ClinicalTrials.gov(临床试验 PI / 竞品在职)
  另一条互补的「以人为中心」渠道（非论文）：
    ORCID expanded-search(按研究关键词/机构直接找人) → 反查 OpenAlex 补 h-index
    → 按 ORCID/姓名与论文渠道去重合并（能捞到论文不高引但产业经验深的人）

零三方依赖，只要 python3。

用法:
  python -m hr_mcp "antibody drug conjugate linker payload" \
      --from-year 2023 --min-cites 30 --seniority junior --max-papers 25 --top 20

  python -m hr_mcp "GLP-1 receptor agonist obesity" --seniority senior --json out.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from typing import Any

# ----------------------------------------------------------------------------- HTTP
_UA = "talent-sourcing/1.0 (private research)"
_MAILTO = "research@example.org"          # OpenAlex polite pool（随便填个能联系到的）
_S2_KEY = ""                              # 可选: Semantic Scholar key（留空也能跑）
_GH_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()  # 可选: GitHub token（抬高搜索限流）
_RETRY = {429, 500, 502, 503, 504}


def _req(url: str, *, headers: dict | None = None, data: bytes | None = None,
         method: str | None = None, timeout: float = 40.0) -> bytes:
    h = {"User-Agent": _UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers=h, data=data, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in _RETRY:
                time.sleep(min(2.0 * (attempt + 1), 8.0))
                continue
            if e.code == 404:
                return b""
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            time.sleep(min(2.0 * (attempt + 1), 8.0))
    if last:
        raise last
    return b""


def get_json(base: str, path: str, params: dict, headers: dict | None = None) -> dict:
    q = {k: v for k, v in params.items() if v is not None and v != ""}
    url = f"{base}{path}?" + urllib.parse.urlencode(q)
    raw = _req(url, headers=headers)
    return json.loads(raw) if raw else {}


def post_json(url: str, payload: dict) -> dict:
    raw = _req(url, headers={"Content-Type": "application/json"},
               data=json.dumps(payload).encode(), method="POST")
    return json.loads(raw) if raw else {}


# ----------------------------------------------------------------------------- name keys
_CREDENTIALS = re.compile(r",?\s*\b(M\.?D\.?|Ph\.?D\.?|MSc|MS|BSc|MBBS|MPH|FRCP|"
                          r"Prof|Dr|PharmD|DVM|Sc\.?D\.?)\b\.?", re.I)


def name_key(name: str) -> str:
    """归一到 'lastname firstinitial' 做跨源匹配（OpenAlex/RePORTER/CT 名字格式各异）。"""
    if not name:
        return ""
    n = _CREDENTIALS.sub("", name).strip()
    n = re.sub(r"[.\u2010-\u2015]", " ", n)        # 去点、各种连字符
    n = re.sub(r"\s+", " ", n).strip().lower()
    if "," in n:                                    # "chen, xing" → last=chen first=xing
        last, _, first = n.partition(",")
        last, first = last.strip(), first.strip()
    else:
        parts = n.split()
        if len(parts) < 2:
            return n
        # 中文拼音/西文都按"最后一个 token 为姓"处理；CJK 署名多为 "Xing Chen"
        first, last = " ".join(parts[:-1]), parts[-1]
    fi = first[0] if first else ""
    return f"{last} {fi}".strip()


# ----------------------------------------------------------------------------- OpenAlex
OA = "https://api.openalex.org"
_INDUSTRY = ("pfizer", "genentech", "roche", "novartis", "merck", "astrazeneca",
             "eli lilly", "lilly", "bristol", "amgen", "gilead", "sanofi", "gsk",
             "glaxosmithkline", "moderna", "abbvie", "regeneron", "bayer", "biontech",
             "boehringer", "takeda", "daiichi", "seagen", "shasqi", "tubulis",
             "dualitybio", "johnson", "janssen", "vertex", "biogen", "novo nordisk",
             "incyte", "exelixis", "blueprint", "arvinas", "kymera", "nurix",
             "therapeutics", "biosciences", "pharmaceutical", "biopharma", "inc.",
             "ltd", "gmbh", "co.")


def _short_oa(oid: str) -> str:
    return (oid or "").rstrip("/").rsplit("/", 1)[-1]


def is_industry(org: str) -> bool:
    o = (org or "").lower()
    return any(k in o for k in _INDUSTRY)


def _oa_works_once(topic: str, *, from_year: int, min_cites: int, per: int,
                   wide: bool = False) -> list[dict]:
    """单次 OpenAlex /works 查询。wide=False 用 title_and_abstract.search（精准），
    wide=True 用宽口径 search（召回大、噪声多，作降级用）。"""
    topic = topic.replace(",", " ").strip()
    if not topic:
        return []
    select = ("id,ids,doi,title,publication_year,cited_by_count,"
              "authorships,primary_topic")
    flt = (f"from_publication_date:{from_year}-01-01,"
           f"cited_by_count:>{max(min_cites - 1, 0)},type:article")
    params = {"sort": "cited_by_count:desc", "per_page": per,
              "select": select, "mailto": _MAILTO}
    if wide:
        params["search"] = topic
        params["filter"] = flt
    else:
        params["filter"] = f"title_and_abstract.search:{topic},{flt}"
    data = get_json(OA, "/works", params)
    return data.get("results") or []


def _dedup_works(works: list[dict]) -> list[dict]:
    """按 DOI（无则 OpenAlex id）去重，保序。"""
    seen: set[str] = set()
    out: list[dict] = []
    for w in works:
        key = (w.get("doi") or w.get("id") or "").lower()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(w)
    return out


def oa_search_works(query, *, from_year: int, min_cites: int, max_papers: int,
                    progress=None) -> list[dict]:
    """检索高引论文。`query` 可为单串或多语言变体列表（并发各查 → 按 DOI 去重合并）。

    若合并后命中过少，自动**逐级拓宽**：精准(title_abs) → 减词 → 退宽口径 search
    → 放宽引用阈值/年份。每个变体都走同一套拓宽链。
    """
    variants = [query] if isinstance(query, str) else list(query)
    variants = [v.strip() for v in variants if v and v.strip()]
    if not variants:
        return []
    per = min(max_papers, 100)

    def emit(m):
        if progress:
            progress(m)

    # 第 1 轮：所有变体并发精准查
    def _precise(v):
        return _oa_works_once(v, from_year=from_year, min_cites=min_cites, per=per)
    pooled: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(len(variants), 6)) as ex:
        for res in ex.map(_precise, variants):
            pooled.extend(res)
    pooled = _dedup_works(pooled)
    if len(pooled) >= max(3, max_papers // 3):
        return sorted(pooled, key=lambda w: w.get("cited_by_count", 0),
                      reverse=True)[:max_papers]

    # 命中过少 → 自动拓宽（用最长的变体作主词，最可能是英文/信息量最大）
    main = max(variants, key=len)
    words = main.split()
    widen_steps = []
    if len(words) > 3:
        widen_steps.append(("减词到前3个关键词",
                            lambda: _oa_works_once(" ".join(words[:3]),
                                from_year=from_year, min_cites=min_cites, per=per)))
    widen_steps.append(("退到宽口径 search",
                        lambda: _oa_works_once(main, from_year=from_year,
                            min_cites=min_cites, per=per, wide=True)))
    widen_steps.append(("放宽引用阈值 + 回溯年份",
                        lambda: _oa_works_once(main, from_year=max(from_year - 3, 1990),
                            min_cites=0, per=per, wide=True)))
    for label, step in widen_steps:
        if len(pooled) >= max(3, max_papers // 3):
            break
        emit(f"      命中偏少（{len(pooled)}）→ 自动拓宽：{label}…")
        try:
            pooled = _dedup_works(pooled + step())
        except Exception:
            pass
    return sorted(pooled, key=lambda w: w.get("cited_by_count", 0),
                  reverse=True)[:max_papers]



def oa_batch_authors(author_ids: list[str]) -> dict[str, dict]:
    """ids.openalex 一次最多 ~100；返回 {author_id: author_record}。"""
    enriched: dict[str, dict] = {}
    uniq = list(dict.fromkeys(author_ids))
    for i in range(0, len(uniq), 100):
        chunk = uniq[i:i + 100]
        data = get_json(OA, "/authors", {
            "filter": "ids.openalex:" + "|".join(chunk),
            "per_page": len(chunk),
            "select": "id,display_name,orcid,works_count,cited_by_count,"
                      "summary_stats,last_known_institutions,affiliations",
            "mailto": _MAILTO,
        })
        for a in data.get("results") or []:
            enriched[_short_oa(a.get("id"))] = a
        time.sleep(0.3)
    return enriched


# ----------------------------------------------------------------------------- ORCID
ORCID = "https://pub.orcid.org/v3.0"


def orcid_employments(orcid: str) -> list[dict]:
    rec = get_json(ORCID, f"/{orcid}/employments", {},
                   headers={"Accept": "application/json"})
    rows: list[dict] = []
    for g in rec.get("affiliation-group", []) or []:
        for s in g.get("summaries", []) or []:
            e = s.get("employment-summary", {}) or {}
            org = (e.get("organization") or {}).get("name")
            if not org:
                continue
            sd = e.get("start-date") or {}
            rows.append({
                "org": org,
                "role": e.get("role-title"),
                "since": ((sd.get("year") or {}).get("value")) if sd else None,
                "current": e.get("end-date") is None,
            })
    # current 优先、然后按 since 倒序
    rows.sort(key=lambda r: (not r["current"], -(int(r["since"]) if r["since"] else 0)))
    return rows


# ----------------------------------------------------------------------------- Europe PMC (emails + orcid backfill)
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def epmc_emails_for_doi(doi: str) -> dict[str, str]:
    """按 DOI 取一篇的作者 + 通讯邮箱（论文里公开的才有）。返回 {name_key: email}。"""
    if not doi:
        return {}
    doi = doi.replace("https://doi.org/", "")
    data = get_json(EPMC, "/search", {
        "query": f'DOI:"{doi}"', "format": "json", "resultType": "core", "pageSize": 1,
    })
    res = (data.get("resultList") or {}).get("result") or []
    if not res:
        return {}
    rec = res[0]
    # 收集所有出现的邮箱
    blob = json.dumps(rec)
    emails = list(dict.fromkeys(_EMAIL.findall(blob)))
    out: dict[str, str] = {}
    authors = ((rec.get("authorList") or {}).get("author")) or []
    # 把每个 author 的 affiliation 文本里嵌的邮箱归到他名下
    for a in authors:
        nm = a.get("fullName") or ""
        affs = ((a.get("authorAffiliationDetailsList") or {}).get("authorAffiliation")) or []
        for af in affs:
            for em in _EMAIL.findall(af.get("affiliation", "") or ""):
                out[name_key(nm)] = em
    # 没归到具体人的"孤儿邮箱"——若全篇只有一个，多半是通讯作者，挂给一作
    if not out and len(emails) == 1 and authors:
        out[name_key(authors[0].get("fullName", ""))] = emails[0]
    return out


# ----------------------------------------------------------------------------- NIH RePORTER (funding)
def reporter_index(query: str, *, from_year: int) -> dict[str, list[dict]]:
    """搜该主题的在研项目，按 PI name_key 建索引 → {key: [grants]}。"""
    years = list(range(from_year, 2027))
    payload = {
        "criteria": {
            "advanced_text_search": {
                "operator": "and",
                "search_field": "projecttitle,abstracttext,terms",
                "search_text": query,
            },
            "fiscal_years": years,
        },
        "include_fields": ["ProjectTitle", "ContactPiName", "Organization",
                           "AwardAmount", "FiscalYear", "PrincipalInvestigators",
                           "ProjectNum"],
        "limit": 200, "sort_field": "award_amount", "sort_order": "desc",
    }
    idx: dict[str, list[dict]] = {}
    try:
        data = post_json("https://api.reporter.nih.gov/v2/projects/search", payload)
    except Exception:
        return idx
    for r in data.get("results", []) or []:
        org = (r.get("organization") or {}).get("org_name", "")
        names = set()
        if r.get("contact_pi_name"):
            names.add(r["contact_pi_name"])
        for pi in r.get("principal_investigators", []) or []:
            full = (pi.get("full_name")
                    or f"{pi.get('first_name','')} {pi.get('last_name','')}").strip()
            if full:
                names.add(full)
        entry = {
            "title": r.get("project_title", ""),
            "amount": r.get("award_amount"),
            "org": org,
            "year": r.get("fiscal_year"),
            "project_num": r.get("project_num"),
        }
        for nm in names:
            idx.setdefault(name_key(nm), []).append(entry)
    return idx


# ----------------------------------------------------------------------------- ClinicalTrials.gov (PI / sponsor)
def ctgov_index(query: str) -> dict[str, list[dict]]:
    idx: dict[str, list[dict]] = {}
    try:
        data = get_json("https://clinicaltrials.gov", "/api/v2/studies", {
            "query.term": query, "pageSize": 100,
        })
    except Exception:
        return idx
    for st in data.get("studies", []) or []:
        p = st.get("protocolSection", {}) or {}
        idm = p.get("identificationModule", {}) or {}
        sponsor = (((p.get("sponsorCollaboratorsModule") or {})
                    .get("leadSponsor") or {}).get("name", ""))
        officials = ((p.get("contactsLocationsModule") or {})
                     .get("overallOfficials")) or []
        for o in officials:
            nm = o.get("name") or ""
            if not nm:
                continue
            idx.setdefault(name_key(nm), []).append({
                "nct": idm.get("nctId"),
                "title": idm.get("briefTitle", ""),
                "role": o.get("role", ""),
                "affiliation": o.get("affiliation", ""),
                "sponsor": sponsor,
            })
    return idx


# ----------------------------------------------------------------------------- Candidate model
@dataclass
class Candidate:
    name: str
    name_key: str
    openalex_id: str = ""
    orcid: str | None = None
    # contribution
    best_position: str = "middle"          # first / last / middle
    papers: list[dict] = field(default_factory=list)   # [{title,year,cites,doi,pmid,position}]
    topics: list[str] = field(default_factory=list)
    # academic strength
    h_index: int | None = None
    i10: int | None = None
    total_citations: int | None = None
    works_count: int | None = None
    recent_activity: float | None = None   # 2yr_mean_citedness
    # whereabouts
    current_employer: str | None = None
    current_role: str | None = None
    current_since: Any = None
    employment_history: list[dict] = field(default_factory=list)
    last_known_institution: str | None = None
    affiliation_history: list[str] = field(default_factory=list)
    is_industry: bool = False
    # contact + signals
    email: str | None = None
    grants: list[dict] = field(default_factory=list)
    trials: list[dict] = field(default_factory=list)
    # output
    score: float = 0.0
    flags: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)        # 召回渠道: paper / orcid-people / github
    match_keywords: list[str] = field(default_factory=list)  # ORCID 自填关键词命中
    github: dict = field(default_factory=dict)               # {login,url,followers,bio,location,company}
    search_links: dict = field(default_factory=dict)         # 深链搜索 URL（工具不抓，人工点开）
    country: str | None = None                               # 现任/最近机构所在国 ISO-2（US/CN/…）


# ----------------------------------------------------------------------------- 国家/地区解析
# 从自由文本（GitHub location / 用户输入的国名）解析到 ISO-2 国码。
_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "US": ("united states", "usa", "u.s.", "u.s.a", "america", "美国",
           "boston", "new york", "san francisco", "california", "cambridge, ma",
           "seattle", "chicago", "texas", "massachusetts"),
    "CN": ("china", "p.r. china", "prc", "中国", "beijing", "shanghai",
           "shenzhen", "guangzhou", "hangzhou", "北京", "上海"),
    "GB": ("united kingdom", "uk", "england", "英国", "london", "cambridge, uk",
           "oxford", "scotland"),
    "DE": ("germany", "德国", "berlin", "munich", "慕尼黑"),
    "FR": ("france", "法国", "paris"),
    "CH": ("switzerland", "瑞士", "zurich", "basel", "geneva", "lausanne"),
    "CA": ("canada", "加拿大", "toronto", "vancouver", "montreal"),
    "JP": ("japan", "日本", "tokyo", "osaka", "kyoto"),
    "KR": ("korea", "south korea", "韩国", "seoul"),
    "SG": ("singapore", "新加坡"),
    "AU": ("australia", "澳大利亚", "sydney", "melbourne"),
    "NL": ("netherlands", "荷兰", "amsterdam", "utrecht", "leiden"),
    "SE": ("sweden", "瑞典", "stockholm"),
    "IL": ("israel", "以色列", "tel aviv", "jerusalem"),
    "IN": ("india", "印度", "bangalore", "mumbai", "delhi"),
    "HK": ("hong kong", "香港"),
    "BE": ("belgium", "比利时", "leuven", "brussels"),
    "ES": ("spain", "西班牙", "barcelona", "madrid"),
    "IT": ("italy", "意大利", "milan", "rome"),
    "DK": ("denmark", "丹麦", "copenhagen"),
}
_ISO_SET = set(_COUNTRY_ALIASES)


def country_code(text: str) -> str | None:
    """自由文本 → ISO-2 国码（大写），认不出返回 None。已是 ISO-2 直接透传。"""
    t = (text or "").strip()
    if not t:
        return None
    up = t.upper()
    if len(up) == 2 and up in _ISO_SET:
        return up
    low = t.lower()
    for iso, aliases in _COUNTRY_ALIASES.items():
        if any(a in low for a in aliases):
            return iso
    return None


def normalize_countries(value) -> list[str]:
    """把 逗号分隔的字符串 / 列表 规范化成 ISO-2 国码列表。"""
    if not value:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,\s]+", value)
    else:
        parts = list(value)
    out: list[str] = []
    for p in parts:
        iso = country_code(str(p))
        if iso and iso not in out:
            out.append(iso)
    return out


_POS_RANK = {"first": 0, "last": 1, "middle": 2}


def collect_candidates(works: list[dict], *, max_authors: int) -> dict[str, Candidate]:
    cands: dict[str, Candidate] = {}
    for w in works:
        auths = w.get("authorships") or []
        if len(auths) > max_authors:        # 跳过指南/联盟大列表（稀释信号）
            continue
        topic = ((w.get("primary_topic") or {}).get("display_name")) or ""
        pmid = ((w.get("ids") or {}).get("pmid") or "").rsplit("/", 1)[-1]
        paper_meta = {
            "title": w.get("title", ""),
            "year": w.get("publication_year"),
            "cites": w.get("cited_by_count", 0),
            "doi": (w.get("doi") or "").replace("https://doi.org/", ""),
            "pmid": pmid,
        }
        for a in auths:
            au = a.get("author") or {}
            oid = _short_oa(au.get("id"))
            nm = au.get("display_name") or ""
            if not oid or not nm:
                continue
            c = cands.get(oid)
            if not c:
                c = Candidate(name=nm, name_key=name_key(nm), openalex_id=oid,
                              orcid=(au.get("orcid") or "").replace("https://orcid.org/", "") or None)
                c.sources = ["paper"]
                cands[oid] = c
            pos = a.get("author_position", "middle")
            if _POS_RANK.get(pos, 2) < _POS_RANK.get(c.best_position, 2):
                c.best_position = pos
            insts = [i.get("display_name", "") for i in a.get("institutions", [])]
            if insts and is_industry(insts[0]):
                c.is_industry = True
            # 论文署名机构的 country_code 先存一个（富集阶段会用更权威的 last_known 覆盖）
            if not c.country:
                for inst in (a.get("institutions") or []):
                    if inst.get("country_code"):
                        c.country = inst["country_code"].upper()
                        break
            c.papers.append({**paper_meta, "position": pos})
            if topic and topic not in c.topics:
                c.topics.append(topic)
    return cands


def _apply_oa_author(c: Candidate, a: dict) -> None:
    """把一条 OpenAlex 作者记录的指标填进 Candidate（论文渠道和人物渠道共用）。"""
    s = a.get("summary_stats") or {}
    c.h_index = s.get("h_index")
    c.i10 = s.get("i10_index")
    c.recent_activity = s.get("2yr_mean_citedness")
    c.total_citations = a.get("cited_by_count")
    c.works_count = a.get("works_count")
    if not c.openalex_id and a.get("id"):
        c.openalex_id = _short_oa(a.get("id"))
    insts = a.get("last_known_institutions") or []
    if insts:
        c.last_known_institution = insts[0].get("display_name")
        if insts[0].get("country_code"):
            c.country = insts[0]["country_code"].upper()   # 最权威：现任/最近机构所在国
        if is_industry(c.last_known_institution):
            c.is_industry = True
    hist = []
    for aff in a.get("affiliations", []) or []:
        nm = (aff.get("institution") or {}).get("display_name")
        if nm and nm not in hist:
            hist.append(nm)
    if hist:
        c.affiliation_history = hist[:6]
    if not c.orcid and a.get("orcid"):
        c.orcid = a["orcid"].replace("https://orcid.org/", "")


def enrich_openalex(cands: dict[str, Candidate]) -> None:
    recs = oa_batch_authors(list(cands.keys()))
    for oid, c in cands.items():
        a = recs.get(oid)
        if a:
            _apply_oa_author(c, a)


def deep_enrich(cands: list[Candidate], *, workers: int = 8) -> None:
    """对 shortlist 拉 ORCID 现任雇主（并发）。"""
    targets = [c for c in cands if c.orcid]

    def _one(c: Candidate):
        try:
            emps = orcid_employments(c.orcid)
        except Exception:
            return
        c.employment_history = emps
        cur = next((e for e in emps if e["current"]), emps[0] if emps else None)
        if cur:
            c.current_employer = cur["org"]
            c.current_role = cur["role"]
            c.current_since = cur["since"]
            if is_industry(cur["org"]):
                c.is_industry = True

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(as_completed([ex.submit(_one, c) for c in targets]))


def attach_emails(cands: list[Candidate], *, workers: int = 6) -> None:
    """对 shortlist 涉及的论文 DOI 批量取通讯邮箱，回填到候选人。"""
    by_key = {c.name_key: c for c in cands}
    dois = {p["doi"] for c in cands for p in c.papers if p.get("doi")}

    def _one(doi: str) -> dict[str, str]:
        try:
            return epmc_emails_for_doi(doi)
        except Exception:
            return {}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(_one, d) for d in dois]):
            for k, em in (fut.result() or {}).items():
                if k in by_key and not by_key[k].email:
                    by_key[k].email = em


def attach_funding_trials(cands: list[Candidate], grants_idx: dict, trials_idx: dict) -> None:
    for c in cands:
        c.grants = grants_idx.get(c.name_key, [])[:5]
        c.trials = trials_idx.get(c.name_key, [])[:5]
        if c.grants:
            c.flags.append("funded")
        if c.trials:
            c.flags.append("clinical-PI")
        if c.is_industry:
            c.flags.append("industry")


# ----------------------------------------------------------------------------- ORCID people search (非论文渠道)
def orcid_people_search(keywords: str, *, affiliation: str = "",
                        max_results: int = 40) -> list[dict]:
    """以人为中心：用 ORCID expanded-search 按 研究关键词(+可选机构) 直接找人。

    这条渠道和“论文→作者”互补——能捞到论文不高引、但在 ORCID 里声明了该领域、
    或在目标公司任职的人（典型如产业界研发）。返回 [{orcid,name,institutions}]。
    """
    terms = [t.strip() for t in re.split(r"[,\n]", keywords) if t.strip()]
    if not terms:
        return []
    # ORCID 的 keyword: 是精确短语匹配——长短语（"antibody drug conjugate"）很少有人原样标，
    # 与机构 AND 起来常 0 命中。所以既放整短语，也放拆出的单词，再补一条自由文本，最大化召回。
    clauses: list[str] = []
    for t in terms:
        clauses.append(f'keyword:"{t}"')
        for w in t.split():
            if len(w) > 2:
                clauses.append(f'keyword:"{w}"')
    # 去重保序
    clauses = list(dict.fromkeys(clauses))
    kw_clause = " OR ".join(clauses)
    free_text = " ".join(terms)
    q = f"({kw_clause} OR {free_text})"
    if affiliation.strip():
        q += f' AND affiliation-org-name:"{affiliation.strip()}"'
    out: list[dict] = []
    seen: set[str] = set()
    for start in range(0, max(1, max_results), 50):
        rows = min(50, max_results - start)
        if rows <= 0:
            break
        data = get_json(ORCID, "/expanded-search/",
                        {"q": q, "rows": rows, "start": start},
                        headers={"Accept": "application/json"})
        results = data.get("expanded-result") or []
        if not results:
            break
        for r in results:
            oid = r.get("orcid-id")
            if not oid or oid in seen:
                continue
            seen.add(oid)
            nm = f"{r.get('given-names','') or ''} {r.get('family-names','') or ''}".strip()
            out.append({"orcid": oid, "name": nm,
                        "institutions": r.get("institution-name") or []})
        if len(results) < rows:
            break
        time.sleep(0.3)
    return out


def oa_authors_by_orcid(orcids: list[str]) -> dict[str, dict]:
    """用 ORCID 反查 OpenAlex 作者（拿 h-index/活跃度/现任机构）。{orcid: record}。"""
    enriched: dict[str, dict] = {}
    uniq = [o for o in dict.fromkeys(orcids) if o]
    for i in range(0, len(uniq), 50):
        chunk = uniq[i:i + 50]
        filt = "|".join(f"https://orcid.org/{o}" for o in chunk)
        data = get_json(OA, "/authors", {
            "filter": f"orcid:{filt}",
            "per_page": len(chunk),
            "select": "id,display_name,orcid,works_count,cited_by_count,"
                      "summary_stats,last_known_institutions,affiliations",
            "mailto": _MAILTO,
        })
        for a in data.get("results") or []:
            oid = (a.get("orcid") or "").replace("https://orcid.org/", "")
            if oid:
                enriched[oid] = a
        time.sleep(0.3)
    return enriched


def collect_people_candidates(people: list[dict], keywords: str) -> list[Candidate]:
    """把 ORCID 人物搜索结果转成 Candidate，并用 OpenAlex 反查补学术指标。"""
    if not people:
        return []
    oa_recs = oa_authors_by_orcid([p["orcid"] for p in people])
    kw_list = [t.strip() for t in re.split(r"[,\n]", keywords) if t.strip()]
    cands: list[Candidate] = []
    for p in people:
        oid = p["orcid"]
        c = Candidate(name=p["name"], name_key=name_key(p["name"]), orcid=oid)
        c.sources = ["orcid-people"]
        c.match_keywords = kw_list[:5]
        a = oa_recs.get(oid)
        if a:
            _apply_oa_author(c, a)
        if not c.last_known_institution and p.get("institutions"):
            c.last_known_institution = p["institutions"][0]
            if is_industry(c.last_known_institution):
                c.is_industry = True
        cands.append(c)
    return cands


def merge_candidates(paper_map: dict[str, Candidate],
                     people: list[Candidate]) -> dict[str, Candidate]:
    """把人物/GitHub 渠道候选人并入论文渠道候选池，按 OpenAlex id / ORCID / 姓名去重。"""
    by_orcid = {c.orcid: c for c in paper_map.values() if c.orcid}
    by_name = {c.name_key: c for c in paper_map.values() if c.name_key}
    for pc in people:
        existing = None
        if pc.openalex_id and pc.openalex_id in paper_map:
            existing = paper_map[pc.openalex_id]
        elif pc.orcid and pc.orcid in by_orcid:
            existing = by_orcid[pc.orcid]
        elif pc.github and pc.name_key and pc.name_key in by_name:
            # GitHub 候选人无 ORCID/OAid，仅当姓名命中已有候选人才合并（弱匹配，谨慎）
            existing = by_name[pc.name_key]
        if existing:
            for src in pc.sources:
                if src not in existing.sources:
                    existing.sources.append(src)
            for kw in pc.match_keywords:
                if kw not in existing.match_keywords:
                    existing.match_keywords.append(kw)
            if pc.github and not existing.github:
                existing.github = pc.github
            if pc.country and not existing.country:
                existing.country = pc.country
            if pc.is_industry:
                existing.is_industry = True
        else:
            key = (pc.openalex_id or (f"orcid:{pc.orcid}" if pc.orcid else "")
                   or (f"github:{pc.github.get('login')}" if pc.github else "")
                   or f"name:{pc.name_key}")
            paper_map[key] = pc
            if pc.orcid:
                by_orcid[pc.orcid] = pc
    return paper_map


# ----------------------------------------------------------------------------- 深链搜索 URL（最后一公里：工具只生成链接，不抓任何数据，人工点开）
def build_search_links(name: str, employer: str = "") -> dict:
    """把「姓名 + 现任机构」变成一排可点的搜索链接。纯字符串拼接，零风险。

    LinkedIn/Google/Scholar 用原生搜索；脱机类国内平台（脉脉/猎聘/BOSS）的人名搜
    索多在登录墙后，用各平台原生搜索句。HR 点开自己看，「看」这一步交给人工。
    """
    nm = (name or "").strip()
    if not nm:
        return {}
    qn = urllib.parse.quote_plus(nm)
    full = urllib.parse.quote_plus(f"{nm} {employer}".strip())
    quoted = urllib.parse.quote_plus(f'"{nm}" {employer}'.strip())
    return {
        "linkedin": f"https://www.linkedin.com/search/results/people/?keywords={full}",
        "google": f"https://www.google.com/search?q={quoted}",
        "google_scholar": f"https://scholar.google.com/citations?view_op=search_authors&mauthors={qn}",
        "maimai": f"https://maimai.cn/web/search_center?type=contact&query={qn}",
        "liepin": f"https://www.liepin.com/zhaopin/?key={qn}",
        "boss": f"https://www.zhipin.com/web/geek/job?query={qn}",
    }


def attach_search_links(cands: list[Candidate]) -> None:
    for c in cands:
        c.search_links = build_search_links(
            c.name, c.current_employer or c.last_known_institution or "")


# ----------------------------------------------------------------------------- GitHub 渠道（计算/AI 制药、bioinformatics 岗位）
def _gh_get(path: str, params: dict) -> dict:
    headers = {"User-Agent": _UA, "Accept": "application/vnd.github+json"}
    if _GH_TOKEN:
        headers["Authorization"] = f"Bearer {_GH_TOKEN}"
    url = f"https://api.github.com{path}?" + urllib.parse.urlencode(
        {k: v for k, v in params.items() if v not in (None, "")})
    raw = _req(url, headers=headers)
    return json.loads(raw) if raw else {}


def github_profile(login: str) -> dict:
    try:
        return _gh_get(f"/users/{login}", {})
    except Exception:
        return {}


def collect_github_candidates(query: str, *, max_results: int = 15,
                              location: str = "") -> list[Candidate]:
    """GitHub 用户搜索 → Candidate（sources=['github']）。拉 profile 补 公司/位置/粉丝/bio。"""
    # ⚠️ GitHub 搜索里 '-' 是排除操作符（'RNA-seq' = RNA 排除 seq），标点也会干扰。
    # 清洗成纯词，避免 0 命中。
    q = re.sub(r"[^\w\s]", " ", query)
    q = re.sub(r"\s+", " ", q).strip()
    if location.strip():
        q += f" location:{location.strip()}"
    try:
        data = _gh_get("/search/users", {"q": q, "per_page": min(max_results, 50)})
    except Exception:
        return []
    items = (data.get("items") or [])[:max_results]

    def _one(it: dict) -> Candidate | None:
        login = it.get("login")
        if not login:
            return None
        p = github_profile(login)
        nm = (p.get("name") or login).strip()
        c = Candidate(name=nm, name_key=name_key(nm))
        c.sources = ["github"]
        company = (p.get("company") or "").lstrip("@").strip()
        if company:
            c.current_employer = company
            if is_industry(company):
                c.is_industry = True
        c.last_known_institution = c.last_known_institution or (company or None)
        if p.get("email"):
            c.email = p["email"]
        loc = p.get("location") or ""
        c.country = country_code(loc) or country_code(company)
        c.github = {
            "login": login,
            "url": p.get("html_url") or f"https://github.com/{login}",
            "followers": p.get("followers", 0),
            "public_repos": p.get("public_repos", 0),
            "bio": (p.get("bio") or "")[:160],
            "location": p.get("location") or "",
            "company": company,
            "blog": p.get("blog") or "",
        }
        return c

    out: list[Candidate] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for fut in as_completed([ex.submit(_one, it) for it in items]):
            c = fut.result()
            if c:
                out.append(c)
    return out


# ----------------------------------------------------------------------------- scoring
def score(c: Candidate, *, seniority: str) -> float:
    best_cites = max((p["cites"] for p in c.papers), default=0)
    s = math.log1p(best_cites) * 10.0                       # 论文影响力

    pos_w = {"first": 1.0, "last": 0.7, "middle": 0.4}[c.best_position]
    if seniority == "senior" and c.best_position == "last":
        pos_w = 1.0                                         # 招资深时通讯作者(PI)满权
    s *= pos_w

    # 纯 ORCID 人物渠道（无论文署名命中）：用 h-index 撑基础影响力，避免无脑沉底。
    if not c.papers:
        s = max(s, (c.h_index or 0) * 1.5)
    # 纯 GitHub 渠道（无论文/无 h-index）：用 粉丝数作影响力代理，给个温和基分。
    if "github" in c.sources and not c.papers and not c.h_index:
        s = max(s, 8.0 + min(c.github.get("followers", 0), 800) * 0.04)
    if c.match_keywords:                                    # ORCID 自填该领域关键词 = 主动声明
        s += min(len(c.match_keywords), 3) * 4.0

    # 近2年活跃度：只对有一定产出的人计入，避免"单篇爆款综述"把 h-index=1 的人顶上来。
    if c.recent_activity and (c.works_count or 0) >= 5:
        s += min(math.log1p(c.recent_activity) * 4.0, 12.0)

    s += min(len(c.papers), 5) * 5.0                        # 多次命中该领域 = 真在做（加重）

    h = c.h_index or 0
    if seniority == "junior":
        if h > 40:                                          # 太资深 = 难挖/太贵，降权
            s -= (h - 40) * 0.8
        s += min(h, 25) * 0.4
    else:  # senior
        s += min(h, 80) * 0.7

    if c.grants:
        s += 15.0                                           # 在研经费 = 活跃实验室
    if c.trials:
        s += 10.0                                           # 临床 PI
    if c.is_industry:
        s += 8.0                                            # 产业在职（可挖竞品）
    if c.current_employer:
        s += 5.0                                            # 现任雇主已知（可触达）
    if c.email:
        s += 5.0
    return round(s, 1)


# ----------------------------------------------------------------------------- output
def fmt_console(cands: list[Candidate], *, top: int) -> str:
    lines = []
    for i, c in enumerate(cands[:top], 1):
        best = max(c.papers, key=lambda p: p["cites"]) if c.papers else {}
        where = c.current_employer or c.last_known_institution or "?"
        role = f" · {c.current_role}" if c.current_role else ""
        since = f" (since {c.current_since})" if c.current_since else ""
        cc = f" [{c.country}]" if c.country else ""
        flagset = list(c.flags)
        if c.sources:
            flagset.append("src:" + "+".join(c.sources))
        tags = " ".join(f"[{f}]" for f in flagset)
        if c.papers:
            contrib = (f"本领域命中 {len(c.papers)} 篇 · 最佳[{best.get('cites','?')}引/"
                       f"{best.get('year','?')}] {(best.get('title','') or '')[:56]}")
        else:
            contrib = f"ORCID 声明关键词: {', '.join(c.match_keywords[:4]) or '—'}"
        lines.append(
            f"{i:>2}. {c.name}  —  score {c.score}  {tags}\n"
            f"     现任: {where}{role}{since}{cc}\n"
            f"     学术: h-index={c.h_index}  近2yr活跃={c.recent_activity}  "
            f"总引={c.total_citations}  作品={c.works_count}  ORCID={c.orcid or '—'}\n"
            f"     贡献: {contrib}\n"
            f"     主题: {', '.join(c.topics[:3])}\n"
            f"     联系: email={c.email or '—'}"
        )
        if c.grants:
            g = c.grants[0]
            amt = f"${g['amount']:,}" if g.get("amount") else "?"
            lines.append(f"     经费: {amt} @ {g.get('org','')[:40]} — {(g.get('title','') or '')[:46]}")
        if c.trials:
            t = c.trials[0]
            lines.append(f"     临床: {t.get('nct')} [{t.get('role')}] sponsor={t.get('sponsor','')[:34]}")
        if c.employment_history and len(c.employment_history) > 1:
            hist = " ← ".join(f"{e['org']}({e['since'] or '?'})" for e in c.employment_history[:3])
            lines.append(f"     履历: {hist}")
        if c.github:
            g = c.github
            extra = f" loc={g['location']}" if g.get("location") else ""
            lines.append(f"     GitHub: {g['url']}  粉丝={g.get('followers',0)} repos={g.get('public_repos',0)}{extra}")
            if g.get("bio"):
                lines.append(f"             bio: {g['bio']}")
        if c.search_links:
            sl = c.search_links
            lines.append("     搜索: " + "  ".join(
                f"{label}={sl[key]}" for label, key in (
                    ("LinkedIn", "linkedin"), ("Scholar", "google_scholar"),
                    ("Google", "google")) if sl.get(key)))
            lines.append("           " + "  ".join(
                f"{label}={sl[key]}" for label, key in (
                    ("脉脉", "maimai"), ("猎聘", "liepin"), ("BOSS", "boss")) if sl.get(key)))
        lines.append("")
    return "\n".join(lines)


def run_pipeline(
    query: str,
    *,
    from_year: int = 2023,
    min_cites: int = 30,
    max_papers: int = 25,
    max_authors: int = 30,
    seniority: str = "junior",
    shortlist: int = 40,
    people: bool = True,
    people_keywords: str = "",
    people_affiliation: str = "",
    people_max: int = 40,
    github: bool = False,
    github_keywords: str = "",
    github_location: str = "",
    github_max: int = 15,
    countries=None,
    query_variants=None,
    mailto: str | None = None,
    progress=None,
) -> list[Candidate]:
    """完整 sourcing 流水线。返回打分排序后的候选人列表（含 search_links）。

    `progress(msg)` 可选回调，CLI 打到 stderr、web 推 SSE 进度。
    `countries` 可选 ISO-2 国码列表/逗号串，按现任/最近机构所在国过滤。
    `query_variants` 可选多语言关键词变体列表（含 query 本身），并发查 → 按 DOI 去重合并。
    """
    global _MAILTO
    if mailto:
        _MAILTO = mailto
    want_countries = normalize_countries(countries)
    # 多语言变体：去重，确保原 query 在内
    variants = [query] + [v for v in (query_variants or []) if v and v.strip()]
    seen_v: set[str] = set()
    variants = [v.strip() for v in variants
                if v and v.strip() and not (v.strip().lower() in seen_v
                                            or seen_v.add(v.strip().lower()))]

    def emit(m: str) -> None:
        if progress:
            progress(m)

    vshow = f"（{len(variants)} 个语言变体）" if len(variants) > 1 else ""
    emit(f"[1/6] OpenAlex 检索高引论文: {query!r}{vshow} (≥{min_cites}引, {from_year}+)…")
    works = oa_search_works(variants, from_year=from_year, min_cites=min_cites,
                            max_papers=max_papers, progress=emit)
    emit(f"      命中 {len(works)} 篇")
    if not works:
        emit("没有命中，放宽 min_cites 或换关键词。")
        return []

    emit("[2/6] 展开作者 + 去重…")
    cands_map = collect_candidates(works, max_authors=max_authors)
    emit(f"      唯一候选人 {len(cands_map)}")

    emit("[3/6] OpenAlex 批量富集 (h-index/活跃度/现任机构/履历)…")
    enrich_openalex(cands_map)

    if people:
        # 没指定人物关键词时，用全部语言变体（中国学者常用中文标 ORCID keyword，多语言能多捞）
        pkw = people_keywords or ", ".join(variants)
        tail = f" @ {people_affiliation}" if people_affiliation else ""
        emit(f"[+]   ORCID 人物搜索（非论文渠道）: {pkw!r}{tail}…")
        found = orcid_people_search(pkw, affiliation=people_affiliation,
                                    max_results=people_max)
        people_cands = collect_people_candidates(found, pkw)
        before = len(cands_map)
        merge_candidates(cands_map, people_cands)
        emit(f"      ORCID 命中 {len(found)} 人 → 新增 {len(cands_map) - before} 人")

    if github:
        gkw = github_keywords or query
        gtail = f" @ {github_location}" if github_location else ""
        emit(f"[+]   GitHub 用户搜索（计算/bioinfo 渠道）: {gkw!r}{gtail}…")
        gh_cands = collect_github_candidates(gkw, max_results=github_max,
                                             location=github_location)
        before = len(cands_map)
        merge_candidates(cands_map, gh_cands)
        emit(f"      GitHub 命中 {len(gh_cands)} 人 → 新增 {len(cands_map) - before} 人")

    emit("[4/6] NIH RePORTER(经费) + ClinicalTrials.gov(临床PI) 建索引…")
    grants_idx = reporter_index(query, from_year=from_year)
    trials_idx = ctgov_index(query)
    emit(f"      grant PI {len(grants_idx)} 人 · trial official {len(trials_idx)} 人")

    cands = list(cands_map.values())
    attach_funding_trials(cands, grants_idx, trials_idx)

    if want_countries:
        before = len(cands)
        cands = [c for c in cands if c.country in want_countries]
        emit(f"[国家] 按 {'/'.join(want_countries)} 过滤：{before} → {len(cands)} 人"
              "（按现任/最近机构所在国；国别未知者已剔除）")

    for c in cands:
        c.score = score(c, seniority=seniority)
    cands.sort(key=lambda c: c.score, reverse=True)
    sl = cands[:shortlist]
    if github:
        in_sl = set(id(c) for c in sl)
        sl += [c for c in cands if "github" in c.sources and id(c) not in in_sl]

    emit(f"[5/6] 对 top {len(sl)} 深度富集: ORCID 现任雇主 + 通讯邮箱…")
    deep_enrich(sl)
    attach_emails(sl)

    emit("[6/6] 重新打分 + 排序…")
    for c in sl:
        c.score = score(c, seniority=seniority)
    sl.sort(key=lambda c: c.score, reverse=True)
    attach_search_links(sl)
    return sl


def main() -> int:
    ap = argparse.ArgumentParser(description="科研候选人 sourcing（私人用，公开学术数据）")
    ap.add_argument("query", help="技术/治疗领域关键词，如 'antibody drug conjugate linker'")
    ap.add_argument("--from-year", type=int, default=2023)
    ap.add_argument("--min-cites", type=int, default=30)
    ap.add_argument("--max-papers", type=int, default=25, help="抓多少篇高引论文展开作者")
    ap.add_argument("--max-authors", type=int, default=30, help="跳过作者数超过此值的论文(指南/联盟)")
    ap.add_argument("--seniority", choices=["junior", "senior"], default="junior")
    ap.add_argument("--shortlist", type=int, default=40, help="深度富集(ORCID/邮箱)的候选人数上限")
    ap.add_argument("--top", type=int, default=20, help="终端展示前 N 名")
    ap.add_argument("--json", default="", help="把完整 dossier 写到该 JSON 文件")
    ap.add_argument("--people", action=argparse.BooleanOptionalAction, default=True,
                    help="额外用 ORCID 人物搜索补充候选人（默认开；--no-people 关闭）")
    ap.add_argument("--people-keywords", default="",
                    help="ORCID 人物搜索关键词（逗号分隔；默认用 query）")
    ap.add_argument("--people-affiliation", default="",
                    help="限定 ORCID 人物搜索的机构，挖特定公司（如 Genentech）")
    ap.add_argument("--people-max", type=int, default=40, help="ORCID 人物搜索取多少人")
    ap.add_argument("--github", action=argparse.BooleanOptionalAction, default=False,
                    help="加 GitHub 用户搜索渠道（计算/AI 制药、bioinformatics 岗位有用；默认关）")
    ap.add_argument("--github-keywords", default="", help="GitHub 搜索关键词（默认用 query）")
    ap.add_argument("--github-location", default="", help="限定 GitHub 用户位置（如 Boston）")
    ap.add_argument("--github-max", type=int, default=15, help="GitHub 搜索取多少人")
    ap.add_argument("--country", default="",
                    help="按国家/地区过滤（逗号分隔，ISO-2 或国名，如 'US,CN'；空=不限）")
    ap.add_argument("--query-variants", default="",
                    help="额外的多语言关键词变体（| 分隔；与 query 并发查后去重合并）")
    ap.add_argument("--mailto", default=_MAILTO, help="OpenAlex polite pool 联系邮箱")
    args = ap.parse_args()

    def log(m): print(m, file=sys.stderr, flush=True)

    shortlist = run_pipeline(
        args.query, from_year=args.from_year, min_cites=args.min_cites,
        max_papers=args.max_papers, max_authors=args.max_authors,
        seniority=args.seniority, shortlist=args.shortlist,
        people=args.people, people_keywords=args.people_keywords,
        people_affiliation=args.people_affiliation, people_max=args.people_max,
        github=args.github, github_keywords=args.github_keywords,
        github_location=args.github_location, github_max=args.github_max,
        countries=args.country,
        query_variants=[v for v in args.query_variants.split("|") if v.strip()],
        mailto=args.mailto, progress=log,
    )
    if not shortlist:
        return 1

    print(fmt_console(shortlist, top=args.top))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump([asdict(c) for c in shortlist], f, ensure_ascii=False, indent=2)
        log(f"完整 dossier 已写入 {args.json}（{len(shortlist)} 人）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
