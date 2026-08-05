"""Regenerate atlassian/logo.png, the connector icon advertised in serverInfo.icons.

This is a dev-only, run-on-demand tool. It is NOT imported by the server (the
server only reads the committed logo.png), so its dependency is intentionally
kept out of requirements.txt to avoid shipping it to the container / prod.

Requires Pillow (install on demand):

    pip install pillow
    python atlassian/scripts/gen_logo.py

Design: an Atlassian-blue rounded-square app icon with three white linked nodes
(a "connector" graph: Bitbucket + Jira + Confluence joined). Rendered at 4x and
downscaled to 256x256 for crisp anti-aliased edges. Swap the colors/geometry
below to restyle, then rerun to overwrite logo.png.
"""
import os

from PIL import Image, ImageDraw

# Write next to the server file (atlassian/logo.png), regardless of CWD.
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logo.png")

S = 1024  # supersample canvas, downscaled to 256 for crisp edges
BLUE = (0, 82, 204, 255)  # #0052CC, Atlassian blue
WHITE = (255, 255, 255, 255)


def main() -> None:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # App-icon style: rounded square, transparent corners.
    d.rounded_rectangle([(0, 0), (S - 1, S - 1)], radius=224, fill=BLUE)

    # Three linked nodes joined into a triangle.
    nodes = [(380, 420), (644, 420), (512, 700)]
    r = 92
    lw = 58
    for a, b in [(0, 1), (1, 2), (2, 0)]:
        d.line([nodes[a], nodes[b]], fill=WHITE, width=lw)
    for (cx, cy) in nodes:
        d.ellipse([(cx - r, cy - r), (cx + r, cy + r)], fill=WHITE)

    img.resize((256, 256), Image.LANCZOS).save(OUT, optimize=True)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
