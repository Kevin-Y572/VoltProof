"""把 extract_metrics 的内部键显示成带单位的白话名称。

只改展示，不改测量值。界面和实验报告共用这一份。
"""
from __future__ import annotations

from . import i18n

_SUFFIXES = (
    ("_phase_min_deg", "meas.phase_min", "°"),
    ("_phase_max_deg", "meas.phase_max", "°"),
    ("_magnitude_min", "meas.mag_min", None),
    ("_magnitude_max", "meas.mag_max", None),
    ("_freq_Hz", "meas.freq", "Hz"),
    ("_mean", "meas.mean", None),
    ("_max", "meas.max", None),
    ("_min", "meas.min", None),
    ("_vpp", "meas.vpp", None),
    ("_rms", "meas.rms", None),
    ("_thd", "meas.thd", ""),
)


def signal_unit(name: str) -> str:
    return "A" if str(name or "").lower().startswith("i(") else "V"


def describe(key: str) -> tuple[str, str]:
    """返回 (白话名称, 单位)。认不出的键保持原样，单位为空。"""
    raw = str(key or "")
    if raw == "frequency_start_Hz":
        return i18n.t("meas.fstart"), "Hz"
    if raw == "frequency_stop_Hz":
        return i18n.t("meas.fstop"), "Hz"
    if raw.startswith("ratio_"):
        rest = raw[6:]
        # ratio_v(in)_v(out)：信号名本身不含再拆的必要，按最后一个 _v( / _i( 切开。
        split_at = -1
        for marker in ("_v(", "_i(", "_V(", "_I("):
            found = rest.rfind(marker)
            if found > split_at:
                split_at = found
        if split_at > 0:
            left, right = rest[:split_at], rest[split_at + 1:]
            return i18n.t("meas.ratio", a=right, b=left), ""
        return i18n.t("meas.ratio_plain"), ""
    for suffix, label_key, unit in _SUFFIXES:
        if raw.endswith(suffix) and len(raw) > len(suffix):
            signal = raw[: -len(suffix)]
            return i18n.t(label_key, sig=signal), signal_unit(signal) if unit is None else unit
    return raw, ""


def format_value(key: str, value) -> str:
    label, unit = describe(key)
    if isinstance(value, float):
        shown = f"{value:.6g}"
    else:
        shown = str(value)
    return f"{shown} {unit}".strip() if unit else shown


def chip_text(key: str, value) -> str:
    label, unit = describe(key)
    shown = format_value(key, value)
    return f"{label} = {shown}" if label != key or unit else f"{key} = {shown}"
