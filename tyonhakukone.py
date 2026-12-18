"""
Työnhakukone – collects Finnish software development job postings
(junior level preferred) from Duunitori and compiles them into a list.

This module holds the search logic. It is used by the web app (app.py)
and can also be run on its own as a command-line tool:

    python tyonhakukone.py                 # default search, writes jobs.md + jobs.csv
    python tyonhakukone.py --junior-only   # keep only postings that look junior-level
    python tyonhakukone.py --city Helsinki --city Espoo
    python tyonhakukone.py --include-senior --pages 5

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

API_URL = "https://duunitori.fi/api/v1/jobentries"
JOB_URL = "https://duunitori.fi/tyopaikat/tyo/{slug}"
USER_AGENT = "Mozilla/5.0 (compatible; tyonhakukone/1.0)"
REQUEST_DELAY_S = 0.5  # be polite to the server

# Search terms sent to Duunitori (Finnish + English).
DEFAULT_TERMS = [
    "junior developer",
    "junior ohjelmistokehittäjä",
    "nuorempi ohjelmistokehittäjä",
    "trainee developer",
    "ohjelmistokehittäjä",
    "software developer",
    "software engineer",
    "ohjelmistosuunnittelija",
    "full stack developer",
    "frontend developer",
    "backend developer",
    "web developer",
    "ohjelmoija",
    "sovelluskehittäjä",
    "harjoittelija ohjelmistokehitys",
]
DEFAULT_PAGES = 3

# A title must match one of these to count as a software development job.
DEV_TITLE_RE = re.compile(
    r"develop|kehittäj|engineer|ohjelmoija|programmer|coder|"
    r"ohjelmisto|software|full[\s-]?stack|front[\s-]?end|back[\s-]?end|"
    r"web|mobile|ios|android|devops|koodaaja|sovellus",
    re.IGNORECASE,
)

# Titles matching these are not development jobs, even if they match above.
NON_DEV_TITLE_RE = re.compile(
    r"myynti|sales|account manager|asiakaspalvelu|customer service|"
    r"kokki|hoitaja|sähkö(?!inen)|electrical|mechanical|kone(?:suunnittelija|insinööri)|"
    r"rakennus|construction|liiketoiminnan kehittäjä|business develop|"
    r"competence develop|osaamisen kehittäjä|"
    r"\bhr\b|rekrytoi|recruit",
    re.IGNORECASE,
)

SENIOR_RE = re.compile(
    r"\b(senior|sr\.?|lead|principal|staff|head of|architect|arkkitehti|"
    r"johtaja|manager|päällikkö|chief|cto|vanhempi|kokenut|experienced|expert|asiantuntija)\b",
    re.IGNORECASE,
)

# Strong junior signals (in title) and weaker ones (in description).
JUNIOR_TITLE_RE = re.compile(
    r"junior|jr\.?\b|trainee|harjoittelija|intern|graduate|entry|nuorempi|"
    r"kesätyö|summer|vastavalmistunut|oppisopimus|apprentice|associate|"
    r"opintoharjoittelu|työkokeilu",
    re.IGNORECASE,
)
JUNIOR_DESC_RE = re.compile(
    r"junior|trainee|harjoittelu|internship|graduate|entry[\s-]level|"
    r"vastavalmistu|opiskelija|student|ensimmäi\w+ työpaik|first job|"
    r"uran alku|uransa alussa|early[\s-]career|0[-–]2 (?:years|vuotta)|"
    r"no prior experience|ei vaadita aiempaa|oppisopimus|bootcamp",
    re.IGNORECASE,
)

# Unpaid positions are flagged so the UI can warn about them.
UNPAID_RE = re.compile(r"palkaton|unpaid|ilman palkkaa", re.IGNORECASE)

# Work arrangement. Checked in this order; the first rule that matches wins.
# Duunitori has no field for this, so it is read from the ad text.
WORK_MODE_RULES: list[tuple[str, re.Pattern]] = [
    # Explicit "no remote work" beats everything else.
    ("onsite", re.compile(
        r"ei (?:ole )?(?:mahdollisuutta )?etätyö|ei etätyömahdollisuutta|ole etätyömahdollisuutta|"
        r"etätyö ei ole mahdollista|ei voi tehdä etänä|"
        r"\bno remote\b|\bnot (?:a )?remote\b|remote work is not possible|"
        r"(?:fully|100 ?%|full[\s-]time) on[\s-]?site|on[\s-]?site (?:role|position|job)|"
        r"työskentely tapahtuu (?:kokonaisuudessaan )?paikan päällä", re.IGNORECASE)),
    ("remote", re.compile(
        r"fully remote|100 ?% remote|remote[\s-](?:first|only)|completely remote|entirely remote|"
        r"(?:this is a|is a) remote (?:role|position|job)|remote (?:role|position) (?:based )?in finland|"
        r"work from anywhere|from anywhere in finland|mistä (?:päin )?suome\w* tahansa|"
        r"(?:a|our) remote (?:and \w+ )?team|remote contract|"
        r"täysin etä|kokonaan etä|100 ?% etä|täysi etätyö|etätyö(?:paikka|tehtävä)", re.IGNORECASE)),
    ("hybrid", re.compile(
        r"hybri\w*|monipaikka\w*|etä- ja lähi|lähi- ja etä|"
        r"office and remote|remote and (?:office|on[\s-]?site)|"
        r"\b(?:\d|one|two|three|four)(?:[-–]\d)? days? (?:a|per|each) week|"
        r"\b\d(?:[-–]\d)? päivää? viikossa|osittain etä|osittainen etätyö|"
        r"mahdollisuu\w* (?:osittaiseen )?etätyöhön|etätyömahdollisuu\w*|vapaus etätyöhön|"
        r"remote work (?:is )?possible|possibility (?:to|for) (?:work )?remote|"
        r"option to work remotely|opportunit\w* (?:for|to) (?:work )?remote\w*|remote[\s-]friendly|"
        r"no office mandate|partly remote|flexible remote|joustava\w* etä", re.IGNORECASE)),
    ("onsite", re.compile(
        r"\bon[\s-]?site\b|\bonsite\b|paikan päällä|lähityö\w*|"
        r"work (?:from|at) (?:our|the) office|toimistollamme", re.IGNORECASE)),
]
# A bare "remote"/"etätyö" in the title is a strong signal on its own.
REMOTE_TITLE_RE = re.compile(r"\bremote\b|etätyö|\betänä\b", re.IGNORECASE)


def detect_work_mode(title: str, description: str) -> tuple[str, str]:
    """Return (mode, evidence) where mode is 'remote', 'hybrid', 'onsite' or '' (not stated)."""
    if REMOTE_TITLE_RE.search(title) and not WORK_MODE_RULES[0][1].search(title):
        return "remote", title
    text = f"{title}\n{description}"
    for mode, pattern in WORK_MODE_RULES:
        if m := pattern.search(text):
            start, end = max(0, m.start() - 60), min(len(text), m.end() + 60)
            snippet = " ".join(text[start:end].split())
            return mode, ("…" if start else "") + snippet + ("…" if end < len(text) else "")
    return "", ""


@dataclass
class Job:
    slug: str
    title: str
    company: str
    city: str
    posted: datetime | None
    description: str
    junior_score: int = 0
    reasons: list[str] = field(default_factory=list)
    senior: bool = False
    unpaid: bool = False
    work_mode: str = ""         # 'remote' | 'hybrid' | 'onsite' | '' (not stated)
    work_mode_evidence: str = ""
    new: bool = False

    @property
    def url(self) -> str:
        return JOB_URL.format(slug=self.slug)

    @property
    def posted_str(self) -> str:
        return self.posted.strftime("%Y-%m-%d") if self.posted else ""

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "title": self.title,
            "company": self.company,
            "city": self.city,
            "posted": self.posted.isoformat() if self.posted else None,
            "description": self.description,
            "junior_score": self.junior_score,
            "reasons": self.reasons,
            "senior": self.senior,
            "unpaid": self.unpaid,
            "work_mode": self.work_mode,
            "work_mode_evidence": self.work_mode_evidence,
            "new": self.new,
            "url": self.url,
        }


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search(term: str, max_pages: int, errors: list[str] | None = None) -> list[dict]:
    """Return raw results for one search term, following pagination."""
    url: str | None = API_URL + "?" + urllib.parse.urlencode({"search": term, "format": "json"})
    results: list[dict] = []
    for _ in range(max_pages):
        if not url:
            break
        try:
            data = fetch_json(url)
        except Exception as exc:  # network errors etc. – skip this term, keep going
            msg = f"Search '{term}' failed: {exc}"
            print(f"  ! {msg}", file=sys.stderr)
            if errors is not None:
                errors.append(msg)
            break
        results.extend(data.get("results", []))
        url = data.get("next")
        time.sleep(REQUEST_DELAY_S)
    return results


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def to_job(raw: dict) -> Job | None:
    slug = raw.get("slug")
    title = (raw.get("heading") or "").strip()
    if not slug or not title:
        return None
    return Job(
        slug=slug,
        title=title,
        company=(raw.get("company_name") or "").strip(),
        city=(raw.get("municipality_name") or "").strip(),
        posted=parse_date(raw.get("date_posted")),
        description=raw.get("descr") or "",
    )


def score_junior(job: Job) -> None:
    """Higher score = more likely to be suitable for a junior."""
    score = 0
    job.reasons = []
    m = JUNIOR_TITLE_RE.search(job.title)
    if m:
        score += 10
        job.reasons.append(f"title: {m.group(0).lower()}")
    hits = {h.lower() for h in JUNIOR_DESC_RE.findall(job.description)}
    if hits:
        score += min(len(hits), 3) * 2
        job.reasons.append("description: " + ", ".join(sorted(hits)[:3]))
    job.senior = bool(SENIOR_RE.search(job.title)) and not m
    if job.senior:
        score -= 10
    job.unpaid = bool(UNPAID_RE.search(job.title) or UNPAID_RE.search(job.description))
    job.work_mode, job.work_mode_evidence = detect_work_mode(job.title, job.description)
    job.junior_score = score


def is_dev_job(job: Job) -> bool:
    return bool(DEV_TITLE_RE.search(job.title)) and not NON_DEV_TITLE_RE.search(job.title)


def collect_jobs(
    terms: list[str],
    pages: int,
    progress: Callable[[int, int, str], None] | None = None,
    errors: list[str] | None = None,
) -> list[Job]:
    """Run all searches and return scored software development jobs (senior ones included, flagged)."""
    raw_jobs: dict[str, Job] = {}
    for i, term in enumerate(terms, 1):
        if progress:
            progress(i, len(terms), term)
        for raw in search(term, pages, errors):
            job = to_job(raw)
            if job and job.slug not in raw_jobs:
                raw_jobs[job.slug] = job

    result = []
    for job in raw_jobs.values():
        if is_dev_job(job):
            score_junior(job)
            result.append(job)
    sort_jobs(result)
    return result


def sort_jobs(jobs: list[Job]) -> None:
    """Junior-ish first, then newest first."""
    jobs.sort(key=lambda j: (-(j.junior_score > 0), -(j.posted.timestamp() if j.posted else 0)))


# --------------------------------------------------------------------------- CLI

def load_seen(path: Path) -> set[str]:
    if path.exists():
        try:
            return set(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            pass
    return set()


def write_markdown(jobs: list[Job], path: Path) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    junior = [j for j in jobs if j.junior_score > 0]
    other = [j for j in jobs if j.junior_score <= 0]

    lines = [
        "# Software development jobs in Finland",
        "",
        f"Updated {now} · {len(jobs)} jobs · {len(junior)} junior-level · "
        f"{sum(j.new for j in jobs)} new since last run · Source: Duunitori",
        "",
    ]

    def table(section: list[Job]) -> None:
        lines.append("| | Posted | Job | Company | Location | Why junior? |")
        lines.append("|---|---|---|---|---|---|")
        for j in section:
            title = j.title.replace("|", "/")
            lines.append(
                f"| {'🆕' if j.new else ''} | {j.posted_str} | [{title}]({j.url}) | "
                f"{j.company.replace('|', '/')} | {j.city} | {'; '.join(j.reasons)} |"
            )
        lines.append("")

    lines += [f"## Junior-level jobs ({len(junior)})", ""]
    if junior:
        table(junior)
    else:
        lines += ["_None found._", ""]
    if other:
        lines += [f"## Other developer jobs ({len(other)})", ""]
        table(other)

    path.write_text("\n".join(lines), encoding="utf-8")


def write_csv(jobs: list[Job], path: Path) -> None:
    # utf-8-sig so Excel opens ä/ö correctly
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["new", "posted", "job", "company", "location", "junior_score", "reasons", "link"])
        for j in jobs:
            w.writerow([
                "x" if j.new else "", j.posted_str, j.title, j.company, j.city,
                j.junior_score, "; ".join(j.reasons), j.url,
            ])


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    p = argparse.ArgumentParser(description="Collect Finnish software developer jobs from Duunitori.")
    p.add_argument("--pages", type=int, default=DEFAULT_PAGES, help="pages per search term (20 jobs/page)")
    p.add_argument("--junior-only", action="store_true", help="keep only junior-level jobs")
    p.add_argument("--include-senior", action="store_true", help="keep senior/lead jobs")
    p.add_argument("--city", action="append", default=[], help="limit to a city (repeatable)")
    p.add_argument("--term", action="append", default=[], help="extra search term (repeatable)")
    p.add_argument("--out", default="jobs", help="output file name without extension")
    args = p.parse_args()

    base = Path(__file__).resolve().parent
    seen_path = base / ".seen_jobs.json"
    seen = load_seen(seen_path)

    def progress(i: int, n: int, term: str) -> None:
        print(f"[{i}/{n}] Searching: {term}")

    jobs = collect_jobs(DEFAULT_TERMS + args.term, args.pages, progress)
    cities = {c.lower() for c in args.city}
    result = []
    for job in jobs:
        if cities and job.city.lower() not in cities:
            continue
        if job.senior and not args.include_senior:
            continue
        if args.junior_only and job.junior_score <= 0:
            continue
        job.new = bool(seen) and job.slug not in seen
        result.append(job)

    md_path, csv_path = base / f"{args.out}.md", base / f"{args.out}.csv"
    write_markdown(result, md_path)
    write_csv(result, csv_path)
    seen_path.write_text(json.dumps(sorted(seen | {j.slug for j in jobs})), encoding="utf-8")

    junior = [j for j in result if j.junior_score > 0]
    print(f"\n{len(result)} developer jobs, {len(junior)} junior-level.")
    for j in junior[:15]:
        flag = "NEW " if j.new else ""
        print(f"  {flag}{j.posted_str}  {j.title} – {j.company} ({j.city})\n      {j.url}")
    print(f"\nFull list: {md_path}\n           {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
