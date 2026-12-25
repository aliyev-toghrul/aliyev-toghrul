#!/usr/bin/env python3
"""Generate self-hosted GitHub activity SVGs (dark + light) with zero external deps."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

USERNAME = os.environ.get("GITHUB_USERNAME", "aliyev-toghrul").strip()
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
OUT_DIR = Path(__file__).resolve().parent.parent / "profile-assets"

THEMES = {
    "dark": {
        "bg": "#0d1117",
        "border": "#30363d",
        "divider": "#21262d",
        "text": "#e6edf3",
        "muted": "#7d8590",
        "cell_stroke": "rgba(255,255,255,0.05)",
        "levels": ["#161b22", "#0e4429", "#006d32", "#26a641", "#39d353"],
    },
    "light": {
        "bg": "#ffffff",
        "border": "#d0d7de",
        "divider": "#d8dee4",
        "text": "#1f2328",
        "muted": "#656d76",
        "cell_stroke": "rgba(27,31,35,0.06)",
        "levels": ["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"],
    },
}

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    repositories(privacy: PUBLIC) {
      totalCount
    }
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
            contributionLevel
          }
        }
      }
    }
  }
}
"""

LEVEL_MAP = {
    "NONE": 0,
    "FIRST_QUARTILE": 1,
    "SECOND_QUARTILE": 2,
    "THIRD_QUARTILE": 3,
    "FOURTH_QUARTILE": 4,
}


def _request_with_retry(
    url: str,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    method: str = "GET",
    attempts: int = 3,
) -> str:
    req_headers = {"User-Agent": f"{USERNAME}-profile-svg"}
    if headers:
        req_headers.update(headers)
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < attempts:
                time.sleep(2**attempt)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < attempts:
                time.sleep(2**attempt)
                continue
            raise
    raise RuntimeError(f"Request failed for {url}: {last_err}")


def fetch_via_graphql(username: str, token: str) -> dict:
    payload = json.dumps({"query": GRAPHQL_QUERY, "variables": {"login": username}}).encode("utf-8")
    raw = _request_with_retry(
        "https://api.github.com/graphql",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        data=payload,
        method="POST",
    )
    body = json.loads(raw)
    if "errors" in body:
        raise RuntimeError(f"GraphQL error: {body['errors']}")
    user = body["data"]["user"]
    if not user:
        raise RuntimeError(f"GitHub user not found: {username}")
    cal = user["contributionsCollection"]["contributionCalendar"]
    days: list[tuple[str, int]] = []
    for week in cal["weeks"]:
        for day in week["contributionDays"]:
            level = LEVEL_MAP.get(day["contributionLevel"], 0)
            days.append((day["date"], level))
    days.sort(key=lambda item: item[0])
    return {
        "total_contributions": max(0, int(cal["totalContributions"])),
        "public_repos": max(0, int(user["repositories"]["totalCount"])),
        "days": days,
    }


def fetch_via_public_profile(username: str, token: str = "") -> dict:
    api_headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        api_headers["Authorization"] = f"Bearer {token}"
    user_json = json.loads(_request_with_retry(f"https://api.github.com/users/{username}", headers=api_headers))
    public_repos = max(0, int(user_json.get("public_repos", 0)))

    page_html = _request_with_retry(f"https://github.com/users/{username}/contributions")
    total_match = re.search(
        r"([0-9,]+)\s+contributions?\s+in\s+the\s+last\s+year",
        page_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not total_match:
        raise ValueError("Could not parse contribution total from GitHub HTML")
    total_contributions = max(0, int(total_match.group(1).replace(",", "")))

    raw_cells = re.findall(r'data-date="(\d{4}-\d{2}-\d{2})"[^>]*data-level="(\d)"', page_html)
    if not raw_cells:
        raw_cells = re.findall(r'data-level="(\d)"[^>]*data-date="(\d{4}-\d{2}-\d{2})"', page_html)
        raw_cells = [(d, lvl) for lvl, d in raw_cells]

    days = sorted({date_str: int(lvl) for date_str, lvl in raw_cells}.items(), key=lambda x: x[0])
    if len(days) < 300:
        raise ValueError(f"Parsed too few contribution days ({len(days)}) from GitHub HTML")
    if total_contributions == 0 and any(lvl > 0 for _, lvl in days):
        raise ValueError("Contribution total/grid mismatch in GitHub HTML")

    return {
        "total_contributions": total_contributions,
        "public_repos": public_repos,
        "days": days,
    }


def compute_stats(days: list[tuple[str, int]]) -> tuple[int, int, int]:
    active_days = sum(1 for _, lvl in days if lvl > 0)
    longest = 0
    run = 0
    for _, lvl in days:
        if lvl > 0:
            run += 1
            if run > longest:
                longest = run
        else:
            run = 0

    current = 0
    for idx in range(len(days) - 1, -1, -1):
        _, lvl = days[idx]
        if lvl > 0:
            current += 1
        elif idx == len(days) - 1:
            # Allow today to have 0 commits so far without breaking yesterday's streak
            continue
        else:
            break
    return active_days, longest, current


def build_weeks(days: list[tuple[str, int]]) -> list[list[tuple[dt.date, int] | None]]:
    if not days:
        return []
    parsed = [(dt.date.fromisoformat(d), lvl) for d, lvl in days]
    first_date = parsed[0][0]
    first_dow = (first_date.weekday() + 1) % 7  # Sun=0 .. Sat=6
    weeks: list[list[tuple[dt.date, int] | None]] = []
    current_week: list[tuple[dt.date, int] | None] = [None] * first_dow
    for date_obj, lvl in parsed:
        current_week.append((date_obj, lvl))
        if len(current_week) == 7:
            weeks.append(current_week)
            current_week = []
    if current_week:
        current_week.extend([None] * (7 - len(current_week)))
        weeks.append(current_week)
    return weeks[-53:]


def render_svg(data: dict, theme_name: str, updated_date: str) -> str:
    t = THEMES[theme_name]
    days = data["days"]
    weeks = build_weeks(days)
    active_days, longest_streak, current_streak = compute_stats(days)
    safe_user = html.escape(USERNAME, quote=True)

    width = 824
    height = 232
    pad_x = 24
    cell = 11
    gap = 3
    pitch = cell + gap
    grid_x = pad_x + 34
    grid_y = 98

    metrics = [
        (f"{data['total_contributions']:,}", "CONTRIBUTIONS"),
        (str(data["public_repos"]), "PUBLIC REPOS"),
        (f"{active_days}d", "ACTIVE DAYS"),
        (f"{longest_streak}d", "BEST STREAK"),
    ]
    if current_streak >= 3:
        metrics[2] = (f"{current_streak}d", "STREAK")

    metric_svg = []
    col_w = 112
    start_mx = width - pad_x - len(metrics) * col_w + 12
    for i, (val, label) in enumerate(metrics):
        mx = start_mx + i * col_w
        metric_svg.append(
            f'<text x="{mx}" y="35" fill="{t["text"]}" font-size="16" font-weight="700" '
            f'font-family="ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace">{val}</text>'
            f'<text x="{mx}" y="51" fill="{t["muted"]}" font-size="9" font-weight="600" '
            f'letter-spacing="0.8" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">{label}</text>'
        )

    month_svg = []
    last_month = None
    last_label_x = -100
    for w_idx, week in enumerate(weeks):
        first_valid = next((item for item in week if item is not None), None)
        if not first_valid:
            continue
        d_obj = first_valid[0]
        if d_obj.month != last_month:
            if w_idx == 0 and len(weeks) > 2:
                w2 = next((item for item in weeks[2] if item is not None), None)
                if w2 and w2[0].month != d_obj.month:
                    last_month = d_obj.month
                    continue
            x = grid_x + w_idx * pitch
            if x - last_label_x >= 28:
                month_svg.append(
                    f'<text x="{x}" y="{grid_y - 8}" fill="{t["muted"]}" font-size="10" '
                    f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">'
                    f'{d_obj.strftime("%b")}</text>'
                )
                last_label_x = x
            last_month = d_obj.month

    day_svg = []
    for row_idx, label in [(1, "Mon"), (3, "Wed"), (5, "Fri")]:
        y = grid_y + row_idx * pitch + 9
        day_svg.append(
            f'<text x="{pad_x}" y="{y}" fill="{t["muted"]}" font-size="10" '
            f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">{label}</text>'
        )

    rect_svg = []
    for w_idx, week in enumerate(weeks):
        x = grid_x + w_idx * pitch
        for r_idx, item in enumerate(week):
            if item is None:
                continue
            d_obj, lvl = item
            y = grid_y + r_idx * pitch
            fill = t["levels"][max(0, min(4, lvl))]
            rect_svg.append(
                f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" '
                f'fill="{fill}" stroke="{t["cell_stroke"]}" stroke-width="1">'
                f"<title>{d_obj.isoformat()}</title></rect>"
            )

    legend_y = 212
    legend_right = width - pad_x
    legend_parts = [
        f'<text x="{legend_right}" y="{legend_y}" text-anchor="end" fill="{t["muted"]}" font-size="10" '
        f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">More</text>'
    ]
    box_start_x = legend_right - 34 - 5 * 14
    legend_parts.append(
        f'<text x="{box_start_x - 6}" y="{legend_y}" text-anchor="end" fill="{t["muted"]}" font-size="10" '
        f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">Less</text>'
    )
    for lvl_idx, color in enumerate(t["levels"]):
        lx = box_start_x + lvl_idx * 14
        legend_parts.append(
            f'<rect x="{lx}" y="{legend_y - 9}" width="10" height="10" rx="2" '
            f'fill="{color}" stroke="{t["cell_stroke"]}" stroke-width="1"/>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="GitHub contribution activity for @{safe_user}">
  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" fill="{t["bg"]}" stroke="{t["border"]}" stroke-width="1"/>

  <text x="{pad_x}" y="33" fill="{t["text"]}" font-size="14" font-weight="600" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">Contribution Activity</text>
  <text x="{pad_x}" y="51" fill="{t["muted"]}" font-size="11" font-family="ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace">@{safe_user}</text>

  {"".join(metric_svg)}

  <line x1="{pad_x}" y1="68" x2="{width - pad_x}" y2="68" stroke="{t["divider"]}" stroke-width="1"/>

  {"".join(month_svg)}
  {"".join(day_svg)}
  {"".join(rect_svg)}

  <text x="{pad_x}" y="{legend_y}" fill="{t["muted"]}" font-size="10" font-family="ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace">Updated {updated_date} · self-hosted via GitHub Actions</text>
  {"".join(legend_parts)}
</svg>
"""


def write_svg_atomic(out_path: Path, svg_text: str) -> None:
    # Validate well-formed XML before ever touching the committed asset
    ET.fromstring(svg_text)
    tmp_path = out_path.with_suffix(".svg.tmp")
    tmp_path.write_text(svg_text, encoding="utf-8")
    os.replace(tmp_path, out_path)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Prefer public contributions page so private-contribution counts shown on profile match exactly.
    data = None
    try:
        data = fetch_via_public_profile(USERNAME, TOKEN)
    except Exception as exc:
        print(f"Public fetch failed ({exc}), falling back to GraphQL", file=sys.stderr)

    if data is None:
        if TOKEN:
            data = fetch_via_graphql(USERNAME, TOKEN)
        else:
            raise RuntimeError("Failed to fetch contributions from public page and no GITHUB_TOKEN set")

    updated_date = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    for theme in ("dark", "light"):
        svg = render_svg(data, theme, updated_date)
        out_path = OUT_DIR / f"activity-{theme}.svg"
        write_svg_atomic(out_path, svg)
        print(f"Wrote {out_path} ({len(svg)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
