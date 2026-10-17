"""Chart geometry. Everything is computed here so the template only prints numbers."""

import math
from decimal import Decimal

from .summary import ZERO, DayPoint

WIDTH, HEIGHT = 720, 260
MARGIN = {"left": 56, "right": 8, "top": 12, "bottom": 30}
MAX_BAR = 24  # columns are never thicker than this
CORNER = 4  # rounded data-end; the baseline end stays square


def nice_ceiling(value: Decimal) -> tuple[float, float]:
    """Round the top of the axis up to a clean number. Returns (max, step) for 4 intervals."""
    top = float(value)
    if top <= 0:
        return 4.0, 1.0
    magnitude = 10 ** math.floor(math.log10(top / 4))
    for factor in (1, 2, 2.5, 5, 10):
        step = factor * magnitude
        if step * 4 >= top:
            return step * 4, step
    return top, top / 4


def column_path(x: float, y: float, width: float, height: float) -> str:
    """A column with rounded top corners and a square bottom, as an SVG path."""
    radius = min(CORNER, width / 2, height)
    bottom = y + height
    return (
        f"M{x:.1f},{bottom:.1f} V{y + radius:.1f} "
        f"Q{x:.1f},{y:.1f} {x + radius:.1f},{y:.1f} H{x + width - radius:.1f} "
        f"Q{x + width:.1f},{y:.1f} {x + width:.1f},{y + radius:.1f} V{bottom:.1f} Z"
    )


def bar_chart(series: list[DayPoint]) -> dict:
    plot_w = WIDTH - MARGIN["left"] - MARGIN["right"]
    plot_h = HEIGHT - MARGIN["top"] - MARGIN["bottom"]
    baseline = MARGIN["top"] + plot_h
    axis_max, step = nice_ceiling(max((point.revenue for point in series), default=ZERO))
    band = plot_w / max(len(series), 1)
    bar_w = max(2.0, min(MAX_BAR, band - 2))  # at least a 2px surface gap between neighbours

    bars = []
    for index, point in enumerate(series):
        left = MARGIN["left"] + index * band
        height = float(point.revenue) / axis_max * plot_h if point.revenue > 0 else 0
        bars.append(
            {
                "band_x": f"{left:.1f}",
                "band_w": f"{band:.1f}",
                "path": column_path(left + (band - bar_w) / 2, baseline - height, bar_w, height)
                if height > 0
                else "",
                "label": f"{point.day:%b} {point.day.day}",
                "revenue": f"{point.revenue:,.2f}",
                "orders": point.orders,
                "center": f"{left + band / 2:.1f}",
            }
        )

    ticks = [
        {
            "y": f"{baseline - (i * step) / axis_max * plot_h:.1f}",
            "label": f"{i * step:,.0f}",
        }
        for i in range(5)
    ]
    # Label the first, middle and last day only: enough to read the axis without clutter.
    label_at = {0, len(series) // 2, len(series) - 1} if series else set()
    x_labels = [{"x": bars[i]["center"], "text": bars[i]["label"]} for i in sorted(label_at)]
    return {
        "width": WIDTH,
        "height": HEIGHT,
        "left": MARGIN["left"],
        "right": WIDTH - MARGIN["right"],
        "baseline": f"{baseline:.1f}",
        "bars": bars,
        "ticks": ticks,
        "x_labels": x_labels,
        "label_y": f"{baseline + 18:.1f}",
    }
