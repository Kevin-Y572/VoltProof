"""仿真输出解析与指标计算。spyci(MIT) 解析 ngspice raw 文件，numpy 算指标。

所有出现在"证据卡片"上的数字必须来自这里，不许由 LLM 报数。

符号纪律（曾因对 real 数据取 abs 踩坑）：
  - 瞬态/工作点（flags=real）必须保留符号，取 .real——对 real 数据取 abs
    会把负半周全部翻正，波形和均值全是"全波整流"后的错误数据；
  - 交流扫描（flags=complex）才取模（幅频特性）。
"""

from __future__ import annotations

import re
import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np


@dataclass
class Traces:
    time: np.ndarray | None          # .tran 的时间轴；.ac 时是频率轴
    signals: dict[str, np.ndarray]
    warning: str | None = None       # 非致命问题（如 spyci 降级原因），透出到证据
    # 数据来自哪种分析：ac（复数取模）/ tran / op（单点）。
    # 验收器必须区分——同一份"幅度"数组，AC 里是各频点增益、tran 里是瞬时
    # 电压，混用会把恒定 1.0 的 AC 源算成 ptp=0 再除出 1e14 的荒谬增益
    # （bench 实测：sensor-conditioning 假失败即此因）
    analysis: str = "unknown"
    complex_signals: dict[str, np.ndarray] = field(default_factory=dict)


def _infer_analysis(is_ac: bool, time_axis: np.ndarray | None) -> str:
    """is_ac 直接来自 raw 的 flags；无时间轴（单点）判 op，否则 tran。"""
    if is_ac:
        return "ac"
    if time_axis is None or len(time_axis) <= 1:
        return "op"
    return "tran"


_PLOT_HEADER_RE = re.compile(r"^Title:", re.IGNORECASE)


def split_plot_sections(text: str) -> list[str]:
    """把 raw 文本按 plot 段切开（交互会话/外部工具产出的文件可含多段，
    每段以 Title: 开头）。二进制 raw 的头部同样是 ASCII，可安全分段。"""
    lines = text.splitlines(keepends=True)
    starts = [i for i, ln in enumerate(lines) if _PLOT_HEADER_RE.match(ln)]
    if not starts:
        return [text]
    sections = []
    for j, s in enumerate(starts):
        end = starts[j + 1] if j + 1 < len(starts) else len(lines)
        sections.append("".join(lines[s:end]))
    return sections


def load_traces(raw_path: str | Path) -> Traces:
    # spyci 1.0.2 兼容垫片：其内部使用 np.complex_（NumPy 2.0 已移除）
    if not hasattr(np, "complex_"):
        np.complex_ = np.complex128
    # spyci 1.0.2：函数在 spyci.spyci 子模块，返回结构化数组 + vars 元数据
    from spyci.spyci import load_raw

    path = Path(raw_path)
    # 多 plot 预检（交互会话/外部工具的 raw 可含多个分析段，ngspice 批处理
    # 的同名 write 是覆盖所以自家产物不受影响）。spyci 静默取末段不告警、
    # 内置解析器则会把多段数据搅拌在一起——两条路都必须显式处理
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    sections = split_plot_sections(text)
    multi_note = ""
    if len(sections) > 1:
        last = sections[-1]
        m = re.search(r"^Plotname:\s*(.+)$", last, re.MULTILINE | re.IGNORECASE)
        pname = m.group(1).strip() if m else "未知"
        multi_note = f"raw 文件含 {len(sections)} 个 plot，已取最后一个（{pname}）"
        if "Binary:" not in last:
            # ASCII 多段：直接分段解析，绕开 spyci 的静默取段
            tr = _parse_ascii_plot(last)
            tr.warning = multi_note
            return tr
        # 二进制多段：只能靠 spyci（实测取末段），警告里注明
    try:
        data = load_raw(str(path))
        is_ac = "complex" in str(data.get("flags", "")).lower()

        time_axis: np.ndarray | None = None
        signals: dict[str, np.ndarray] = {}
        complex_signals: dict[str, np.ndarray] = {}
        for var in data["vars"]:
            name = var["name"]
            arr_c = np.asarray(data["values"][name], dtype=complex)
            arr = np.abs(arr_c) if is_ac else arr_c.real  # AC 取幅值，tran/op 保符号
            if var["type"] in ("time", "frequency") or name.lower() in ("time", "freq", "frequency"):
                time_axis = arr
            else:
                signals[name] = arr
                if is_ac:
                    complex_signals[name] = arr_c
        analysis = _infer_analysis(is_ac, time_axis)
        tr = Traces(time=time_axis, signals=signals, analysis=analysis, complex_signals=complex_signals)
        if multi_note:
            tr.warning = multi_note
        return tr
    except Exception as e:
        # spyci 解析不了的边界：op 分析后 write 会产出重复变量名（v(in) 出现两次），
        # spyci 构造结构化数组时直接抛错——用内置简易解析器兜底（重名列去重）。
        # 不再静默：降级原因记入 warning 透出到证据卡。
        tr = _fallback_parse(path)
        tr.warning = f"spyci 解析失败，已用内置解析器兜底：{type(e).__name__}: {e}"
        if multi_note:
            tr.warning = multi_note + "；" + tr.warning
        return tr


def _fallback_parse(path: Path) -> Traces:
    """路径版兜底：读文件、按 plot 分段后只解析最后一段（老实现会把
    多段数据混在一起——点数按全文件 token 数算，产出完全是搅拌垃圾）。"""
    return _parse_ascii_plot(
        split_plot_sections(path.read_text(encoding="utf-8", errors="replace"))[-1])


def _parse_ascii_plot(text: str) -> Traces:
    """极简 ASCII raw 解析（单 plot 段）：Variables 段收集变量名（重名后列
    覆盖），Values 段按行号切点。只覆盖 ngspice write 产生的标准格式。"""
    var_names: list[str] = []
    var_types: dict[str, str] = {}
    section: str | None = None
    nums: list[complex] = []
    saw_complex = False  # 值里出现 "re,im" 逗号对 → AC 分析
    point_count = 0
    for ln in text.splitlines():
        s = ln.strip()
        if s == "Variables:":
            section = "vars"
            continue
        if s == "Values:":
            section = "vals"
            continue
        if section == "vars":
            parts = s.split()
            if len(parts) >= 3 and parts[0].isdigit():
                var_names.append(parts[1])
                var_types[parts[1]] = parts[2]
        elif section == "vals" and s:
            parts = s.split()
            if parts[0] == str(point_count):  # 行首的点索引，跳过
                parts = parts[1:]
                point_count += 1
            for tok in parts:
                if "," in tok:  # complex "re,im"
                    saw_complex = True
                    re_s, im_s = tok.split(",", 1)
                    nums.append(complex(float(re_s), float(im_s)))
                else:
                    try:
                        nums.append(complex(float(tok), 0.0))
                    except ValueError:
                        pass
    nvars = max(len(var_names), 1)
    npoints = len(nums) // nvars
    cols: dict[str, np.ndarray] = {}
    for j, name in enumerate(var_names):
        cols[name] = np.asarray([nums[i * nvars + j] for i in range(npoints)], dtype=complex)

    time_axis = None
    signals: dict[str, np.ndarray] = {}
    for name, arr in cols.items():
        if saw_complex:
            mag = np.abs(arr)  # AC 幅值
        else:
            mag = arr.real     # 瞬态/工作点，保留符号
        if var_types.get(name) in ("time", "frequency") or name.lower() in ("time", "freq", "frequency"):
            time_axis = mag
        else:
            signals[name] = mag
    return Traces(time=time_axis, signals=signals,
                  analysis=_infer_analysis(saw_complex, time_axis),
                  complex_signals={n: cols[n] for n in signals} if saw_complex else {})


# ---------------------------------------------------------------------------
# 谱分析：ngspice 自适应步长的 raw 时间轴不均匀（dt 可差
# 两个数量级），直接 FFT 全是伪影——必须先重采样到均匀网格。
# ---------------------------------------------------------------------------

def resample_uniform(t: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """线性插值到等间隔网格（点数不变）。"""
    tu = np.linspace(float(t[0]), float(t[-1]), len(t))
    return tu, np.interp(tu, t, y)


def signal_spectrum(t: np.ndarray, y: np.ndarray, skip_fraction: float = 0.2):
    """去暂态 + 去均值 + rFFT 幅度谱。返回 (freqs, amps) 或 None（数据太短）。"""
    if t is None or len(t) < 32 or len(t) != len(y):
        return None
    tu, yu = resample_uniform(t, y)
    i0 = int(len(tu) * skip_fraction)
    yy = yu[i0:] - yu[i0:].mean()
    n = len(yy)
    dt = float(tu[1] - tu[0])
    freqs = np.fft.rfftfreq(n, dt)
    amps = np.abs(np.fft.rfft(yy)) * 2 / n
    return freqs, amps


def _peak_interp(freqs: np.ndarray, amps: np.ndarray, k: int) -> float:
    """抛物线插值细化峰值频率，达到亚 bin 精度（bin 很宽时必须）。"""
    df = float(freqs[1] - freqs[0])
    if 0 < k < len(amps) - 1:
        a, b, c = amps[k - 1], amps[k], amps[k + 1]
        den = a - 2 * b + c
        if abs(den) > 1e-15:
            return (k + 0.5 * (a - c) / den) * df
    return k * df


def dominant_freq(t: np.ndarray, y: np.ndarray, skip_fraction=0.2) -> tuple[float, float] | None:
    """主频 (f0, 基波幅度)。判据：主峰幅度 > 峰峰值 5%，否则视为非周期信号。"""
    spec = signal_spectrum(t, y, skip_fraction)
    if spec is None:
        return None
    freqs, amps = spec
    k = int(np.argmax(amps[1:])) + 1
    vpp = float(np.ptp(y))
    if vpp <= 0 or amps[k] < 0.05 * vpp / 2:
        return None
    frequency = _peak_interp(freqs, amps, k)
    cycles = frequency * float(t[-1] - t[0]) * (1 - skip_fraction)
    if cycles < 3 or len(t) * (1 - skip_fraction) / max(cycles, 1) < 8:
        return None
    return frequency, float(amps[k])


def thd_ratio(t: np.ndarray, y: np.ndarray, f0: float, skip_fraction=0.2) -> float | None:
    """2..9 次谐波幅度平方和开方 / 基波幅度。"""
    spec = signal_spectrum(t, y, skip_fraction)
    if spec is None or f0 <= 0:
        return None
    freqs, amps = spec
    df = float(freqs[1] - freqs[0])
    k1 = int(round(f0 / df))
    a1 = float(amps[k1]) if 0 < k1 < len(amps) else 0.0
    if a1 <= 0:
        return None
    harm = 0.0
    for k in range(2, 10):
        idx = int(round(k * k1))
        if idx < len(amps):
            harm += float(amps[idx]) ** 2
    return float(np.sqrt(harm)) / a1


def harmonic_amp(t: np.ndarray, y: np.ndarray, freq: float) -> float:
    """指定频率处的谱线幅度（最接近的 bin）。"""
    spec = signal_spectrum(t, y)
    if spec is None:
        return 0.0
    freqs, amps = spec
    idx = int(np.argmin(np.abs(freqs - freq)))
    return float(amps[idx])


def extract_metrics(traces: Traces) -> dict[str, float]:
    """从波形算实测指标。规则保持简单、可解释：
    - 每路信号：直流均值 / 极值 / 峰峰值 / RMS
    - 类周期信号：主频（FFT + 抛物线细化）与 THD
    - 两个及以上信号：前两路的幅值比
    """
    m: dict[str, float] = {}

    def clean(x: float) -> float:
        if not np.isfinite(x):
            raise ValueError("测量超出有限数值范围")
        return float(f"{float(x):.9g}")

    if traces.analysis == "ac":
        for name, arr in traces.signals.items():
            m[f"{name}_magnitude_min"] = clean(np.min(arr))
            m[f"{name}_magnitude_max"] = clean(np.max(arr))
            if name in traces.complex_signals:
                phase=np.angle(traces.complex_signals[name],deg=True)
                m[f"{name}_phase_min_deg"] = clean(np.min(phase))
                m[f"{name}_phase_max_deg"] = clean(np.max(phase))
        if traces.time is not None:
            m["frequency_start_Hz"] = clean(traces.time[0])
            m["frequency_stop_Hz"] = clean(traces.time[-1])
        return m

    for name, arr in traces.signals.items():
        t, yy = steady_window(traces, arr)
        m[f"{name}_mean"] = clean(time_mean(t, yy))
        m[f"{name}_max"] = clean(np.max(yy))
        m[f"{name}_min"] = clean(np.min(yy))
        m[f"{name}_vpp"] = clean(np.ptp(yy))
        m[f"{name}_rms"] = clean(np.sqrt(time_mean(t, yy ** 2)))
        if traces.analysis == "tran" and traces.time is not None and len(traces.time) == len(arr):
            dom = dominant_freq(traces.time, arr)
            if dom is not None:
                f0, _a0 = dom
                m[f"{name}_freq_Hz"] = clean(f0)
                thd = thd_ratio(traces.time, arr, f0)
                if thd is not None:
                    m[f"{name}_thd"] = clean(thd)

    if len(traces.signals) >= 2:
        names = list(traces.signals)[:2]
        a, b = traces.signals[names[0]], traces.signals[names[1]]
        a_rms, b_rms = np.sqrt(np.mean(a ** 2)), np.sqrt(np.mean(b ** 2))
        if a_rms > 0:
            m[f"ratio_{names[0]}_{names[1]}"] = clean(b_rms / a_rms)

    return m


def validate_traces(traces: Traces) -> None:
    if not traces.signals:
        raise ValueError("波形没有可测量信号")
    for name, values in traces.signals.items():
        if len(values) == 0 or not np.all(np.isfinite(values)):
            raise ValueError(f"{name} 数据为空或包含非有限值")
        if traces.time is not None and len(values) != len(traces.time):
            raise ValueError(f"{name} 与分析坐标长度不同")
    if traces.time is not None:
        if not np.all(np.isfinite(traces.time)) or np.any(np.diff(traces.time) < 0):
            raise ValueError("分析坐标必须有限且递增")


def save_trace_preview(traces: Traces, path: Path):
    """交互显示用的有限采样；验收始终使用完整数据。"""
    validate_traces(traces)
    count = len(next(iter(traces.signals.values())))
    indices = np.unique(np.linspace(0, count - 1, min(count, 1600), dtype=int))
    x = traces.time if traces.time is not None else np.arange(count)
    data = {"analysis": traces.analysis, "x": np.asarray(x)[indices].tolist(),
            "signals": {name: np.asarray(y)[indices].tolist() for name, y in list(traces.signals.items())[:8]},
            "phase": {name: np.angle(y[indices], deg=True).tolist() for name, y in list(traces.complex_signals.items())[:8]},
            "note": "交互图为波形预览；验收指标使用全部原始数据计算。"}
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def time_mean(t, y) -> float:
    if t is None or len(t) < 2 or float(t[-1] - t[0]) <= 0:
        return float(np.mean(y))
    integral = np.trapezoid if hasattr(np, "trapezoid") else np.trapz
    return float(integral(y, t) / (t[-1] - t[0]))


def steady_window(traces, y, skip=0.2):
    if traces.analysis != "tran" or traces.time is None or len(y) < 2:
        return None, np.asarray(y)
    t = np.asarray(traces.time)
    start = float(t[0] + (t[-1] - t[0]) * skip)
    mask = t > start
    tt = np.concatenate(([start], t[mask]))
    yy = np.concatenate(([np.interp(start, t, y)], np.asarray(y)[mask]))
    return tt, yy


def resolve_signal(traces, node: str, exact=False):
    if traces is None:
        return None
    def canonical(s):
        return s.lower().strip().removeprefix("v(").removesuffix(")")
    wanted = canonical(node)
    matches = [(name, y) for name, y in traces.signals.items() if canonical(name) == wanted]
    if not matches and not exact:
        aliases = {"out": ("vout", "output"), "in": ("vin", "input")}
        matches = [(name, y) for name, y in traces.signals.items() if canonical(name) in aliases.get(wanted, ())]
    if not matches and not exact:
        matches = [(name, y) for name, y in traces.signals.items() if wanted in canonical(name)]
    return matches[0] if len(matches) == 1 else None


def _ac_input(netlist: str, node: str):
    # 兼容旧网表只写输出的情况：仅接受直接接地、明确字面量 AC 源。
    from .tuner import _spice_val
    found = []
    for line in netlist.splitlines():
        tokens = line.split()
        if len(tokens) < 5 or not tokens[0].lower().startswith("v"):
            continue
        if tokens[1].lower() != node.lower() or tokens[2] != "0":
            continue
        for j, token in enumerate(tokens[:-1]):
            if token.lower() == "ac":
                try:
                    value = _spice_val(tokens[j + 1])
                    if value > 0 and np.isfinite(value):
                        found.append(value)
                except (ValueError, KeyError):
                    pass
    return found[0] if len(found) == 1 else None


def compute_metric(traces, metric, out_node="out", in_node="in", *, netlist="",
                   exact=False, skip=0.2, filter_type="lowpass", signed=False,
                   component="", freq=None):
    """返回有限实测值或明确的不可测原因。所有调用共用窗口和截止点插值。"""
    if traces is None:
        return None, "没有可用的波形证据"
    if metric in ("power", "impedance", "zin", "zout"):
        return compute_port_metric(traces, metric, out_node, in_node, netlist=netlist,
                                   exact=exact, skip=skip, component=component, freq=freq)
    if metric not in ("mean", "rms", "vpp", "ripple", "freq", "gain", "fc", "thd"):
        return None, f"尚未支持 {metric} 的确定性验收，请补充专用测量设置"
    out = resolve_signal(traces, out_node, exact)
    if out is None:
        return None, f"输出节点 {out_node} 缺失或不唯一，请明确选择节点并写入 raw"
    name, y = out
    t, yy = steady_window(traces, y, skip)
    if not len(yy) or not np.all(np.isfinite(yy)):
        return None, "波形数据为空或无效"
    if metric in ("mean", "rms", "vpp", "ripple"):
        if traces.analysis == "ac":
            return None, "电压统计和纹波需要工作点或瞬态分析，不能对扫频幅值计算"
        if metric == "ripple" and traces.analysis != "tran":
            return None, "纹波需要稳态瞬态波形"
        if metric in ("vpp", "ripple"):
            return float(np.ptp(yy)), ""
        value = time_mean(t, yy if metric == "mean" else yy ** 2)
        return (float(np.sqrt(max(value, 0))) if metric == "rms" else value), ""
    if metric in ("freq", "thd"):
        if traces.analysis != "tran":
            return None, "主频/失真需要瞬态波形"
        dom = dominant_freq(traces.time, y, skip)
        if dom is None:
            return None, "观测时长不足或没有可测周期信号"
        value = dom[0] if metric == "freq" else thd_ratio(traces.time, y, dom[0], skip)
        return (None, "无法计算失真") if value is None else (float(value) * (100 if metric == "thd" else 1), "")
    incoming = resolve_signal(traces, in_node, exact)
    if traces.analysis == "ac":
        yi = incoming[1] if incoming else _ac_input(netlist, in_node)
        if yi is None:
            return None, f"缺少输入 {in_node}，无法计算传递函数"
        with np.errstate(divide="ignore", invalid="ignore"):
            transfer = np.asarray(y) / np.asarray(yi)
        if not np.all(np.isfinite(transfer)):
            return None, "输入幅值为零或传递函数无效"
        n = max(2, min(5, len(transfer) // 10))
        passband = transfer[-n:] if filter_type == "highpass" else transfer[:n]
        reference = float(np.median(passband))
        if metric == "gain":
            if signed:
                cy = traces.complex_signals.get(name)
                ci = traces.complex_signals.get(incoming[0]) if incoming else None
                if cy is None or ci is None:
                    return None, "有符号增益需要输入与输出的相位数据"
                ratio = cy / ci
                band = ratio[-n:] if filter_type == "highpass" else ratio[:n]
                return float(np.median(band.real)), ""
            return reference, ""
        if traces.time is None or reference <= 0 or len(transfer) < 3:
            return None, "扫频范围不足以确定通带和截止点"
        if float(np.max(passband) - np.min(passband)) > reference * .05:
            return None, "扫频尚未覆盖平坦通带，请扩大频率范围"
        threshold = reference / np.sqrt(2)
        delta = transfer - threshold
        crossings = np.where((delta[:-1] >= 0) & (delta[1:] < 0))[0] if filter_type == "lowpass" else np.where((delta[:-1] < 0) & (delta[1:] >= 0))[0]
        if len(crossings) != 1:
            return None, "扫频范围没有唯一的 −3 dB 交点，请调整范围或选择滤波类型"
        k = int(crossings[0])
        f = np.asarray(traces.time)
        if f[k] <= 0 or f[k + 1] <= f[k]:
            return None, "频率坐标无效"
        weight = (threshold - transfer[k]) / (transfer[k + 1] - transfer[k])
        return float(np.exp(np.log(f[k]) + weight * np.log(f[k + 1] / f[k]))), ""
    if metric == "fc":
        return None, "截止频率需要 AC 扫描数据"
    if incoming is None:
        return None, f"缺少输入节点 {in_node}"
    _ti, yin = steady_window(traces, incoming[1], skip)
    if np.ptp(yin) < 1e-12:
        return None, "输入恒定，无法测量交流增益"
    value = float(np.ptp(yy) / np.ptp(yin))
    if signed and np.cov(yin, yy)[0, 1] < 0:
        value = -value
    return value, ""


def resolve_named(traces, name: str):
    """按 raw 变量名精确匹配（忽略大小写），用于 i(v1)、@r1[i] 等非节点电压。"""
    if traces is None or not name:
        return None
    wanted = name.lower().strip()
    matches = [(key, y) for key, y in traces.signals.items() if key.lower().strip() == wanted]
    if len(matches) == 1:
        return matches[0]
    if traces.complex_signals:
        matches = [(key, y) for key, y in traces.complex_signals.items() if key.lower().strip() == wanted]
        if len(matches) == 1:
            return matches[0]
    return None


def _iter_top_elements(netlist: str):
    in_control = False
    depth = 0
    for raw in netlist.splitlines():
        s = raw.strip()
        if not s or s.startswith(("*", "#")):
            continue
        low = s.lower()
        if low == ".control":
            in_control = True
            continue
        if low == ".endc":
            in_control = False
            continue
        if in_control:
            continue
        if low.startswith(".subckt"):
            depth += 1
            continue
        if low.startswith(".ends"):
            depth = max(0, depth - 1)
            continue
        if depth or s.startswith((".", "+")):
            continue
        yield s.split()


def independent_sources(netlist: str) -> list[dict]:
    found = []
    for tokens in _iter_top_elements(netlist):
        if len(tokens) < 4:
            continue
        kind = tokens[0][0].upper()
        if kind not in "VI":
            continue
        found.append({"name": tokens[0], "n1": tokens[1], "n2": tokens[2], "kind": kind,
                      "line": " ".join(tokens)})
    return found


def resistor_elements(netlist: str) -> list[dict]:
    found = []
    for tokens in _iter_top_elements(netlist):
        if len(tokens) < 4 or tokens[0][0].upper() != "R":
            continue
        found.append({"name": tokens[0], "n1": tokens[1], "n2": tokens[2], "value": tokens[3]})
    return found


def _node_voltage(traces, node: str, exact=False):
    if str(node) in ("0",) or str(node).lower() == "gnd":
        n = 1 if traces.time is None else len(traces.time)
        zeros = np.zeros(n, dtype=complex if traces.analysis == "ac" else float)
        return ("0", zeros)
    return resolve_signal(traces, node, exact)


def _as_complex(traces, name, real_arr):
    if traces.analysis == "ac":
        if name in traces.complex_signals:
            return np.asarray(traces.complex_signals[name], dtype=complex)
        return np.asarray(real_arr, dtype=complex)
    return np.asarray(real_arr, dtype=float)


def _series_pair(traces, plus, minus, exact=False):
    vp = _node_voltage(traces, plus, exact)
    vm = _node_voltage(traces, minus, exact)
    if vp is None or vm is None:
        return None
    left = _as_complex(traces, vp[0], vp[1])
    right = _as_complex(traces, vm[0], vm[1])
    if left.shape != right.shape:
        return None
    return left - right


def _source_current(traces, source: dict):
    name = source["name"]
    for candidate in (f"i({name})", f"i({name.lower()})", f"@{name.lower()}[i]", f"@{name}[i]"):
        found = resolve_named(traces, candidate)
        if found is not None:
            return found
    return None


def _pick_power_device(netlist: str, component: str, in_node: str):
    sources = independent_sources(netlist)
    resistors = resistor_elements(netlist)
    if component:
        wanted = component.lower()
        for item in sources + resistors:
            if item["name"].lower() == wanted:
                return item, ""
        return None, f"功耗元件 {component} 不存在或不唯一"
    driven = [s for s in sources if in_node.lower() in (s["n1"].lower(), s["n2"].lower())]
    if len(driven) == 1:
        return driven[0], ""
    if len(sources) == 1:
        return sources[0], ""
    if not sources and len(resistors) == 1:
        return resistors[0], ""
    return None, "功耗测量需要唯一的独立源或明确的元件位号"


def _interp_at_freq(traces, values, freq: float):
    if traces.time is None or freq <= 0 or len(traces.time) != len(values):
        return None
    f = np.asarray(traces.time, dtype=float)
    if freq < float(f[0]) or freq > float(f[-1]):
        return None
    y = np.asarray(values)
    if np.iscomplexobj(y):
        real = np.interp(np.log(freq), np.log(f), y.real)
        imag = np.interp(np.log(freq), np.log(f), y.imag)
        return complex(real, imag)
    return float(np.interp(np.log(freq), np.log(f), y))


def compute_port_metric(traces, metric, out_node="out", in_node="in", *, netlist="",
                        exact=False, skip=0.2, component="", freq=None):
    """功耗与阻抗：必须同时看到端口电压和电流，缺一不可测。"""
    if traces is None:
        return None, "没有可用的波形证据"
    if not netlist:
        return None, "功耗/阻抗测量需要网表以识别端口源"
    if metric == "zout":
        return _compute_zout(traces, out_node, exact=exact, freq=freq)
    if metric in ("impedance", "zin"):
        return _compute_zin(traces, in_node, netlist, exact=exact, freq=freq)
    return _compute_power(traces, netlist, in_node, component, exact=exact, skip=skip, freq=freq)


def _compute_power(traces, netlist, in_node, component, *, exact=False, skip=0.2, freq=None):
    device, error = _pick_power_device(netlist, component, in_node)
    if device is None:
        return None, error
    voltage = _series_pair(traces, device["n1"], device["n2"], exact)
    if voltage is None:
        return None, f"缺少 {device['name']} 两端电压，无法计算功耗"
    if device["name"][0].upper() == "R":
        current = resolve_named(traces, f"@{device['name'].lower()}[i]") or resolve_named(traces, f"@{device['name']}[i]")
        if current is None:
            return None, f"缺少电阻 {device['name']} 的电流，无法计算功耗"
        i_arr = _as_complex(traces, current[0], current[1])
        # 电阻电流方向与 n1→n2 电压一致时，耗散功率为 V*I。
        inst = voltage * i_arr
        delivered = False
    else:
        current = _source_current(traces, device)
        if current is None:
            return None, f"缺少独立源 {device['name']} 的电流，无法计算功耗"
        i_arr = _as_complex(traces, current[0], current[1])
        # SPICE 电压源电流从正端流入源内，源向外供电时 i(V) 为负。
        inst = -voltage * i_arr
        delivered = True
    if voltage.shape != i_arr.shape:
        return None, "电压与电流长度不一致"
    if traces.analysis == "ac":
        if freq is None:
            return None, "交流功耗随频率变化，需要指定测量频率"
        v_f = _interp_at_freq(traces, voltage, float(freq))
        i_f = _interp_at_freq(traces, i_arr, float(freq))
        if v_f is None or i_f is None:
            return None, "扫频范围未覆盖功耗测量频率"
        # AC 幅值按峰值，平均功率取 1/2 Re(V I*)。
        avg = 0.5 * ((-v_f * np.conj(i_f)) if delivered else (v_f * np.conj(i_f))).real
        value = float(avg)
    elif traces.analysis == "tran":
        t, yy = steady_window(traces, np.real(inst), skip)
        if t is None or not len(yy) or not np.all(np.isfinite(yy)):
            return None, "瞬态功耗窗口无效"
        value = float(time_mean(t, yy))
    else:
        sample = np.real(inst).reshape(-1)
        if sample.size != 1 or not np.isfinite(sample[0]):
            return None, "工作点功耗数据无效"
        value = float(sample[0])
    if not np.isfinite(value):
        return None, "功耗测量结果无效"
    return value, ""


def _drive_source(netlist: str, node: str):
    sources = [s for s in independent_sources(netlist)
               if node.lower() in (s["n1"].lower(), s["n2"].lower())]
    if len(sources) != 1:
        return None, f"节点 {node} 上没有唯一的独立驱动源，无法测量阻抗"
    return sources[0], ""


def _compute_zin(traces, in_node, netlist, *, exact=False, freq=None):
    source, error = _drive_source(netlist, in_node)
    if source is None:
        return None, error
    voltage = _series_pair(traces, source["n1"], source["n2"], exact)
    current = _source_current(traces, source)
    if voltage is None or current is None:
        return None, f"缺少输入端口电压或源电流，无法测量阻抗"
    i_arr = _as_complex(traces, current[0], current[1])
    # 流入电路的电流与源电流符号相反。
    i_in = -i_arr
    if traces.analysis == "ac":
        if freq is None:
            return None, "交流阻抗随频率变化，需要指定测量频率；未指定时改用直流工作点"
        v_f = _interp_at_freq(traces, voltage, float(freq))
        i_f = _interp_at_freq(traces, i_in, float(freq))
        if v_f is None or i_f is None:
            return None, "扫频范围未覆盖阻抗测量频率"
        if abs(i_f) < 1e-18:
            return None, "输入电流过小，阻抗无法稳定测量"
        value = float(abs(v_f / i_f))
    elif traces.analysis == "op":
        v = float(np.real(np.asarray(voltage).reshape(-1)[0]))
        i = float(np.real(np.asarray(i_in).reshape(-1)[0]))
        if abs(i) < 1e-18:
            return None, "输入电流过小，阻抗无法稳定测量"
        value = float(abs(v / i))
    else:
        return None, "阻抗需要工作点或指定频率的交流测量，不能从瞬态波形直接判定"
    if not np.isfinite(value):
        return None, "阻抗测量结果无效"
    return value, ""


def _compute_zout(traces, out_node, *, exact=False, freq=None):
    if traces.analysis != "ac":
        return None, "输出阻抗需要专用交流测量"
    voltage = resolve_signal(traces, out_node, exact)
    current = resolve_named(traces, "i(vpzout)")
    if voltage is None or current is None:
        return None, "缺少输出阻抗测试电压或电流"
    v_arr = _as_complex(traces, voltage[0], voltage[1])
    i_arr = -_as_complex(traces, current[0], current[1])
    if freq is None:
        # 未指定频率时，仅当全频段阻抗平坦才给出单一数值。
        with np.errstate(divide="ignore", invalid="ignore"):
            mag = np.abs(v_arr / i_arr)
        if not np.all(np.isfinite(mag)) or mag.size == 0:
            return None, "输出阻抗扫频数据无效"
        if float(np.max(mag) - np.min(mag)) > max(float(np.median(mag)) * 0.05, 1e-9):
            return None, "输出阻抗随频率变化，需要指定测量频率"
        return float(np.median(mag)), ""
    v_f = _interp_at_freq(traces, v_arr, float(freq))
    i_f = _interp_at_freq(traces, i_arr, float(freq))
    if v_f is None or i_f is None or abs(i_f) < 1e-18:
        return None, "输出阻抗在指定频率无法测量"
    value = float(abs(v_f / i_f))
    if not np.isfinite(value):
        return None, "输出阻抗测量结果无效"
    return value, ""
