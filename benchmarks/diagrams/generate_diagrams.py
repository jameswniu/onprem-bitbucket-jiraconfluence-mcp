"""Regenerate the five workflow strips as hand-authored SVGs in the repo's own palette.

Each workflow reads as one continuous chain. Rows hold at most three steps so the mono
tool names stay above the 75-percent-zoom readability floor on GitHub's column, and when
a chain wraps, an explicit right-angle elbow carries the arrow into the next row; the
earlier mermaid PNGs wrapped with no connector at all, which broke the sequence read.
Border colour says which product a step belongs to, so the cross-product workflows are
visible at a glance. Run from anywhere: writes beside itself, prints the img tags.
"""
import pathlib

OUT = pathlib.Path(__file__).parent

BG_TOP, BG_BOT = "#12161c", "#080a0d"
BOX_FILL = "#141d27"
TEXT, MUTED, ARROW = "#f3f6f9", "#9aa5b1", "#7d8896"
PRODUCT = {"bb": "#4c9aff", "jira": "#199e70", "confluence": "#d95926"}

STEP_F, TOOL_F = 30, 26
CHAR_W = TOOL_F * 0.62
PAD_X, GAP = 26, 42
BOX_H, TOP, ROW_GAP, PER_ROW = 96, 30, 74, 3

WORKFLOWS = {
    "review-pr": [("Your queue", "bb_my_prs"), ("PR details", "bb_get_pr"), ("The diff", "bb_get_pr_diff"),
                  ("Comment threads", "bb_list_pr_comments"), ("Leave feedback", "bb_post_comment"), ("Approve", "bb_approve_pr")],
    "open-pr": [("Confirm branch", "bb_list_branches"), ("Sanity check", "bb_get_pr_diff"), ("The ticket", "jira_get_issue"),
                ("Open the PR", "bb_create_pr"), ("Move to In Review", "jira_transition_issue")],
    "pick-up-ticket": [("Find next", "jira_search"), ("Read it", "jira_get_issue"), ("Check blockers", "jira_get_links"),
                       ("Available states", "jira_get_transitions"), ("Move to In Progress", "jira_transition_issue"), ("Note the plan", "jira_add_comment")],
    "investigate-bug": [("The ticket", "jira_get_issue"), ("Linked work", "jira_get_links"), ("Related PRs", "bb_list_prs"),
                        ("The diff", "bb_get_pr_diff"), ("Find the runbook", "confluence_search"), ("Read it", "confluence_get_page")],
    "update-runbook": [("Find the page", "confluence_search"), ("Read it", "confluence_get_page"),
                       ("Raw storage", "confluence_get_page_storage"), ("Patch in place", "confluence_patch_page")],
}

def box_w(step, tool):
    return max(len(step) * STEP_F * 0.52, len(tool) * CHAR_W) + 2 * PAD_X

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;")

def arrow_head(parts, x, y, direction="right"):
    if direction == "right":
        parts.append(f'<path d="M {x - 12:.0f} {y - 7:.0f} L {x:.0f} {y:.0f} L {x - 12:.0f} {y + 7:.0f} Z" fill="{ARROW}"/>')
    else:  # down
        parts.append(f'<path d="M {x - 7:.0f} {y - 12:.0f} L {x:.0f} {y:.0f} L {x + 7:.0f} {y - 12:.0f} Z" fill="{ARROW}"/>')

for name, steps in WORKFLOWS.items():
    first = -(-len(steps) // 2) if len(steps) > PER_ROW else len(steps)
    rows = [steps[:first]] + ([steps[first:]] if steps[first:] else [])
    row_widths = [sum(box_w(s, t) for s, t in row) + GAP * (len(row) - 1) for row in rows]
    total_w = max(row_widths) + 24
    total_h = TOP + len(rows) * BOX_H + (len(rows) - 1) * ROW_GAP + TOP
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_w:.0f} {total_h:.0f}" role="img" '
             f'aria-label="{esc(" then ".join(t for _, t in steps))}" '
             f'font-family="ui-sans-serif, -apple-system, Segoe UI, Helvetica, Arial, sans-serif">',
             f'<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">'
             f'<stop offset="0" stop-color="{BG_TOP}"/><stop offset="1" stop-color="{BG_BOT}"/></linearGradient></defs>',
             f'<rect width="{total_w:.0f}" height="{total_h:.0f}" fill="url(#g)"/>']
    wrap_from = None
    for r, row in enumerate(rows):
        y = TOP + r * (BOX_H + ROW_GAP)
        mid = y + BOX_H / 2
        x = 12.0
        first_left = None
        for i, (step, tool) in enumerate(row):
            w = box_w(step, tool)
            colour = PRODUCT[tool.split("_")[0]]
            parts.append(f'<rect x="{x:.0f}" y="{y}" width="{w:.0f}" height="{BOX_H}" fill="{BOX_FILL}" stroke="{colour}" stroke-width="2.5"/>')
            cx = x + w / 2
            parts.append(f'<text x="{cx:.0f}" y="{y + 40}" text-anchor="middle" font-size="{STEP_F}" font-weight="700" fill="{TEXT}">{esc(step)}</text>')
            parts.append(f'<text x="{cx:.0f}" y="{y + 76}" text-anchor="middle" font-size="{TOOL_F}" font-family="ui-monospace, SFMono-Regular, Menlo, monospace" fill="{MUTED}">{esc(tool)}</text>')
            if first_left is None:
                first_left = (x + w / 2, y)
            x += w
            if i < len(row) - 1:
                parts.append(f'<line x1="{x + 6:.0f}" y1="{mid:.0f}" x2="{x + GAP - 14:.0f}" y2="{mid:.0f}" stroke="{ARROW}" stroke-width="3"/>')
                arrow_head(parts, x + GAP - 2, mid, "right")
                x += GAP
        if wrap_from is not None:
            fx, fy = wrap_from
            ty = y
            elbow_y = fy + (ROW_GAP / 2)
            parts.append(f'<path d="M {fx:.0f} {fy:.0f} V {elbow_y:.0f} H {first_left[0]:.0f} V {ty - 4:.0f}" '
                         f'fill="none" stroke="{ARROW}" stroke-width="3"/>')
            arrow_head(parts, first_left[0], ty - 2, "down")
        last_w = box_w(*row[-1])
        wrap_from = (x - last_w / 2, y + BOX_H)
    parts.append("</svg>")
    (OUT / f"{name}.svg").write_text("\n".join(parts))
    disp = min(890, round(total_w * 0.73))
    print(f'{name}: viewBox {total_w:.0f}x{total_h:.0f}, display width {disp}')
