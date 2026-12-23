#!/usr/bin/env python3
"""Automated GitHub profile updater for Orlando Mo Chen (@codeuserbelike).

Pure Python standard library (zero third-party dependencies).
Fetches live repository, language, workflow, and recent public event metadata
from the GitHub REST API, generates matching deep-ocean SVG cards in
``assets/generated/``, and updates the bounded ``<!--recent:start-->`` ...
``<!--recent:end-->`` tables in both ``README.md`` and ``README.en.md``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

DEFAULT_USER = "codeuserbelike"
API_BASE = "https://api.github.com"
USER_AGENT = "codeuserbelike-profile-updater/1.0"
RECENT_START_MARKER = "<!--recent:start-->"
RECENT_END_MARKER = "<!--recent:end-->"
MAX_RECENT_REPOS = 6
TOP_LANGUAGES_LIMIT = 5

# Dark-mode-vibrant palette harmonized with Orlando's #0b1120 / #38bdf8 / #10b981 theme
LANGUAGE_COLORS: dict[str, str] = {
    "Python": "#38bdf8",
    "TypeScript": "#3b82f6",
    "Java": "#f59e0b",
    "JavaScript": "#facc15",
    "Vue": "#10b981",
    "HTML": "#fb7185",
    "CSS": "#a78bfa",
    "SCSS": "#c084fc",
    "Jupyter Notebook": "#fb923c",
    "HCL": "#8b5cf6",
    "SQL": "#14b8a6",
    "PLpgSQL": "#14b8a6",
    "Shell": "#34d399",
    "PowerShell": "#0ea5e9",
    "Dockerfile": "#22d3ee",
    "C#": "#a3e635",
    "C++": "#f472b6",
    "Go": "#06b6d4",
    "Rust": "#fdba74",
    "Other": "#64748b",
    "Otros": "#64748b",
}

DISPLAY_LANGUAGE_NAMES: dict[str, str] = {
    "Jupyter Notebook": "Jupyter",
}

FALLBACK_PALETTE: tuple[str, ...] = (
    "#22d3ee",
    "#818cf8",
    "#f472b6",
    "#4ade80",
    "#fb923c",
    "#94a3b8",
)

CI_HINT_TOPICS: frozenset[str] = frozenset(
    {
        "ci",
        "ci-cd",
        "cicd",
        "github-actions",
        "devsecops",
        "docker",
        "kubernetes",
        "terraform",
        "pytest",
        "vitest",
    }
)


@dataclass(frozen=True)
class LanguageShare:
    name: str
    bytes_count: int
    percentage: float
    color: str


@dataclass(frozen=True)
class RecentRepoActivity:
    name: str
    url: str
    language: str
    activity: str
    activity_en: str
    updated_date: str
    stars: int
    has_demo: bool


@dataclass(frozen=True)
class ProfileSnapshot:
    username: str
    public_repos: int
    owned_repos: int
    analyzed_repos: int
    active_ci_projects: int
    pages_demos: int
    total_stars: int
    total_forks: int
    total_languages: int
    top_language: str
    top_language_pct: float
    languages: tuple[LanguageShare, ...]
    recent_repos: tuple[RecentRepoActivity, ...]
    updated_date: str
    source_mode: str  # "live" | "offline-seed"


class GitHubClient:
    """Minimal stdlib GitHub REST client with rate-limit awareness."""

    def __init__(self, token: str | None = None, timeout: float = 12.0) -> None:
        self.token = (token or "").strip() or None
        self.timeout = timeout
        self.rate_limit_remaining: int | None = None
        self.request_count: int = 0

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def get_json(self, url: str) -> tuple[Any | None, dict[str, str]]:
        req = Request(url, headers=self._headers(), method="GET")
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                self.request_count += 1
                headers = {k.lower(): v for k, v in resp.headers.items()}
                remaining = headers.get("x-ratelimit-remaining")
                if remaining is not None and remaining.isdigit():
                    self.rate_limit_remaining = int(remaining)
                raw = resp.read().decode("utf-8")
                return json.loads(raw), headers
        except HTTPError as exc:
            headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            remaining = headers.get("x-ratelimit-remaining")
            if remaining is not None and remaining.isdigit():
                self.rate_limit_remaining = int(remaining)
            if exc.code in (403, 429):
                self.rate_limit_remaining = 0
            return None, headers
        except (URLError, TimeoutError, json.JSONDecodeError, OSError):
            return None, {}

    def fetch_owned_repos(self, username: str) -> list[dict[str, Any]] | None:
        all_repos: list[dict[str, Any]] = []
        for page in range(1, 6):
            params = urlencode(
                {
                    "per_page": 100,
                    "type": "owner",
                    "sort": "pushed",
                    "page": page,
                }
            )
            url = f"{API_BASE}/users/{username}/repos?{params}"
            data, _ = self.get_json(url)
            if not isinstance(data, list):
                return all_repos if all_repos else None
            all_repos.extend(data)
            if len(data) < 100:
                break
        return all_repos

    def fetch_public_events(self, username: str) -> list[dict[str, Any]]:
        url = f"{API_BASE}/users/{username}/events/public?per_page=50"
        data, _ = self.get_json(url)
        return data if isinstance(data, list) else []

    def fetch_repo_languages(
        self,
        repos: list[dict[str, Any]],
        username: str,
        max_fetches: int = 45,
    ) -> dict[str, dict[str, int]]:
        results: dict[str, dict[str, int]] = {}
        fetches = 0
        for repo in repos:
            name = str(repo.get("name", ""))
            if not name or repo.get("fork") or name.lower() == username.lower():
                continue
            lang_url = repo.get("languages_url")
            has_code = int(repo.get("size") or 0) > 0
            can_call = (
                bool(lang_url)
                and has_code
                and fetches < max_fetches
                and (self.rate_limit_remaining is None or self.rate_limit_remaining > 3)
            )
            if can_call:
                data, _ = self.get_json(str(lang_url))
                fetches += 1
                if isinstance(data, dict) and data:
                    results[name] = {
                        str(k): int(v) for k, v in data.items() if isinstance(v, (int, float)) and v > 0
                    }
                    continue
            # Graceful fallback to primary language + repo size (KB -> bytes)
            primary = repo.get("language")
            if primary:
                size_kb = max(int(repo.get("size") or 1), 1)
                results[name] = {str(primary): size_kb * 1024}
        return results

    def count_active_ci_projects(
        self,
        repos: list[dict[str, Any]],
        username: str,
        max_fetches: int = 45,
    ) -> int:
        ci_count = 0
        fetches = 0
        for repo in repos:
            name = str(repo.get("name", ""))
            if not name or repo.get("fork"):
                continue
            can_call = (
                fetches < max_fetches
                and (
                    self.token is not None
                    or self.rate_limit_remaining is None
                    or self.rate_limit_remaining > 2
                )
            )
            probed = False
            if can_call:
                url = f"{API_BASE}/repos/{username}/{name}/actions/workflows?per_page=5"
                data, _ = self.get_json(url)
                fetches += 1
                if isinstance(data, dict) and "total_count" in data:
                    probed = True
                    workflows = data.get("workflows") or []
                    has_active = any(
                        isinstance(w, dict) and w.get("state") == "active"
                        for w in workflows
                    )
                    if has_active or int(data.get("total_count") or 0) > 0:
                        ci_count += 1
            if not probed:
                topics = {str(t).lower() for t in (repo.get("topics") or [])}
                if repo.get("has_pages") or bool(topics & CI_HINT_TOPICS):
                    ci_count += 1
        return ci_count


def _parse_iso_date(iso_str: str | None) -> str:
    if not iso_str:
        return "—"
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", str(iso_str).strip())
    return match.group(1) if match else "—"


def _clean_text(text: str, max_len: int = 76) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "").strip())
    # Neutralize characters that break GitHub Markdown tables
    collapsed = collapsed.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip(" ,;:-") + "…"


def _language_color(lang: str, idx: int) -> str:
    if lang in LANGUAGE_COLORS:
        return LANGUAGE_COLORS[lang]
    return FALLBACK_PALETTE[idx % len(FALLBACK_PALETTE)]


def _extract_event_activity(
    events: list[dict[str, Any]],
    username: str,
) -> dict[str, tuple[str, str, str, str]]:
    """Map lowercase repo name -> (kind, es_activity, en_activity, event_date)."""
    latest: dict[str, tuple[str, str, str, str]] = {}
    prefix = f"{username.lower()}/"
    for ev in events:
        repo_info = ev.get("repo") or {}
        full_name = str(repo_info.get("name") or "").lower()
        if not full_name.startswith(prefix):
            continue
        repo_key = full_name[len(prefix) :]
        if repo_key in latest:
            continue

        ev_type = str(ev.get("type") or "")
        payload = ev.get("payload") or {}
        ev_date = _parse_iso_date(ev.get("created_at"))

        if ev_type == "PushEvent":
            commits = payload.get("commits") or []
            if commits and isinstance(commits[-1], dict):
                msg = str(commits[-1].get("message") or "").splitlines()[0].strip()
                if msg:
                    cleaned = _clean_text(msg)
                    latest[repo_key] = ("push", f"`push` · {cleaned}", f"`push` · {cleaned}", ev_date)
                    continue
            ref = str(payload.get("ref") or "").replace("refs/heads/", "") or "main"
            latest[repo_key] = (
                "push-generic",
                f"`push` · Actualización en `{_clean_text(ref, 24)}`",
                f"`push` · Update on `{_clean_text(ref, 24)}`",
                ev_date,
            )
        elif ev_type == "PullRequestEvent":
            pr = payload.get("pull_request") or {}
            num = pr.get("number")
            title = _clean_text(str(pr.get("title") or "Pull request"), 64)
            label = f"`PR #{num}` · {title}" if num else f"`PR` · {title}"
            latest[repo_key] = ("pr", label, label, ev_date)
        elif ev_type == "ReleaseEvent":
            rel = payload.get("release") or {}
            tag = _clean_text(str(rel.get("tag_name") or "release"), 24)
            raw_rel_name = str(rel.get("name") or "").strip()
            # Strip redundant leading tag prefix like "v1.0.0 — Title" or "v1.0.0: Title"
            stripped_rel = re.sub(
                r"^" + re.escape(tag) + r"\s*[\-—–:|·]+\s*",
                "",
                raw_rel_name,
                flags=re.IGNORECASE,
            ).strip()
            rel_name = _clean_text(stripped_rel, 64)
            if rel_name and rel_name.lower() not in {tag.lower(), f"release {tag.lower()}"}:
                latest[repo_key] = (
                    "release-named",
                    f"`{tag}` · {rel_name}",
                    f"`{tag}` · {rel_name}",
                    ev_date,
                )
            else:
                latest[repo_key] = (
                    "release",
                    f"`{tag}`",
                    f"`{tag}`",
                    ev_date,
                )
        elif ev_type == "CreateEvent":
            ref_type = str(payload.get("ref_type") or "repository")
            ref = str(payload.get("ref") or "")
            if ref_type == "repository":
                latest[repo_key] = (
                    "create-repo",
                    "`new` · Repositorio inicializado",
                    "`new` · Repository initialized",
                    ev_date,
                )
            else:
                latest[repo_key] = (
                    "create-ref",
                    f"`create` · {ref_type} `{_clean_text(ref, 32)}`",
                    f"`create` · {ref_type} `{_clean_text(ref, 32)}`",
                    ev_date,
                )
        elif ev_type == "IssuesEvent":
            issue = payload.get("issue") or {}
            num = issue.get("number")
            title = _clean_text(str(issue.get("title") or "Issue"), 64)
            label = f"`issue #{num}` · {title}" if num else f"`issue` · {title}"
            latest[repo_key] = ("issue", label, label, ev_date)
    return latest


def aggregate_stats(
    username: str,
    repos: list[dict[str, Any]],
    events: list[dict[str, Any]],
    language_bytes_by_repo: dict[str, dict[str, int]],
    active_ci_projects: int,
    now: datetime | None = None,
    source_mode: str = "live",
) -> ProfileSnapshot:
    """Pure aggregation function turning API payloads into a typed ProfileSnapshot."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    updated_date = now_utc.strftime("%Y-%m-%d")

    public_repos = len(repos)
    owned_non_fork = [r for r in repos if not r.get("fork")]
    owned_count = len(owned_non_fork)
    pages_demos = sum(1 for r in owned_non_fork if r.get("has_pages"))
    total_stars = sum(int(r.get("stargazers_count") or 0) for r in repos)
    total_forks = sum(int(r.get("forks_count") or 0) for r in repos)

    # Aggregate language byte totals across non-fork, non-profile repos
    lang_totals: dict[str, int] = {}
    analyzed_repos = 0
    for repo_langs in language_bytes_by_repo.values():
        if repo_langs:
            analyzed_repos += 1
        for lang_name, byte_count in repo_langs.items():
            if byte_count > 0:
                lang_totals[lang_name] = lang_totals.get(lang_name, 0) + int(byte_count)

    # Fallback if language_bytes_by_repo was empty
    if not lang_totals:
        for repo in owned_non_fork:
            name = str(repo.get("name", ""))
            if name.lower() == username.lower():
                continue
            lang_name = repo.get("language")
            if lang_name:
                analyzed_repos += 1
                size_kb = max(int(repo.get("size") or 1), 1)
                lang_totals[str(lang_name)] = lang_totals.get(str(lang_name), 0) + size_kb * 1024

    sorted_langs = sorted(lang_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    total_bytes = sum(v for _, v in sorted_langs) or 1
    total_languages = len(sorted_langs)

    top_items = sorted_langs[:TOP_LANGUAGES_LIMIT]
    other_bytes = sum(v for _, v in sorted_langs[TOP_LANGUAGES_LIMIT:])

    shares: list[LanguageShare] = []
    for idx, (lang_name, b_count) in enumerate(top_items):
        pct = round((b_count / total_bytes) * 100.0, 1)
        shares.append(
            LanguageShare(
                name=lang_name,
                bytes_count=b_count,
                percentage=pct,
                color=_language_color(lang_name, idx),
            )
        )
    if other_bytes > 0:
        other_pct = round((other_bytes / total_bytes) * 100.0, 1)
        if other_pct >= 0.1:
            shares.append(
                LanguageShare(
                    name="Other",
                    bytes_count=other_bytes,
                    percentage=other_pct,
                    color=LANGUAGE_COLORS["Other"],
                )
            )

    if shares:
        top_language = shares[0].name
        top_language_pct = shares[0].percentage
    else:
        top_language = "Python"
        top_language_pct = 100.0

    # Recent activity: top 6 non-profile owned repos sorted by pushed_at desc
    event_map = _extract_event_activity(events, username)
    candidates = [
        r
        for r in owned_non_fork
        if str(r.get("name") or "").lower() != username.lower() and not r.get("archived")
    ]
    candidates.sort(key=lambda r: str(r.get("pushed_at") or ""), reverse=True)

    recent_list: list[RecentRepoActivity] = []
    for repo in candidates[:MAX_RECENT_REPOS]:
        name = str(repo.get("name") or "")
        url = str(repo.get("html_url") or f"https://github.com/{username}/{name}")
        language = str(repo.get("language") or "Markdown")
        pushed_date = _parse_iso_date(repo.get("pushed_at"))
        stars = int(repo.get("stargazers_count") or 0)
        has_demo = bool(repo.get("has_pages") or repo.get("homepage"))
        desc = _clean_text(str(repo.get("description") or ""), 76)

        ev_hit = event_map.get(name.lower())
        if ev_hit is not None:
            ev_kind, act_es, act_en, ev_date = ev_hit
            best_date = max(pushed_date, ev_date) if ev_date != "—" and pushed_date != "—" else pushed_date
            if ev_kind == "release":
                if desc:
                    act_es = f"{act_es} · {desc}"
                    act_en = f"{act_en} · {desc}"
                else:
                    act_es = f"`release` · Versión {act_es.strip('`')}"
                    act_en = f"`release` · Version {act_en.strip('`')}"
            elif ev_kind in ("create-repo", "push-generic") and desc:
                badge = "`new`" if ev_kind == "create-repo" else "`push`"
                act_es = f"{badge} · {desc}"
                act_en = f"{badge} · {desc}"
        else:
            best_date = pushed_date
            if desc:
                act_es = desc
                act_en = desc
            else:
                act_es = "Actualización reciente de repositorio"
                act_en = "Recent repository update"

        recent_list.append(
            RecentRepoActivity(
                name=name,
                url=url,
                language=language,
                activity=act_es,
                activity_en=act_en,
                updated_date=best_date,
                stars=stars,
                has_demo=has_demo,
            )
        )

    return ProfileSnapshot(
        username=username,
        public_repos=public_repos,
        owned_repos=owned_count,
        analyzed_repos=analyzed_repos or owned_count,
        active_ci_projects=active_ci_projects,
        pages_demos=pages_demos,
        total_stars=total_stars,
        total_forks=total_forks,
        total_languages=total_languages,
        top_language=top_language,
        top_language_pct=top_language_pct,
        languages=tuple(shares),
        recent_repos=tuple(recent_list),
        updated_date=updated_date,
        source_mode=source_mode,
    )


def render_stats_svg(snapshot: ProfileSnapshot, lang: str = "es") -> str:
    """Render a crisp 440x185 deep-ocean GitHub stats SVG card."""
    is_es = lang.lower() == "es"
    title = "// estadísticas de github" if is_es else "// github statistics"
    lbl_repos = "Repos públicos" if is_es else "Public Repos"
    lbl_ci = "Proyectos con CI" if is_es else "Active CI Projects"
    lbl_top_lang = "Lenguaje principal" if is_es else "Top Language"
    lbl_stars_forks = "Estrellas · Forks" if is_es else "Stars · Forks"
    lbl_updated = f"Actualizado: {snapshot.updated_date}" if is_es else f"Last updated: {snapshot.updated_date}"

    ci_pct = round((snapshot.active_ci_projects / max(snapshot.owned_repos, 1)) * 100)
    sub_repos = (
        f"{snapshot.pages_demos} demos"
        if snapshot.pages_demos > 0
        else (f"{snapshot.owned_repos} propios" if is_es else f"{snapshot.owned_repos} owned")
    )
    sub_ci = f"{ci_pct}% CI"
    sub_lang = f"{snapshot.top_language_pct:.1f}%"
    sub_stars = f"{snapshot.total_languages} leng." if is_es else f"{snapshot.total_languages} langs"

    top_lang_display = snapshot.top_language
    if len(top_lang_display) > 13:
        top_lang_display = top_lang_display[:12] + "…"
    top_lang_size = "15" if len(top_lang_display) >= 10 else "17"

    handle = xml_escape(f"@{snapshot.username}")
    stars_forks_val = f"{snapshot.total_stars} · {snapshot.total_forks}"

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="440" height="185" viewBox="0 0 440 185" role="img" aria-label="{xml_escape(title)}">
  <defs>
    <linearGradient id="bgStats" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#0b1120"/>
      <stop offset="58%" stop-color="#0f172a"/>
      <stop offset="100%" stop-color="#082f49"/>
    </linearGradient>
    <linearGradient id="accentStats" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="55%" stop-color="#10b981"/>
      <stop offset="100%" stop-color="#34d399"/>
    </linearGradient>
    <pattern id="gridStats" width="24" height="24" patternUnits="userSpaceOnUse">
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#1e293b" stroke-width="0.7"/>
    </pattern>
  </defs>

  <rect width="440" height="185" rx="14" fill="url(#bgStats)"/>
  <rect width="440" height="185" rx="14" fill="url(#gridStats)" opacity="0.48"/>
  <rect x="0.75" y="0.75" width="438.5" height="183.5" rx="13.25" fill="none" stroke="#1e293b" stroke-width="1.5"/>

  <!-- Header -->
  <text x="20" y="28" font-family="Consolas, Menlo, monospace" font-size="11.5" font-weight="700" fill="#38bdf8">{xml_escape(title)}</text>
  <rect x="310" y="13" width="110" height="20" rx="10" fill="#0c4a6e" fill-opacity="0.55" stroke="#0284c7" stroke-opacity="0.55"/>
  <text x="365" y="26.5" text-anchor="middle" font-family="Consolas, Menlo, monospace" font-size="10" fill="#bae6fd">{handle}</text>

  <rect x="20" y="40" width="400" height="1" fill="#1e293b"/>
  <rect x="20" y="39.5" width="108" height="2.2" rx="1.1" fill="url(#accentStats)"/>

  <!-- KPI 1: Public Repos -->
  <g transform="translate(20, 51)">
    <rect width="194" height="48" rx="9" fill="#0f172a" fill-opacity="0.88" stroke="#1e293b" stroke-width="1"/>
    <rect x="0" y="10" width="3.5" height="28" rx="1.75" fill="#38bdf8"/>
    <text x="14" y="18" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="10.5" fill="#94a3b8">{xml_escape(lbl_repos)}</text>
    <text x="14" y="39" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="18" font-weight="800" fill="#f8fafc">{snapshot.public_repos}</text>
    <text x="182" y="37" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="10" fill="#38bdf8">{xml_escape(sub_repos)}</text>
  </g>

  <!-- KPI 2: Active CI Projects -->
  <g transform="translate(226, 51)">
    <rect width="194" height="48" rx="9" fill="#0f172a" fill-opacity="0.88" stroke="#1e293b" stroke-width="1"/>
    <rect x="0" y="10" width="3.5" height="28" rx="1.75" fill="#10b981"/>
    <text x="14" y="18" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="10.5" fill="#94a3b8">{xml_escape(lbl_ci)}</text>
    <text x="14" y="39" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="18" font-weight="800" fill="#f8fafc">{snapshot.active_ci_projects}</text>
    <text x="182" y="37" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="10" fill="#34d399">{xml_escape(sub_ci)}</text>
  </g>

  <!-- KPI 3: Top Language -->
  <g transform="translate(20, 107)">
    <rect width="194" height="48" rx="9" fill="#0f172a" fill-opacity="0.88" stroke="#1e293b" stroke-width="1"/>
    <rect x="0" y="10" width="3.5" height="28" rx="1.75" fill="#14b8a6"/>
    <text x="14" y="18" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="10.5" fill="#94a3b8">{xml_escape(lbl_top_lang)}</text>
    <text x="14" y="39" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="{top_lang_size}" font-weight="800" fill="#f8fafc">{xml_escape(top_lang_display)}</text>
    <text x="182" y="37" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="10" fill="#2dd4bf">{xml_escape(sub_lang)}</text>
  </g>

  <!-- KPI 4: Stars & Forks -->
  <g transform="translate(226, 107)">
    <rect width="194" height="48" rx="9" fill="#0f172a" fill-opacity="0.88" stroke="#1e293b" stroke-width="1"/>
    <rect x="0" y="10" width="3.5" height="28" rx="1.75" fill="#0ea5e9"/>
    <text x="14" y="18" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="10.5" fill="#94a3b8">{xml_escape(lbl_stars_forks)}</text>
    <text x="14" y="39" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="18" font-weight="800" fill="#f8fafc">{xml_escape(stars_forks_val)}</text>
    <text x="182" y="37" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="10" fill="#7dd3fc">{xml_escape(sub_stars)}</text>
  </g>

  <!-- Footer -->
  <circle cx="25" cy="170.5" r="3" fill="#10b981"/>
  <text x="34" y="174" font-family="Consolas, Menlo, monospace" font-size="10" fill="#94a3b8">{xml_escape(lbl_updated)}</text>
  <text x="420" y="174" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="9.5" fill="#64748b">github actions · auto</text>
</svg>
"""
    return svg


def render_languages_svg(snapshot: ProfileSnapshot, lang: str = "es") -> str:
    """Render a crisp 440x185 deep-ocean top languages SVG card."""
    is_es = lang.lower() == "es"
    title = "// lenguajes principales" if is_es else "// top languages"
    pill_text = "top 5 · código" if is_es else "top 5 · codebase"
    footer_left = (
        f"Basado en {snapshot.analyzed_repos} repos analizados"
        if is_es
        else f"Based on {snapshot.analyzed_repos} analyzed repos"
    )

    items = list(snapshot.languages)
    if not items:
        items = [LanguageShare(name="Python", bytes_count=1, percentage=100.0, color="#38bdf8")]

    # Build multi-segment horizontal stacked bar inside width=400
    bar_x = 20.0
    bar_w = 400.0
    total_pct = sum(item.percentage for item in items) or 100.0

    # Guarantee visible minimum slice width (4px) while summing cleanly to 400px
    raw_widths = [max((item.percentage / total_pct) * bar_w, 4.0) for item in items]
    scale = bar_w / sum(raw_widths)
    widths = [w * scale for w in raw_widths]

    bar_segments: list[str] = []
    cursor_x = bar_x
    for idx, (item, seg_w) in enumerate(zip(items, widths)):
        is_last = idx == len(items) - 1
        actual_w = (bar_x + bar_w - cursor_x) if is_last else max(seg_w - 1.5, 2.0)
        bar_segments.append(
            f'    <rect x="{cursor_x:.2f}" y="52" width="{actual_w:.2f}" height="13" fill="{xml_escape(item.color)}"/>'
        )
        cursor_x += seg_w

    # 2 columns x 3 rows legend (up to 6 items: top 5 + optional Other)
    legend_rows: list[str] = []
    for idx, item in enumerate(items[:6]):
        col = idx % 2
        row = idx // 2
        x = 20 if col == 0 else 226
        y = 77 + row * 27
        display_name = (
            "Otros"
            if (is_es and item.name == "Other")
            else DISPLAY_LANGUAGE_NAMES.get(item.name, item.name)
        )
        if len(display_name) > 15:
            display_name = display_name[:14] + "…"
        pct_str = f"{item.percentage:.1f}%"
        legend_rows.append(
            f"""  <g transform="translate({x}, {y})">
    <rect width="194" height="22" rx="6" fill="#0f172a" fill-opacity="0.78" stroke="#1e293b" stroke-width="0.9"/>
    <circle cx="12" cy="11" r="4" fill="{xml_escape(item.color)}"/>
    <text x="23" y="14.5" font-family="Segoe UI, Ubuntu, Helvetica, Arial, sans-serif" font-size="11" font-weight="600" fill="#e2e8f0">{xml_escape(display_name)}</text>
    <text x="184" y="14.5" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="10.5" fill="#94a3b8">{xml_escape(pct_str)}</text>
  </g>"""
        )

    bar_xml = "\n".join(bar_segments)
    legend_xml = "\n".join(legend_rows)

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="440" height="185" viewBox="0 0 440 185" role="img" aria-label="{xml_escape(title)}">
  <defs>
    <linearGradient id="bgLangs" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#0b1120"/>
      <stop offset="58%" stop-color="#0f172a"/>
      <stop offset="100%" stop-color="#082f49"/>
    </linearGradient>
    <linearGradient id="accentLangs" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="55%" stop-color="#10b981"/>
      <stop offset="100%" stop-color="#34d399"/>
    </linearGradient>
    <pattern id="gridLangs" width="24" height="24" patternUnits="userSpaceOnUse">
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#1e293b" stroke-width="0.7"/>
    </pattern>
    <clipPath id="langBarClip">
      <rect x="20" y="52" width="400" height="13" rx="6.5"/>
    </clipPath>
  </defs>

  <rect width="440" height="185" rx="14" fill="url(#bgLangs)"/>
  <rect width="440" height="185" rx="14" fill="url(#gridLangs)" opacity="0.48"/>
  <rect x="0.75" y="0.75" width="438.5" height="183.5" rx="13.25" fill="none" stroke="#1e293b" stroke-width="1.5"/>

  <!-- Header -->
  <text x="20" y="28" font-family="Consolas, Menlo, monospace" font-size="11.5" font-weight="700" fill="#38bdf8">{xml_escape(title)}</text>
  <rect x="310" y="13" width="110" height="20" rx="10" fill="#064e3b" fill-opacity="0.55" stroke="#059669" stroke-opacity="0.55"/>
  <text x="365" y="26.5" text-anchor="middle" font-family="Consolas, Menlo, monospace" font-size="10" fill="#a7f3d0">{xml_escape(pill_text)}</text>

  <rect x="20" y="40" width="400" height="1" fill="#1e293b"/>
  <rect x="20" y="39.5" width="108" height="2.2" rx="1.1" fill="url(#accentLangs)"/>

  <!-- Stacked Language Bar -->
  <rect x="20" y="52" width="400" height="13" rx="6.5" fill="#1e293b"/>
  <g clip-path="url(#langBarClip)">
{bar_xml}
  </g>

  <!-- Top Languages Legend -->
{legend_xml}

  <!-- Footer -->
  <circle cx="25" cy="170.5" r="3" fill="#38bdf8"/>
  <text x="34" y="174" font-family="Consolas, Menlo, monospace" font-size="10" fill="#94a3b8">{xml_escape(footer_left)}</text>
  <text x="420" y="174" text-anchor="end" font-family="Consolas, Menlo, monospace" font-size="9.5" fill="#64748b">github languages api</text>
</svg>
"""
    return svg


def render_recent_table(snapshot: ProfileSnapshot, lang: str = "es") -> str:
    """Render the Markdown recent activity table placed between bounded markers."""
    is_es = lang.lower() == "es"
    if is_es:
        header = "| Repositorio | Última actividad | Actualizado |\n|---|---|:-:|"
    else:
        header = "| Repository | Latest activity | Updated |\n|---|---|:-:|"

    rows: list[str] = [header]
    for item in snapshot.recent_repos:
        sub_parts = [f"`{item.language}`"]
        if item.stars > 0:
            sub_parts.append(f"★ {item.stars}")
        sub_line = " · ".join(sub_parts)
        repo_cell = f"[**{item.name}**]({item.url})<br/><sub>{sub_line}</sub>"
        act_cell = item.activity if is_es else item.activity_en
        date_cell = f"`{item.updated_date}`"
        rows.append(f"| {repo_cell} | {act_cell} | {date_cell} |")

    if len(rows) == 1:
        empty_msg = "Sin actividad reciente disponible." if is_es else "No recent activity available."
        rows.append(f"| — | {empty_msg} | `{snapshot.updated_date}` |")

    footer = (
        f"<sub>Sincronizado automáticamente vía GitHub Actions · {snapshot.updated_date}</sub>"
        if is_es
        else f"<sub>Automatically synced via GitHub Actions · {snapshot.updated_date}</sub>"
    )
    return "\n".join(rows) + "\n\n" + footer


def replace_bounded_section(
    content: str,
    start_marker: str,
    end_marker: str,
    replacement: str,
) -> str:
    """Replace content strictly between start_marker and end_marker, preserving line endings."""
    eol = "\r\n" if "\r\n" in content else "\n"
    normalized_replacement = replacement.replace("\r\n", "\n").replace("\n", eol)
    pattern = re.compile(
        re.escape(start_marker) + r".*?" + re.escape(end_marker),
        flags=re.DOTALL,
    )
    if not pattern.search(content):
        raise ValueError(f"Markers {start_marker!r} ... {end_marker!r} not found.")
    block = f"{start_marker}{eol}{normalized_replacement}{eol}{end_marker}"
    return pattern.sub(lambda _: block, content, count=1)


def validate_svg_xml(svg_text: str) -> None:
    """Ensure the generated SVG string is strictly well-formed XML."""
    root = ET.fromstring(svg_text)
    if not root.tag.endswith("svg"):
        raise ValueError(f"Unexpected SVG root tag: {root.tag}")


def build_offline_seed_data(username: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], int]:
    """Deterministic fallback dataset used when --offline-seed is passed or API is unreachable."""
    seed_repos: list[dict[str, Any]] = [
        {
            "name": "matriz-mitre-attack-react",
            "html_url": f"https://github.com/{username}/matriz-mitre-attack-react",
            "description": "Matriz MITRE ATT&CK interactiva con simulación de brechas y playbooks SOC",
            "language": "TypeScript",
            "stargazers_count": 0,
            "forks_count": 0,
            "size": 420,
            "fork": False,
            "archived": False,
            "has_pages": True,
            "pushed_at": "2026-04-15T18:00:00Z",
        },
        {
            "name": "consola-ciberseguridad-react",
            "html_url": f"https://github.com/{username}/consola-ciberseguridad-react",
            "description": "Consola AppSec 100% en navegador: entropía, JWT, headers OWASP y CSP",
            "language": "TypeScript",
            "stargazers_count": 0,
            "forks_count": 0,
            "size": 380,
            "fork": False,
            "archived": False,
            "has_pages": True,
            "pushed_at": "2026-04-14T16:30:00Z",
        },
        {
            "name": "simulador-firewall-waf-python",
            "html_url": f"https://github.com/{username}/simulador-firewall-waf-python",
            "description": "Mini-WAF ASGI en FastAPI con Rate Limiter Token Bucket y reglas OWASP",
            "language": "Python",
            "stargazers_count": 0,
            "forks_count": 0,
            "size": 240,
            "fork": False,
            "archived": False,
            "has_pages": False,
            "pushed_at": "2026-04-13T14:00:00Z",
        },
        {
            "name": "data-warehouse-bancario-sql",
            "html_url": f"https://github.com/{username}/data-warehouse-bancario-sql",
            "description": "Data Warehouse Kimball con SCD Tipo 2 y carga incremental idempotente",
            "language": "Python",
            "stargazers_count": 0,
            "forks_count": 0,
            "size": 310,
            "fork": False,
            "archived": False,
            "has_pages": False,
            "pushed_at": "2026-04-12T12:00:00Z",
        },
        {
            "name": "api-billetera-digital",
            "html_url": f"https://github.com/{username}/api-billetera-digital",
            "description": "API REST transaccional con Java 21, Spring Boot, JWT, Flyway y Docker",
            "language": "Java",
            "stargazers_count": 0,
            "forks_count": 0,
            "size": 290,
            "fork": False,
            "archived": False,
            "has_pages": False,
            "pushed_at": "2026-04-11T10:00:00Z",
        },
        {
            "name": "dashboard-financiero-react",
            "html_url": f"https://github.com/{username}/dashboard-financiero-react",
            "description": "Dashboard ejecutivo de KPIs bancarios, SLA por canal y alertas de riesgo",
            "language": "TypeScript",
            "stargazers_count": 0,
            "forks_count": 0,
            "size": 350,
            "fork": False,
            "archived": False,
            "has_pages": True,
            "pushed_at": "2026-04-10T09:00:00Z",
        },
    ]
    seed_langs: dict[str, dict[str, int]] = {
        "simulador-firewall-waf-python": {"Python": 520_000},
        "data-warehouse-bancario-sql": {"Python": 310_000, "SQL": 65_000},
        "matriz-mitre-attack-react": {"TypeScript": 260_000, "CSS": 38_000, "HTML": 14_000},
        "api-billetera-digital": {"Java": 145_000},
        "dashboard-financiero-react": {"JavaScript": 92_000, "Vue": 54_000},
    }
    return seed_repos, [], seed_langs, 6


def fetch_snapshot(
    username: str,
    token: str | None,
    offline_seed: bool = False,
) -> ProfileSnapshot:
    if offline_seed:
        repos, events, lang_bytes, ci_count = build_offline_seed_data(username)
        return aggregate_stats(
            username=username,
            repos=repos,
            events=events,
            language_bytes_by_repo=lang_bytes,
            active_ci_projects=ci_count,
            source_mode="offline-seed",
        )

    client = GitHubClient(token=token)
    repos = client.fetch_owned_repos(username)
    if not repos:
        print(
            "[warn] GitHub API unavailable or rate-limited; falling back to offline seed.",
            file=sys.stderr,
        )
        seed_repos, seed_events, seed_langs, seed_ci = build_offline_seed_data(username)
        return aggregate_stats(
            username=username,
            repos=seed_repos,
            events=seed_events,
            language_bytes_by_repo=seed_langs,
            active_ci_projects=seed_ci,
            source_mode="offline-seed",
        )

    events = client.fetch_public_events(username)
    lang_bytes = client.fetch_repo_languages(repos, username)
    ci_count = client.count_active_ci_projects(repos, username)
    return aggregate_stats(
        username=username,
        repos=repos,
        events=events,
        language_bytes_by_repo=lang_bytes,
        active_ci_projects=ci_count,
        source_mode="live",
    )


def update_profile_files(
    repo_root: Path,
    snapshot: ProfileSnapshot,
    dry_run: bool = False,
) -> dict[str, str]:
    """Generate all 4 SVGs, validate XML, and update both README files."""
    svgs: dict[str, str] = {
        "assets/generated/stats.es.svg": render_stats_svg(snapshot, lang="es"),
        "assets/generated/stats.en.svg": render_stats_svg(snapshot, lang="en"),
        "assets/generated/languages.es.svg": render_languages_svg(snapshot, lang="es"),
        "assets/generated/languages.en.svg": render_languages_svg(snapshot, lang="en"),
    }

    for rel_path, svg_content in svgs.items():
        validate_svg_xml(svg_content)

    readme_updates: dict[str, str] = {}
    for filename, lang in (("README.md", "es"), ("README.en.md", "en")):
        path = repo_root / filename
        if path.exists():
            original = path.read_text(encoding="utf-8")
            table_md = render_recent_table(snapshot, lang=lang)
            updated = replace_bounded_section(
                original,
                RECENT_START_MARKER,
                RECENT_END_MARKER,
                table_md,
            )
            readme_updates[filename] = updated

    if not dry_run:
        gen_dir = repo_root / "assets" / "generated"
        gen_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, svg_content in svgs.items():
            (repo_root / rel_path).write_text(svg_content, encoding="utf-8", newline="\n")
        for filename, updated_content in readme_updates.items():
            (repo_root / filename).write_text(updated_content, encoding="utf-8", newline="")

    return {**svgs, **readme_updates}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Update Orlando Mo Chen's GitHub profile SVGs and recent activity tables."
    )
    parser.add_argument(
        "--user",
        default=os.environ.get("GITHUB_REPOSITORY_OWNER", DEFAULT_USER) or DEFAULT_USER,
        help="GitHub username (defaults to GITHUB_REPOSITORY_OWNER or 'codeuserbelike').",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render and validate outputs without modifying files on disk.",
    )
    parser.add_argument(
        "--offline-seed",
        action="store_true",
        help="Skip live GitHub API calls and render deterministic offline seed data.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    snapshot = fetch_snapshot(
        username=args.user,
        token=token,
        offline_seed=args.offline_seed,
    )
    outputs = update_profile_files(
        repo_root=args.root,
        snapshot=snapshot,
        dry_run=args.dry_run,
    )

    mode_tag = "DRY-RUN" if args.dry_run else "UPDATED"
    langs_summary = ", ".join(f"{l.name} {l.percentage:.1f}%" for l in snapshot.languages)
    print(
        f"[{mode_tag}] @{snapshot.username} ({snapshot.source_mode}) | "
        f"repos={snapshot.public_repos} | ci={snapshot.active_ci_projects} | "
        f"stars={snapshot.total_stars} | forks={snapshot.total_forks} | "
        f"langs=[{langs_summary}] | recent={len(snapshot.recent_repos)} | "
        f"files={len(outputs)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
