#!/usr/bin/env python3
"""Emit every visual in this repo as SVG, with receipts derived from benchmarks/results/.

No plotting library. Type is sized so the figures stay readable at 75% browser zoom.
"""
import glob
import json
import os
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from svgkit import *  # noqa

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def audit():
    """Re-derive the headline numbers from the newest benchmark run rather than asserting them."""
    runs = sorted(glob.glob(os.path.join(ROOT, "benchmarks", "results", "*.json")))
    d = json.load(open(runs[-1]))
    ops = [o for o in d["ops"] if o.get("status") == "ok"]
    sav = [o["tokens"]["savings_pct"] for o in ops]
    pos = [s for s in sav if s > 0]
    lat = [abs(o["latency_ms"]["mcp"]["p50"] - o["latency_ms"]["raw_http"]["p50"]) for o in ops]
    tot_raw = sum(o["tokens"]["raw"] for o in ops)
    tot_mcp = sum(o["tokens"]["mcp"] for o in ops)
    return dict(date=d["date"], ops=ops, n_ops=len(ops), zero=len(sav) - len(pos),
                med=st.median(pos), lat_mean=st.mean(lat),
                total_pct=(1 - tot_mcp / tot_raw) * 100,
                runs_each=d.get("n", 5))


def hero(a):
    H = 340
    s = head(H, "h", ("Self-hosted Bitbucket MCP server for AI agents, plus a leaner Jira and Confluence: 58 tools over "
                      "FastMCP stdio or one OAuth 2.1 connector URL, every call audit-logged; measured median token "
                      f"savings of {a['med']:.1f} percent against the raw REST it wraps, at latency parity"))
    s += f'''
<text x="40" y="46" fill="{THEME}" font-size="14" font-weight="700" letter-spacing="3.2" font-family="{MONO}">MCP SERVER / SELF-HOSTED ATLASSIAN</text>
<text x="40" y="102" fill="{INK}" font-size="35" font-weight="700">The MCP server</text>
<text x="40" y="146" fill="{INK}" font-size="35" font-weight="700">Atlassian didn't ship.</text>
<rect x="40" y="168" width="150" height="2.5" fill="url(#rlh)"/>
<text x="40" y="200" fill="{INK3}" font-size="16">Self-hosted Bitbucket for AI agents, plus a leaner Jira and</text>
<text x="40" y="224" fill="{INK3}" font-size="16">Confluence: 58 tools over FastMCP stdio, or one OAuth 2.1</text>
<text x="40" y="248" fill="{INK3}" font-size="16">connector URL for the whole org. Every call audit-logged.</text>
'''
    chips = [("bitbucket", 40, 100), ("jira", 152, 64), ("confluence", 228, 112), ("audit-logged", 352, 128)]
    for label, x, w in chips:
        last = label == "audit-logged"
        s += f'<rect x="{x}" y="278" width="{w}" height="28" fill="{"#141d27" if last else f"url(#ndh)"}" stroke="{"#8f9aa6" if last else STROKE}" stroke-width="{1.8 if last else 1.2}" rx="3"/>\n'
        s += txt(x + w / 2, 297, label, 15, INK if last else INK3, weight="700" if last else "400")

    s += f'<rect x="500" y="52" width="364" height="254" fill="#0a0e12" stroke="#212b36" stroke-width="1.2" rx="4"/>\n'
    s += txt(518, 80, "MEASURED AGAINST THE RAW REST IT WRAPS", 13, MUTE, anchor="start")
    rows = [(f"{a['med']:.1f}%", "median token savings per read", THEME_T),
            (f"{a['n_ops']}", f"ops measured, {a['runs_each']} runs each, live", AQUA),
            (f"{a['lat_mean']:.1f} ms", "mean p50 latency delta vs raw", AQUA),
            (f"{a['total_pct']:.0f}%", "of all benchmark tokens saved", AQUA),
            (f"{a['zero']} / {a['n_ops']}", "ops save nothing; published anyway", AQUA)]
    for i, (num, label, col) in enumerate(rows):
        y = 116 + i * 38
        s += txt(518, y, num, 18, col, anchor="start", weight="700")
        s += txt(636, y, label, 13, INK3, anchor="start")
    return s + "</svg>\n"


def architecture():
    H = 560
    s = head(H, "a", ("Architecture: local agents over stdio and org clients over an OAuth 2.1 connector URL reach one "
                      "server that wraps Bitbucket Data Center, Jira, and Confluence, trimming responses, auto-paginating, "
                      "and audit-logging every call; the official Cloud-only MCP cannot reach Data Center at all"))
    s += title_block("a", "ARCHITECTURE", "One server, two transports, three products")
    clients = [(120, "Claude / Claude Code", "stdio, local"),
               (186, "claude.ai + ChatGPT", "OAuth 2.1 connector"),
               (252, "any MCP client", "either transport")]
    for y, t, sub in clients:
        s += box(41, y, 190, 54, "a", stroke=STROKE, sw=1.4)
        s += txt(136, y + 22, t, 13, INK2, weight="700")
        s += txt(136, y + 41, sub, 12, MUTE)
        s += f'<line x1="231" y1="{y+27}" x2="298" y2="{y+27}" stroke="#5a6673" stroke-width="1.6" marker-end="url(#ara)"/>\n'

    s += box(300, 120, 290, 196, "a", stroke=THEME, sw=1.8)
    s += txt(445, 150, "this server", 17, THEME_T, weight="700")
    for i, row in enumerate(["58 tools on FastMCP", "auto-pagination, no silent truncation", "verbatim 4xx error detail"]):
        s += txt(445, 180 + i * 22, row, 13, MUTE)
    s += box(316, 252, 258, 44, "a", stroke=AQUA, sw=1.5, fill="#0d1714")
    s += txt(445, 271, "audit log", 14, AQUA_T, weight="700")
    s += txt(445, 288, "person, AI client, tool, timestamp", 12, MUTE)

    products = [(120, "Bitbucket Data Center", "/rest/api/1.0"),
                (186, "Jira", "leaner reads, static auth"),
                (252, "Confluence", "leaner reads, static auth")]
    for y, t, sub in products:
        s += box(670, y, 194, 54, "a", stroke=ATL, sw=1.5)
        s += txt(767, y + 22, t, 13, ATL_T, weight="700")
        s += txt(767, y + 41, sub, 12, MUTE)
        s += f'<line x1="590" y1="{y+27}" x2="668" y2="{y+27}" stroke="{ATL}" stroke-width="1.6" marker-end="url(#arba)"/>\n'

    s += f'<rect x="36" y="352" width="560" height="92" fill="#0a0e12" stroke="{ORANGE}" stroke-width="1.3" stroke-dasharray="6 5" rx="4"/>\n'
    s += txt(58, 380, "the gap this closes", 15, ORANGE_T, anchor="start", weight="700")
    s += txt(58, 404, "the official MCP is Cloud-only: Bitbucket Data Center cannot reach it at all", 14, MUTE, anchor="start")
    s += txt(58, 426, "its OAuth expires in under an hour, and large reads truncate silently", 14, MUTE, anchor="start")

    s += box(636, 352, 228, 92, "a", stroke=STROKE, sw=1.4)
    s += txt(750, 380, "two transports", 14, INK2, weight="700")
    s += txt(750, 404, "stdio for local agents,", 13, MUTE)
    s += txt(750, 426, "one OAuth URL for the org", 13, MUTE)

    s += caption(["A task that touches a ticket, a pull request and a runbook is one integration instead of three. Responses are",
                  "trimmed to what a model needs, pagination cannot hand back a partial answer silently, and every call is",
                  "attributable: who, which AI client, which tool, when."], 478)
    return s + "</svg>\n"


def savings(a):
    H = 560
    s = head(H, "v", ("Token savings per operation, MCP versus raw REST, across 23 measured operations on Bitbucket, "
                      "Jira, and Confluence: most reads save 20 to 99 percent, two operations save nothing and are "
                      "reported anyway"))
    s += title_block("v", "MEASURED", "Token savings per operation, MCP vs raw REST")
    x0, base, top = 70, 440, 150
    scale = (base - top) / 100.0
    for pct in (0, 25, 50, 75, 100):
        y = base - pct * scale
        s += f'<line x1="{x0}" y1="{y:.0f}" x2="840" y2="{y:.0f}" stroke="{GRID}" stroke-width="1"/>\n'
        s += txt(x0 - 10, y + 5, f"{pct}%", 12, FAINT, anchor="end")
    med_y = base - a["med"] * scale
    s += f'<line x1="{x0}" y1="{med_y:.0f}" x2="840" y2="{med_y:.0f}" stroke="{FAINT}" stroke-width="1.2" stroke-dasharray="4 5"/>\n'
    s += txt(842, med_y + 4, f"median {a['med']:.1f}%", 12, INK3, anchor="end")

    pal = {"Bitbucket": ATL, "Jira": ORANGE, "Confluence": AQUA}
    ops = sorted(a["ops"], key=lambda o: -o["tokens"]["savings_pct"])
    bw, gap = 24, 9
    x = x0 + 14
    for o in ops:
        pct = o["tokens"]["savings_pct"]
        hgt = max(pct * scale, 2.5)
        s += f'<rect x="{x}" y="{base - hgt:.1f}" width="{bw}" height="{hgt:.1f}" fill="{pal.get(o["platform"], BLUE)}" fill-opacity="0.9" rx="2"/>\n'
        x += bw + gap
    s += txt(x0 + 14, base + 22, "each column is one operation, sorted by savings; the two flat columns are the ops raw REST already served minimally", 13, MUTE, anchor="start")

    lx = 620
    for name, col in pal.items():
        s += f'<rect x="{lx}" y="118" width="12" height="12" fill="{col}" rx="2"/>\n'
        s += txt(lx + 18, 128, name, 13, INK3, anchor="start")
        lx += 96
    s += caption(["Read operations dominate the win: response trimming removes avatar URLs, null fields and metadata the model",
                  "never needed. Latency is unchanged because the same upstream call runs either way; the trim is in-process."], 500)
    return s + "</svg>\n"


if __name__ == "__main__":
    a = audit()
    os.makedirs(os.path.join(ROOT, "assets"), exist_ok=True)
    for path, svg in [("assets/hero.svg", hero(a)),
                      ("assets/architecture.svg", architecture()),
                      ("assets/token_savings.svg", savings(a))]:
        p = os.path.join(ROOT, path)
        open(p, "w").write(svg)
        print(f"  {path}  {os.path.getsize(p):,} bytes")
