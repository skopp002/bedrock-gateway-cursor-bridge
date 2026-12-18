#!/usr/bin/env python3
"""Render developer-flow.png: sign-in once, then every request, as a developer sees it.

    python3 diagrams/render_developer_flow.py

Sequence layout (participants = columns, one numbered step per row), so arrows
can't cross unrelated components. Ground truth: app/main.py (/login, /callback,
/v1/chat/completions), app/sessions.py (refresh within REFRESH_SKEW_S = 60 s of
expiry), app/catalog.py (per-developer listings), app/pages.py (Cursor
instructions), deploy/gateway-policy.json (aliases, filters, limits).

Checks before writing the PNG: every step names a declared participant, every
label fits its arrow span, no 12-digit account IDs, and no overlapping text.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from diagram_lib import CAT, DPI, MASK, Ruler, text_overlaps  # noqa: E402

import matplotlib.image as mpimg  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch, Circle  # noqa: E402

ICONS = os.path.join(HERE, "icons")
OKTA, CURSOR = "#00297a", "#111111"

# key: (header art, caption, sub, colour)
PARTICIPANTS = {
    "DEV":    ("user.png", "Developer", "browser + Cursor", CAT["user"]),
    "IDE":    ("client.png", "Cursor IDE", "on the laptop", CURSOR),
    "CLOUD":  ("Cursor", "Cursor cloud", "Cursor's servers", CURSOR),
    "BRIDGE": ("fargate.png", "Bridge", "ECS Fargate, behind ALB", CAT["compute"]),
    "OKTA":   ("Okta", "Okta", "custom authorization server", OKTA),
    "GW":     ("bedrock.png", "Bedrock Gateway", "policy: Okta JWT, aliases, limits", CAT["ml"]),
    "MODEL":  ("bedrock.png", "Claude on Bedrock", "inference profile", CAT["ml"]),
}
ORDER = list(PARTICIPANTS)


@dataclass
class Step:
    src: str
    dst: str            # == src for an action on one lifeline
    label: str
    style: str = "solid"  # solid = request/response, dashed = identity hop


@dataclass
class Phase:
    title: str
    subtitle: str
    steps: list


PHASES = [
    Phase("A.  One-time setup", "about a minute; repeat only when Okta ends the session", [
        Step("DEV", "BRIDGE", "open https://<bridge>/login in a browser"),
        Step("BRIDGE", "DEV", "redirect the browser to Okta sign-in (PKCE)", "dashed"),
        Step("DEV", "OKTA", "sign in with corporate credentials + MFA", "dashed"),
        Step("OKTA", "BRIDGE", "back to /callback; bridge swaps the code for access + refresh tokens", "dashed"),
        Step("BRIDGE", "BRIDGE", "store encrypted refresh token; issue personal bgw_\u2026 token"),
        Step("BRIDGE", "GW", "list the models the gateway policy gives this developer"),
        Step("BRIDGE", "DEV", "page shows the bgw_\u2026 token once, the developer's models, Cursor steps"),
        Step("DEV", "IDE", "Settings \u2192 Models: bgw_\u2026 as OpenAI API Key, "
                           "Base URL https://<bridge>/v1, add bedrock-sonnet"),
    ]),
    Phase("B.  Every chat or agent request", "no further sign-in while the Okta session lasts", [
        Step("DEV", "IDE", "ask in chat / agent with model bedrock-sonnet"),
        Step("IDE", "CLOUD", "request"),
        Step("CLOUD", "BRIDGE", "POST /v1/chat/completions, Bearer bgw_\u2026"),
        Step("BRIDGE", "OKTA", "refresh, only if the token expires in <60 s", "dashed"),
        Step("BRIDGE", "GW", "Messages request (cache breakpoints), Bearer = Okta token, via PrivateLink"),
        Step("GW", "GW", "verify Okta JWT; labels caller_id = uid, team; team model filter; developer and team limits"),
        Step("GW", "MODEL", "alias bedrock-sonnet \u2192 us. Claude profile; log cost per developer"),
        Step("MODEL", "BRIDGE", "streamed response + gateway limit headers"),
        Step("BRIDGE", "CLOUD", "OpenAI-style stream; limit and retry headers passed on"),
        Step("CLOUD", "IDE", "answer and code edits appear in Cursor"),
    ]),
]

NOTE = (
    "What the developer sees when something stops them:\n"
    "\u2022  401 \u201cYour Okta session has ended \u2026 Sign in at https://<bridge>/login\u201d: "
    "repeat phase A and paste the new token.\n"
    "\u2022  429 gateway_spending_limit_exceeded: their own (or their team's) limit is used up; the "
    "message names the limit and when it resets, and Cursor stops retrying (x-should-retry: false).\n"
    "\u2022  400 gateway_unroutable_request: the policy doesn't give that model to their team.  "
    "The model list only ever shows names they may use."
)

TITLE = "How a developer gets access and runs inference from Cursor"
SUBTITLE = ("Sequence view. Solid = request / response path; dashed = identity hop. "
            "The bgw_ token never leaves the bridge; the gateway only ever sees "
            "the developer's Okta token.")

# geometry (inches)
COL_W, LEFT, ROW_H, LINE_H, HEAD_H, PHASE_H = 2.25, 1.05, 0.46, 0.13, 1.35, 0.52
FS = dict(title=13.5, sub=6.8, cap=7.6, capsub=6.3, step=6.7, num=6.0,
          phase=8.4, phasesub=6.4, note=7.0, glyph=8.6)


def xs():
    return {k: LEFT + i * COL_W for i, k in enumerate(ORDER)}


def canvas_w() -> float:
    return LEFT + COL_W * (len(ORDER) - 1) + 1.05


def span_of(s: Step, x) -> float:
    """Width a label may use: its arrow's span, or for a self-step a box that must
    also stay inside the phase band (which ends 0.30 in from the canvas edge)."""
    if s.src == s.dst:
        room = canvas_w() - 0.30 - (x[s.src] - 0.06) - 0.45
        return min(COL_W * 1.45, room)
    return abs(x[s.dst] - x[s.src]) - 0.30


def wrapped(r, s: Step, x) -> str:
    return r.wrap(s.label, FS["step"], span_of(s, x))


def row_h(r, s: Step, x) -> float:
    lines = wrapped(r, s, x).count("\n") + 1
    return ROW_H + (lines - 1) * LINE_H


def checks(r) -> list[str]:
    problems = []
    x = xs()
    text = [TITLE, SUBTITLE, NOTE]
    for ph in PHASES:
        text += [ph.title, ph.subtitle]
        for i, s in enumerate(ph.steps, 1):
            text.append(s.label)
            for k in (s.src, s.dst):
                if k not in PARTICIPANTS:
                    problems.append(f"{ph.title} step {i}: undeclared participant {k}")
            if s.src in x and s.dst in x:
                lines = wrapped(r, s, x).count("\n") + 1
                if lines > 3:
                    problems.append(f"{ph.title} step {i}: label needs {lines} lines "
                                    f"to fit its arrow; shorten it")
                if s.src == s.dst:
                    w = max(r.size(ln, FS["step"])[0]
                            for ln in wrapped(r, s, x).split("\n")) + 0.30
                    if x[s.src] - 0.06 + w > canvas_w() - 0.30:
                        problems.append(f"{ph.title} step {i}: self-step box runs past "
                                        f"the phase band; shorten it")
    problems += [f"account ID {m} in diagram text"
                 for t in text for m in re.findall(r"\b\d{12}\b", t)]
    return problems


def main() -> int:
    r = Ruler()
    problems = checks(r)
    if problems:
        print("  checks FAILED:")
        for p in problems:
            print(f"    {p}")
        r.close()
        return 1

    x = xs()
    rows_h = sum(row_h(r, s, x) for p in PHASES for s in p.steps)
    note_lines = NOTE.count("\n") + 1
    note_h = r.size("Ag", FS["note"])[1] * (1 + 1.55 * (note_lines - 1))
    W = canvas_w()
    body_h = HEAD_H + len(PHASES) * (PHASE_H + 0.04) + rows_h + 0.25
    H = 0.95 + body_h + note_h + 0.55

    fig = plt.figure(figsize=(W, H), dpi=DPI)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(0, H)
    ax.axis("off")
    ax.text(0.40, H - 0.26, TITLE, fontsize=FS["title"], weight="bold", va="top")
    ax.text(0.40, H - 0.60, SUBTITLE, fontsize=FS["sub"], color="#555555", va="top")

    top = H - 0.95
    bottom = top - body_h
    tile = 0.56
    for k, (art, cap, sub, colour) in PARTICIPANTS.items():
        cx, cy = x[k], top - 0.38
        icon = art.endswith(".png")
        ax.add_patch(FancyBboxPatch((cx - tile / 2, cy - tile / 2), tile, tile,
                                    boxstyle="round,pad=0.02", linewidth=1.5,
                                    edgecolor=colour,
                                    facecolor="#f7f4ff" if icon else colour, zorder=5))
        if icon:
            pad = 0.08
            ax.imshow(mpimg.imread(os.path.join(ICONS, art)), aspect="auto", zorder=6,
                      extent=(cx - tile / 2 + pad, cx + tile / 2 - pad,
                              cy - tile / 2 + pad, cy + tile / 2 - pad))
        else:
            ax.text(cx, cy, art, ha="center", va="center", color="white",
                    weight="bold", fontsize=FS["glyph"], zorder=6)
        ax.text(cx, cy - tile / 2 - 0.08, cap, ha="center", va="top",
                fontsize=FS["cap"], weight="bold", zorder=6)
        ax.text(cx, cy - tile / 2 - 0.25, sub, ha="center", va="top",
                fontsize=FS["capsub"], color="#555555", zorder=6)
        ax.plot([cx, cx], [top - HEAD_H + 0.05, bottom + 0.1], color="#b8c0cc",
                linewidth=1.0, linestyle=(0, (2, 3)), zorder=1)

    y = top - HEAD_H
    num = 0
    for ph in PHASES:
        band_h = PHASE_H + sum(row_h(r, s, x) for s in ph.steps)
        ax.add_patch(FancyBboxPatch((0.30, y - band_h), W - 0.60, band_h - 0.04,
                                    boxstyle="round,pad=0.02", linewidth=0,
                                    facecolor="#eef2f7" if num == 0 else "#f3f0fb",
                                    zorder=0))
        ax.text(0.45, y - 0.12, ph.title, fontsize=FS["phase"], weight="bold",
                va="top", zorder=2)
        tw = r.size(ph.title, FS["phase"], "bold")[0]
        ax.text(0.45 + tw + 0.18, y - 0.15, ph.subtitle, fontsize=FS["phasesub"],
                style="italic", color="#555555", va="top", zorder=2)
        y -= PHASE_H
        for s in ph.steps:
            num += 1
            h = row_h(r, s, x)
            label = wrapped(r, s, x)
            nlines = label.count("\n") + 1
            ry = y - h + ROW_H * 0.38
            colour = PARTICIPANTS[s.src][3]
            if s.src == s.dst:
                lx = x[s.src]
                w = max(r.size(ln, FS["step"])[0] for ln in label.split("\n")) + 0.30
                bh = 0.26 + (nlines - 1) * LINE_H
                ax.add_patch(FancyBboxPatch((lx - 0.06, ry - 0.13), w, bh,
                                            boxstyle="round,pad=0.02", linewidth=1.1,
                                            edgecolor=colour, facecolor="white", zorder=4))
                ax.text(lx + 0.09, ry - 0.13 + bh / 2, label, fontsize=FS["step"],
                        va="center", zorder=5, linespacing=1.3)
                nx = lx - 0.22
            else:
                x0, x1 = x[s.src], x[s.dst]
                d = 1 if x1 > x0 else -1
                ax.add_patch(FancyArrowPatch(
                    (x0 + d * 0.06, ry), (x1 - d * 0.06, ry), arrowstyle="-|>",
                    mutation_scale=11, linewidth=1.3, color=colour, zorder=3,
                    linestyle="solid" if s.style == "solid" else (0, (4, 3)),
                    shrinkA=0, shrinkB=0))
                ax.text((x0 + x1) / 2, ry + 0.07, label, ha="center", va="bottom",
                        fontsize=FS["step"], color="#1f2328", zorder=5, bbox=MASK,
                        linespacing=1.3)
                nx = x0 - d * 0.22
            ax.add_patch(Circle((nx, ry), 0.10, facecolor=colour, edgecolor="none",
                                zorder=6))
            ax.text(nx, ry, str(num), ha="center", va="center", color="white",
                    fontsize=FS["num"], weight="bold", zorder=7)
            y -= h
        y -= 0.04

    ax.text(0.40, note_h + 0.30, NOTE, fontsize=FS["note"], color="#333333",
            va="top", linespacing=1.55)
    r.close()

    overlaps = text_overlaps(fig, ax)
    out = os.path.join(HERE, "developer-flow.png")
    fig.savefig(out, facecolor="white")
    plt.close(fig)
    print(f"wrote {out} ({os.path.getsize(out) // 1024} KB)")
    if overlaps:
        print(f"  {len(overlaps)} OVERLAPPING TEXT PAIR(S):")
        for a, b in overlaps:
            print(f"    {a!r}  <->  {b!r}")
        return 1
    print("  all checks pass, no overlapping text")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
