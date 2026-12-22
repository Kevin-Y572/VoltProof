"""波形渲染为 PNG（matplotlib，PSF 协议）。"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # 无头渲染，服务器环境必须
# 中文标题/图例不变成豆腐块：Windows 优先微软雅黑/黑体
matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "Droid Sans Fallback", "DejaVu Sans"]
matplotlib.rcParams["axes.unicode_minus"] = False
import matplotlib.pyplot as plt

from .measure import Traces


def render_wave(traces: Traces, out_png: str | Path, title: str = "") -> Path:
    """把全部信号画进一张紧凑的静态图。

    结果面板高度有限。以前图很高、图例又叠在右上角，默认视口只能看见
    幅度最大的那一条（通常是输入）和它的图例。输出仍在数据里，但要滚到底
    或点「交互查看波形」才出现。这里把每条信号都留在同一张图里，图例横排在
    上方，整图矮到默认区域放得下。
    """
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)

    items = list(traces.signals.items())
    n = max(len(items), 1)
    # 图例横排。信号很多时换行，避免再挤回曲线里面。
    cols = 1 if n == 1 else min(n, 4)
    legend_rows = (n + cols - 1) // cols
    fig_h = 2.05 + 0.22 * (legend_rows - 1)
    fig, ax1 = plt.subplots(figsize=(7.4, fig_h), dpi=120)
    x = traces.time if traces.time is not None else range(len(items[0][1]))

    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    for i, (name, arr) in enumerate(items):
        ax1.plot(x[: len(arr)], arr, label=name, linewidth=1.35, color=colors[i % len(colors)])

    if traces.analysis == "ac":
        # 频响看 -3dB/滚降必须在十倍频对数轴上；线性轴会把整个扫频挤成一竖条
        ax1.set_xscale("log")
        ax1.set_xlabel("frequency (Hz)")
        ax1.set_ylabel("magnitude (V)")
    else:
        ax1.set_xlabel("time (s)" if traces.time is not None else "sample")
        ax1.set_ylabel("voltage / current")
    ax1.grid(True, alpha=0.3, which="both")
    if title:
        fig.suptitle(title, fontsize=10, y=0.98)
    if items:
        # 图例放在坐标轴上方，不盖住峰值，默认视口第一眼就能看见每一路的名字。
        ax1.legend(loc="lower center", bbox_to_anchor=(0.5, 1.02), ncol=cols,
                   fontsize=8, frameon=False, borderaxespad=0)
    fig.tight_layout(rect=(0, 0, 1, 0.90 if title else 0.94))
    fig.savefig(out_png, bbox_inches="tight")
    plt.close(fig)
    return out_png
