#!/usr/bin/env python3
"""hr-mcp — 给一个技术/治疗领域，产出可招聘的科研候选人清单（dossier）。

私人用、纯公开学术数据、官方 API。一条链路把"论文署名"变成"现任 XX 的真人"：

  OpenAlex(高引论文+作者+h-index+活跃度+履历)
    → ORCID(唯一身份消歧 + 现任雇主/职位/入职年)
    → Europe PMC / PubMed(通讯作者邮箱，若论文公开了)
    → NIH RePORTER(在研经费 $ 信号)
    → ClinicalTrials.gov(临床试验 PI / 竞品在职)
  → 去重 + 打分 + 排序 → JSON dossier + 终端表格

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


def oa_search_works(query: str, *, from_year: int, min_cites: int,
                    max_papers: int) -> list[dict]:
    # title_and_abstract.search 远比宽口径 search 精准：只命中真正"讲这个主题"的论文，
    # 而不是正文里顺带提到关键词的综述（实测能把 ADC 综述噪声从结果里剔掉）。
    topic = query.replace(",", " ").strip()
    per = min(max_papers, 100)
    data = get_json(OA, "/works", {
        "filter": f"title_and_abstract.search:{topic},"
                  f"from_publication_date:{from_year}-01-01,"
                  f"cited_by_count:>{max(min_cites - 1, 0)},type:article",
        "sort": "cited_by_count:desc",
        "per_page": per,
        "select": "id,ids,doi,title,publication_year,cited_by_count,"
                  "authorships,primary_topic",
        "mailto": _MAILTO,
    })
    return (data.get("results") or [])[:max_papers]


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
                cands[oid] = c
            pos = a.get("author_position", "middle")
            if _POS_RANK.get(pos, 2) < _POS_RANK.get(c.best_position, 2):
                c.best_position = pos
            insts = [i.get("display_name", "") for i in a.get("institutions", [])]
            if insts and is_industry(insts[0]):
                c.is_industry = True
            c.papers.append({**paper_meta, "position": pos})
            if topic and topic not in c.topics:
                c.topics.append(topic)
    return cands


def enrich_openalex(cands: dict[str, Candidate]) -> None:
    recs = oa_batch_authors(list(cands.keys()))
    for oid, c in cands.items():
        a = recs.get(oid)
        if not a:
            continue
        s = a.get("summary_stats") or {}
        c.h_index = s.get("h_index")
        c.i10 = s.get("i10_index")
        c.recent_activity = s.get("2yr_mean_citedness")
        c.total_citations = a.get("cited_by_count")
        c.works_count = a.get("works_count")
        insts = a.get("last_known_institutions") or []
        if insts:
            c.last_known_institution = insts[0].get("display_name")
            if is_industry(c.last_known_institution):
                c.is_industry = True
        hist = []
        for aff in a.get("affiliations", []) or []:
            nm = (aff.get("institution") or {}).get("display_name")
            if nm and nm not in hist:
                hist.append(nm)
        c.affiliation_history = hist[:6]
        if not c.orcid and a.get("orcid"):
            c.orcid = a["orcid"].replace("https://orcid.org/", "")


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


# ----------------------------------------------------------------------------- scoring
def score(c: Candidate, *, seniority: str) -> float:
    best_cites = max((p["cites"] for p in c.papers), default=0)
    s = math.log1p(best_cites) * 10.0                       # 论文影响力

    pos_w = {"first": 1.0, "last": 0.7, "middle": 0.4}[c.best_position]
    if seniority == "senior" and c.best_position == "last":
        pos_w = 1.0                                         # 招资深时通讯作者(PI)满权
    s *= pos_w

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
        tags = " ".join(f"[{f}]" for f in c.flags)
        lines.append(
            f"{i:>2}. {c.name}  —  score {c.score}  {tags}\n"
            f"     现任: {where}{role}{since}\n"
            f"     学术: h-index={c.h_index}  近2yr活跃={c.recent_activity}  "
            f"总引={c.total_citations}  作品={c.works_count}  ORCID={c.orcid or '—'}\n"
            f"     贡献: 本领域命中 {len(c.papers)} 篇 · 最佳[{best.get('cites','?')}引/{best.get('year','?')}] "
            f"{(best.get('title','') or '')[:56]}\n"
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
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    global _MAILTO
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
    ap.add_argument("--mailto", default=_MAILTO, help="OpenAlex polite pool 联系邮箱")
    args = ap.parse_args()

    _MAILTO = args.mailto

    def log(m): print(m, file=sys.stderr, flush=True)

    log(f"[1/6] OpenAlex 检索高引论文: {args.query!r} "
        f"(≥{args.min_cites}引, {args.from_year}+)…")
    works = oa_search_works(args.query, from_year=args.from_year,
                            min_cites=args.min_cites, max_papers=args.max_papers)
    log(f"      命中 {len(works)} 篇")
    if not works:
        log("没有命中，放宽 --min-cites 或换关键词。")
        return 1

    log("[2/6] 展开作者 + 去重…")
    cands_map = collect_candidates(works, max_authors=args.max_authors)
    log(f"      唯一候选人 {len(cands_map)}")

    log("[3/6] OpenAlex 批量富集 (h-index/活跃度/现任机构/履历)…")
    enrich_openalex(cands_map)

    log("[4/6] NIH RePORTER(经费) + ClinicalTrials.gov(临床PI) 建索引…")
    grants_idx = reporter_index(args.query, from_year=args.from_year)
    trials_idx = ctgov_index(args.query)
    log(f"      grant PI {len(grants_idx)} 人 · trial official {len(trials_idx)} 人")

    cands = list(cands_map.values())
    attach_funding_trials(cands, grants_idx, trials_idx)

    # 初步打分 → 取 shortlist 做昂贵的 ORCID/邮箱富集
    for c in cands:
        c.score = score(c, seniority=args.seniority)
    cands.sort(key=lambda c: c.score, reverse=True)
    shortlist = cands[:args.shortlist]

    log(f"[5/6] 对 top {len(shortlist)} 深度富集: ORCID 现任雇主 + 通讯邮箱…")
    deep_enrich(shortlist)
    attach_emails(shortlist)

    log("[6/6] 重新打分 + 排序…")
    for c in shortlist:
        c.score = score(c, seniority=args.seniority)
    shortlist.sort(key=lambda c: c.score, reverse=True)

    print(fmt_console(shortlist, top=args.top))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump([asdict(c) for c in shortlist], f, ensure_ascii=False, indent=2)
        log(f"完整 dossier 已写入 {args.json}（{len(shortlist)} 人）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
