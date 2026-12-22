"""局部走线提案：模型只许给命名网络或失败区域提交结构化线段。

整板铜皮和 .kicad_pcb 仍然禁止。每一份提案先过几何、制造底线、
连通/短路和电路意图检查；失败就记录并丢弃，不替换 Freerouting 的结果，
也不放宽线宽、净距或过孔。其余网络仍由 Freerouting 布线。
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from pathlib import Path

from .. import llm
from .constraints import _issue, _num
from . import kicad_backend

_MAX_NETS = 2
_MAX_TRACES = 16
_MAX_VIAS = 8
_MAX_POINTS = 12
_LAYERS = {"F.Cu", "B.Cu"}
_TOP_KEYS = {"scope", "traces", "vias"}
_RELAX_KEYS = {
    "clearance_mm", "track_mm", "via_drill_mm", "via_diameter_mm",
    "relax_clearance", "relax_track", "relax_via", "rules", "manufacturing_floor",
}
_FORBIDDEN_KEYS = {
    "kicad_pcb", "pcb", "copper", "zones", "tracks", "board", "ses", "dsn",
}
_TRACE_KEYS = {"net", "layer", "width_mm", "points"}
_VIA_KEYS = {"net", "x", "y", "drill_mm", "diameter_mm"}
_SCOPE_KEYS = {"kind", "nets", "region_mm"}
_REGION_KEYS = {"x", "y", "w", "h"}
_PITCH = re.compile(r"P([0-9]+(?:\.[0-9]+)?)mm", re.I)
_JOIN = 0.35  # 毫米：端点落到焊盘/过孔上的接合半径


def consider(spec: dict, rules: dict, agent: dict | None, archive: Path, *,
             kicad=None, pcb: Path | None = None, preview: dict | None = None,
             failed_nets: list[str] | None = None, attempt: int = 1) -> dict:
    """向模型要一份局部走线。不可用或未通过检查时 applied=False，调用方继续 Freerouting。"""
    opts = agent or {}
    folder = Path(archive) / "agent" / f"local-traces-{attempt}"
    folder.mkdir(parents=True, exist_ok=True)
    allowed = allowed_nets(spec, rules, failed_nets)
    geometry = board_geometry(spec, preview)
    record = {
        "source": "none",
        "fallback": None,
        "applied": False,
        "accepted": False,
        "provider": None,
        "prompt_sha256": None,
        "allowed_nets": allowed,
        "raw_proposal": None,
        "checks": None,
        "note": "局部走线未采用，其余布线仍走 Freerouting。",
        "note_en": "Local traces were not kept. Freerouting still routes the board.",
    }
    if not allowed:
        record["fallback"] = "no_named_scope"
        _archive(folder, record, None, {"ok": False, "errors": [
            _issue("scope", "没有可点名的局部网络，跳过局部走线")]})
        return record

    system, user = _prompt(spec, rules, geometry, allowed, failed_nets)
    record["prompt_sha256"] = _sha(system + "\n" + user)
    try:
        raw, provider = _invoke(system, user, opts)
        record["raw_proposal"] = raw
        record["provider"] = provider
        record["source"] = "model"
    except Exception as exc:  # noqa: BLE001 —— 模型失败必须退回 Freerouting
        record["fallback"] = "model_unavailable"
        record["provider"] = {"provider": "unavailable", "model": ""}
        record["checks"] = {"ok": False, "errors": [_issue("model", str(exc)[:300])]}
        record["note"] = "模型不可用，局部走线未提出，退回 Freerouting 布完整板。"
        record["note_en"] = "The model was unavailable, so local traces were skipped and Freerouting routed the board."
        _archive(folder, record, None, record["checks"])
        return record

    checks = validate_proposal(raw, spec, rules, geometry, allowed)
    record["checks"] = checks
    if not checks["ok"]:
        record["fallback"] = "proposal_rejected"
        record["note"] = "局部走线提案未通过检查，已拒绝，不替换 Freerouting 的结果。"
        record["note_en"] = "The local-trace proposal failed checks and was rejected. Freerouting's path is unchanged."
        _archive(folder, record, raw, checks)
        return record

    applied = {"ok": True, "detail": "validated_only"}
    if kicad is not None and pcb is not None:
        ok, detail = kicad_backend.apply_local_traces(kicad, pcb, checks["normalized"], Path(archive) / "final")
        applied = {"ok": ok, "detail": str(detail)[:400]}
        if not ok:
            record["fallback"] = "apply_failed"
            record["checks"] = {"ok": False, "errors": [
                _issue("apply", "局部走线未能写入板文件：" + str(detail)[:200])],
                "prior": checks}
            record["note"] = "局部走线写入失败，已放弃该提案，退回 Freerouting。"
            record["note_en"] = "Local traces could not be written to the board. The proposal was dropped and Freerouting continues."
            _archive(folder, record, raw, record["checks"], applied)
            return record
        if hasattr(kicad, "cli"):
            drc_path = folder / "drc.json"
            try:
                drc = kicad_backend.drc(kicad, pcb, drc_path)
            except Exception as exc:  # noqa: BLE001
                drc = {"ok": False, "violations": None, "unconnected": None, "error": str(exc)[:200]}
            applied["drc"] = {k: drc.get(k) for k in ("ok", "violations", "unconnected")}
            # 未布通在局部预布线阶段是预期的；只把制造/短路类错误当成否决。
            errors = drc.get("violations")
            if errors:
                kicad_backend.clear_tracks(kicad, pcb, Path(archive) / "final")
                record["fallback"] = "drc_rejected"
                record["checks"] = {"ok": False, "errors": [
                    _issue("drc", f"局部走线写入后 DRC 报 {errors} 条错误")],
                    "prior": checks, "drc": applied["drc"]}
                record["note"] = "局部走线未通过 DRC，已从板上清除，退回 Freerouting。"
                record["note_en"] = "Local traces failed DRC, were removed, and Freerouting continues."
                _archive(folder, record, raw, record["checks"], applied)
                return record

    record["accepted"] = True
    record["applied"] = True
    record["fallback"] = None
    record["normalized"] = checks["normalized"]
    record["note"] = "局部走线提案已通过检查并保留。其余网络仍由 Freerouting 布线。"
    record["note_en"] = "The local-trace proposal passed checks and was kept. Freerouting still routes the remaining nets."
    _archive(folder, record, raw, checks, applied)
    return record


def allowed_nets(spec: dict, rules: dict, failed_nets: list[str] | None = None) -> list[str]:
    """本轮允许点名的网络：失败网络优先，否则电源/地和禁布意图网络。最多 2 个。"""
    known = [str(n) for n in spec.get("nets") or []]
    known_set = set(known)
    ordered: list[str] = []

    def add(name: str) -> None:
        if name in known_set and name not in ordered:
            ordered.append(name)

    for net in failed_nets or []:
        add(str(net))
    if not ordered:
        for cls in rules.get("net_classes") or []:
            if str(cls.get("name") or "") in {"Power", "Ground"}:
                for net in cls.get("nets") or []:
                    add(str(net))
        for intent in rules.get("keepout_intents") or []:
            add(str(intent.get("net") or ""))
        if not ordered:
            for net in known:
                if net != "GND":
                    add(net)
                    break
    return ordered[:_MAX_NETS]


def board_geometry(spec: dict, preview: dict | None = None) -> dict:
    """焊盘几何：板文件预览优先；预览缺失或坐标挤在原点时，用封装脚距估算。"""
    pads = []
    if preview and _preview_usable(preview):
        for pad in preview.get("pads") or []:
            pads.append({
                "ref": pad.get("ref"), "pad_no": str(pad.get("pad_no") or ""),
                "net": pad.get("net") or "",
                "x": float(pad["x"]), "y": float(pad["y"]),
                "w": float(pad.get("w") or 1.0), "h": float(pad.get("h") or 1.0),
            })
    else:
        pads = estimate_pads(spec)
    tracks = []
    for tr in (preview or {}).get("tracks") or []:
        tracks.append(tr)
    vias = []
    for via in (preview or {}).get("vias") or []:
        vias.append(via)
    return {
        "size_mm": [float(spec["size_mm"][0]), float(spec["size_mm"][1])],
        "pads": pads,
        "tracks": tracks,
        "vias": vias,
        "keepouts": list(spec.get("keepouts") or []),
    }


def estimate_pads(spec: dict) -> list[dict]:
    pads = []
    for comp in spec.get("components") or []:
        nets = list(comp.get("pads") or [])
        offsets = _pad_offsets(comp, len(nets))
        rot = math.radians(float(comp.get("rot") or 0))
        cx, cy = float(comp.get("x") or 0), float(comp.get("y") or 0)
        for index, net in enumerate(nets):
            lx, ly, pw, ph = offsets[index]
            bx = cx + lx * math.cos(rot) - ly * math.sin(rot)
            by = cy + lx * math.sin(rot) + ly * math.cos(rot)
            pads.append({
                "ref": comp["ref"], "pad_no": str(index + 1), "net": net or "",
                "x": round(bx, 3), "y": round(by, 3), "w": pw, "h": ph,
            })
    return pads


def validate_proposal(raw, spec: dict, rules: dict, geometry: dict,
                      allowed: list[str]) -> dict:
    """检查一份局部走线提案。返回 {ok, errors, checks, normalized}。"""
    errors: list[dict] = []
    checks = {
        "schema": {"ok": False},
        "scope": {"ok": False},
        "manufacturing": {"ok": False},
        "geometry": {"ok": False},
        "connectivity": {"ok": False},
        "intent": {"ok": False},
    }
    if not isinstance(raw, dict):
        errors.append(_issue("proposal", "局部走线提案必须是 JSON 对象"))
        return _result(errors, checks, None)

    extra = set(raw) - _TOP_KEYS
    relax = sorted(k for k in extra if k in _RELAX_KEYS or str(k).startswith("relax_"))
    forbidden = sorted(k for k in extra if k in _FORBIDDEN_KEYS)
    unknown = sorted(k for k in extra if k not in _RELAX_KEYS and k not in _FORBIDDEN_KEYS
                     and not str(k).startswith("relax_"))
    if relax:
        errors.append(_issue("relax", "提案试图改制造规则：" + ", ".join(relax)))
    if forbidden:
        errors.append(_issue("forbidden", "禁止整板铜皮或板文件字段：" + ", ".join(forbidden)))
    if unknown:
        errors.append(_issue("proposal", "提案含未允许的字段：" + ", ".join(unknown)))

    scope = raw.get("scope")
    named, region = _check_scope(scope, spec, allowed, errors)
    traces = raw.get("traces")
    vias = raw.get("vias") if "vias" in raw else []
    if not isinstance(traces, list) or not traces:
        errors.append(_issue("proposal", "traces 必须是非空数组"))
        traces = []
    if not isinstance(vias, list):
        errors.append(_issue("proposal", "vias 必须是数组"))
        vias = []
    if len(traces) > _MAX_TRACES:
        errors.append(_issue("scope", f"局部走线最多 {_MAX_TRACES} 条折线"))
    if len(vias) > _MAX_VIAS:
        errors.append(_issue("scope", f"局部过孔最多 {_MAX_VIAS} 个"))

    floor_t = float(rules["track_mm"])
    floor_c = float(rules["clearance_mm"])
    floor_drill = float(rules["via_drill_mm"])
    floor_dia = float(rules.get("via_diameter_mm") or (floor_drill + 0.3))
    class_of = _net_class_map(rules)

    norm_traces = []
    for index, item in enumerate(traces):
        parsed = _parse_trace(item, index, named, floor_t, class_of, errors)
        if parsed:
            norm_traces.append(parsed)
    norm_vias = []
    for index, item in enumerate(vias):
        parsed = _parse_via(item, index, named, floor_drill, floor_dia, errors)
        if parsed:
            norm_vias.append(parsed)

    checks["schema"] = {"ok": not any(e["code"] in {"proposal", "type", "range", "forbidden"} for e in errors)}
    checks["scope"] = {"ok": bool(named) and not any(e["code"] == "scope" for e in errors)}
    checks["manufacturing"] = {"ok": not any(e["code"] in {"relax", "track", "via"} for e in errors)}

    if named and (norm_traces or norm_vias):
        _check_geometry(norm_traces, norm_vias, geometry, region, floor_c, class_of, errors)
        _check_connectivity(norm_traces, norm_vias, geometry, named, errors)
        _check_intent(norm_traces, norm_vias, spec, named, errors)

    checks["geometry"] = {"ok": not any(e["code"] in {"geometry", "clearance", "keepout", "edge"} for e in errors)}
    checks["connectivity"] = {"ok": not any(e["code"] in {"short", "connectivity", "net"} for e in errors)}
    checks["intent"] = {"ok": not any(e["code"] in {"intent", "scope"} for e in errors)}
    normalized = None
    if not errors:
        normalized = {"scope": {"kind": scope.get("kind"), "nets": named,
                                "region_mm": region},
                      "traces": norm_traces, "vias": norm_vias}
    return _result(errors, checks, normalized)


def failed_nets_from_evidence(evidence: dict | None, spec: dict) -> list[str]:
    """从布线/DRC 证据里抽出可点名的失败网络。抽不到就退回板上信号网。"""
    found: list[str] = []
    known = set(spec.get("nets") or [])
    blob = json.dumps(evidence or {}, ensure_ascii=False)
    for net in sorted(known, key=len, reverse=True):
        if net and net in blob and net not in found:
            found.append(net)
    if not found:
        found = [n for n in spec.get("nets") or [] if n != "GND"][:_MAX_NETS]
    return found[:_MAX_NETS]


def strip_after_dsn(kicad, pcb: Path, workdir: Path) -> tuple[bool, str]:
    """DSN 已带走锁定的局部走线后，清空板上铜，避免 SES 回导叠线。"""
    if kicad is None or pcb is None:
        return True, "skipped"
    return kicad_backend.clear_tracks(kicad, pcb, workdir)


def restore_kept(kicad, pcb: Path, record: dict, workdir: Path) -> tuple[bool, str]:
    """SES 回导后若局部走线没出现在板上，再写回去，避免提案被布线器丢掉。"""
    if not record.get("applied") or not record.get("normalized"):
        return True, "none"
    preview = kicad_backend.preview_from_pcb(pcb) if pcb and Path(pcb).is_file() else None
    if preview and _kept_present(preview, record["normalized"]):
        return True, "present"
    if kicad is None:
        return True, "no_kicad"
    return kicad_backend.apply_local_traces(kicad, pcb, record["normalized"], workdir)


def _kept_present(preview: dict, normalized: dict) -> bool:
    tracks = preview.get("tracks") or []
    if not tracks:
        return False
    for tr in normalized.get("traces") or []:
        pts = tr["points"]
        hit = False
        for a, b in zip(pts, pts[1:]):
            for seg in tracks:
                if (_near(seg.get("x1"), seg.get("y1"), a[0], a[1])
                        and _near(seg.get("x2"), seg.get("y2"), b[0], b[1])) or (
                        _near(seg.get("x1"), seg.get("y1"), b[0], b[1])
                        and _near(seg.get("x2"), seg.get("y2"), a[0], a[1])):
                    hit = True
                    break
            if hit:
                break
        if not hit:
            return False
    return True


def _near(x1, y1, x2, y2, tol: float = 0.15) -> bool:
    try:
        return abs(float(x1) - float(x2)) <= tol and abs(float(y1) - float(y2)) <= tol
    except (TypeError, ValueError):
        return False


def _prompt(spec: dict, rules: dict, geometry: dict, allowed: list[str],
            failed_nets: list[str] | None) -> tuple[str, str]:
    system = (
        "你是 VoltProof 的实验性 PCB 局部走线助手。只输出一个 JSON 对象，"
        "为点名的网络或失败区域提出局部线段和过孔。不要输出整板铜皮、"
        "tracks 数组或 kicad_pcb。不能放宽线宽、净距或过孔。"
        "其余网络由 Freerouting 布线。json"
    )
    brief = {
        "allowed_nets": allowed,
        "failed_nets": failed_nets or [],
        "board_mm": spec.get("size_mm"),
        "pads": [
            {"ref": p["ref"], "pad": p["pad_no"], "net": p["net"],
             "x": p["x"], "y": p["y"]}
            for p in geometry.get("pads") or []
            if p.get("net") in set(allowed) or True
        ][:80],
        "keepouts": spec.get("keepouts") or [],
        "manufacturing_floor": {
            "track_mm": rules.get("track_mm"),
            "clearance_mm": rules.get("clearance_mm"),
            "via_drill_mm": rules.get("via_drill_mm"),
            "via_diameter_mm": rules.get("via_diameter_mm"),
        },
        "format": {
            "scope": {"kind": "net", "nets": allowed[:1]},
            "traces": [{"net": allowed[0], "layer": "F.Cu", "width_mm": rules.get("track_mm"),
                        "points": [[0, 0], [1, 0]]}],
            "vias": [],
        },
        "forbidden": ["kicad_pcb", "relax_clearance", "relax_track", "relax_via",
                      "whole_board_copper"],
    }
    user = (
        "请只为 allowed_nets 里的网络提出局部走线。scope.kind 只能是 net 或 region。"
        "region 必须带 region_mm 和 nets。不要布完整板。\n"
        + json.dumps(brief, ensure_ascii=False)
    )
    return system, user


def _invoke(system: str, user: str, opts: dict):
    hook = opts.get("local_traces")
    if hook is not None:
        return hook({"system": system, "user": user}), {"provider": "mock", "model": "mock"}
    cfg = llm.current_config()
    raw = llm.chat_json(system, user, max_tokens=2500, thinking=False)
    return raw, {"provider": cfg.get("base_url") or "", "model": cfg.get("model") or ""}


def _check_scope(scope, spec: dict, allowed: list[str], errors: list[dict]):
    if not isinstance(scope, dict):
        errors.append(_issue("scope", "scope 必须是对象，并点名网络或区域"))
        return [], None
    extra = set(scope) - _SCOPE_KEYS
    if extra:
        errors.append(_issue("scope", "scope 含未允许的字段：" + ", ".join(sorted(extra))))
    kind = scope.get("kind")
    if kind not in {"net", "region"}:
        errors.append(_issue("scope", "scope.kind 只能是 net 或 region"))
    nets = scope.get("nets")
    if not isinstance(nets, list) or not nets:
        errors.append(_issue("scope", "必须点名至少一个网络"))
        return [], None
    named = []
    known = set(spec.get("nets") or [])
    for net in nets:
        name = str(net)
        if name not in known:
            errors.append(_issue("intent", f"网络 {name} 不在已验证电路的网表里", net=name))
        elif name not in allowed:
            errors.append(_issue("scope", f"网络 {name} 不在本轮允许的局部范围 {allowed}", net=name))
        else:
            named.append(name)
    if len(set(named)) > _MAX_NETS:
        errors.append(_issue("scope", f"一轮最多点名 {_MAX_NETS} 个网络"))
    board_nets = [n for n in spec.get("nets") or [] if n]
    if board_nets and set(named) >= set(board_nets) and len(board_nets) > _MAX_NETS:
        errors.append(_issue("scope", "不能把整板所有网络都当作局部范围"))
    region = None
    if kind == "region":
        raw_region = scope.get("region_mm")
        if not isinstance(raw_region, dict):
            errors.append(_issue("scope", "region 范围必须提供 region_mm"))
        else:
            extra_r = set(raw_region) - _REGION_KEYS
            if extra_r:
                errors.append(_issue("scope", "region_mm 含未允许的字段"))
            x = _num(raw_region.get("x"), -1, 500, "region.x", errors)
            y = _num(raw_region.get("y"), -1, 500, "region.y", errors)
            w = _num(raw_region.get("w"), 0.5, 500, "region.w", errors)
            h = _num(raw_region.get("h"), 0.5, 500, "region.h", errors)
            if None not in (x, y, w, h):
                board_w, board_h = float(spec["size_mm"][0]), float(spec["size_mm"][1])
                if w * h > 0.5 * board_w * board_h + 1e-6:
                    errors.append(_issue("scope", "局部区域不能覆盖半块板以上"))
                region = {"x": x, "y": y, "w": w, "h": h}
    elif scope.get("region_mm") is not None:
        errors.append(_issue("scope", "kind=net 时不要提供 region_mm"))
    return named, region


def _parse_trace(item, index: int, named: list[str], floor_t: float,
                 class_of: dict, errors: list[dict]) -> dict | None:
    if not isinstance(item, dict):
        errors.append(_issue("proposal", f"traces[{index}] 必须是对象"))
        return None
    extra = set(item) - _TRACE_KEYS
    if extra & _RELAX_KEYS or any(str(k).startswith("relax_") for k in extra):
        errors.append(_issue("relax", f"traces[{index}] 试图改制造规则"))
    elif extra:
        errors.append(_issue("proposal", f"traces[{index}] 含未允许的字段 {sorted(extra)}"))
    net = str(item.get("net") or "")
    if net not in named:
        errors.append(_issue("scope", f"traces[{index}] 的网络 {net} 不在点名范围", net=net))
    layer = str(item.get("layer") or "")
    if layer not in _LAYERS:
        errors.append(_issue("geometry", f"traces[{index}] 的层 {layer} 只能是 F.Cu 或 B.Cu"))
    width = item.get("width_mm", floor_t)
    width_n = _num(width, 0.01, 10, f"traces[{index}].width_mm", errors)
    need = max(floor_t, float((class_of.get(net) or {}).get("track_mm") or floor_t))
    if width_n is not None and width_n + 1e-9 < need:
        errors.append(_issue(
            "relax",
            f"traces[{index}] 线宽 {width_n}mm 低于制造底线或网络类 {need}mm"))
    points = item.get("points")
    parsed_pts = []
    if not isinstance(points, list) or len(points) < 2:
        errors.append(_issue("geometry", f"traces[{index}] 至少要有两个点"))
    elif len(points) > _MAX_POINTS:
        errors.append(_issue("scope", f"traces[{index}] 点数超过 {_MAX_POINTS}"))
    else:
        for pi, pt in enumerate(points):
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                errors.append(_issue("geometry", f"traces[{index}].points[{pi}] 必须是 [x, y]"))
                continue
            x = _num(pt[0], -1, 500, f"traces[{index}].points[{pi}].x", errors)
            y = _num(pt[1], -1, 500, f"traces[{index}].points[{pi}].y", errors)
            if x is not None and y is not None:
                parsed_pts.append([round(x, 3), round(y, 3)])
        for a, b in zip(parsed_pts, parsed_pts[1:]):
            if math.hypot(a[0] - b[0], a[1] - b[1]) < 0.05:
                errors.append(_issue("geometry", f"traces[{index}] 含零长度线段"))
    if width_n is None or len(parsed_pts) < 2:
        return None
    return {"net": net, "layer": layer, "width_mm": width_n, "points": parsed_pts}


def _parse_via(item, index: int, named: list[str], floor_drill: float, floor_dia: float,
               errors: list[dict]) -> dict | None:
    if not isinstance(item, dict):
        errors.append(_issue("proposal", f"vias[{index}] 必须是对象"))
        return None
    extra = set(item) - _VIA_KEYS
    if extra & _RELAX_KEYS or any(str(k).startswith("relax_") for k in extra):
        errors.append(_issue("relax", f"vias[{index}] 试图改制造规则"))
    elif extra:
        errors.append(_issue("proposal", f"vias[{index}] 含未允许的字段 {sorted(extra)}"))
    net = str(item.get("net") or "")
    if net not in named:
        errors.append(_issue("scope", f"vias[{index}] 的网络 {net} 不在点名范围", net=net))
    x = _num(item.get("x"), -1, 500, f"vias[{index}].x", errors)
    y = _num(item.get("y"), -1, 500, f"vias[{index}].y", errors)
    drill = item.get("drill_mm", floor_drill)
    dia = item.get("diameter_mm", floor_dia)
    drill_n = _num(drill, 0.05, 6, f"vias[{index}].drill_mm", errors)
    dia_n = _num(dia, 0.05, 8, f"vias[{index}].diameter_mm", errors)
    if drill_n is not None and drill_n + 1e-9 < floor_drill:
        errors.append(_issue("relax", f"vias[{index}] 钻孔 {drill_n}mm 低于制造底线 {floor_drill}mm"))
    if dia_n is not None and dia_n + 1e-9 < floor_dia:
        errors.append(_issue("relax", f"vias[{index}] 外径 {dia_n}mm 低于制造底线 {floor_dia}mm"))
    if None in (x, y, drill_n, dia_n):
        return None
    return {"net": net, "x": round(x, 3), "y": round(y, 3),
            "drill_mm": drill_n, "diameter_mm": dia_n}


def _check_geometry(traces, vias, geometry, region, floor_c, class_of, errors) -> None:
    width, height = geometry["size_mm"]
    pads = geometry.get("pads") or []
    keepouts = geometry.get("keepouts") or []
    segments = []
    for tr in traces:
        need_c = max(floor_c, float((class_of.get(tr["net"]) or {}).get("clearance_mm") or floor_c))
        for a, b in zip(tr["points"], tr["points"][1:]):
            segments.append({**tr, "a": a, "b": b, "clearance_mm": need_c})
            for pt in (a, b):
                if not (0.2 <= pt[0] <= width - 0.2 and 0.2 <= pt[1] <= height - 0.2):
                    errors.append(_issue("edge", f"走线点 {pt} 太靠近板边或在板外"))
                if region and not _in_region(pt, region, 0.05):
                    errors.append(_issue("scope", f"走线点 {pt} 超出点名区域"))
            for ko in keepouts:
                if ko.get("net") and ko.get("net") == tr["net"]:
                    continue
                if _seg_hits_rect(a, b, ko, tr["width_mm"] / 2):
                    errors.append(_issue("keepout", f"网络 {tr['net']} 的走线进入禁布区"))
            for pad in pads:
                if pad.get("net") == tr["net"]:
                    continue
                dist = _seg_point_dist(a, b, pad["x"], pad["y"])
                pad_r = 0.5 * max(float(pad.get("w") or 1), float(pad.get("h") or 1))
                if dist + 1e-9 < pad_r + tr["width_mm"] / 2 + need_c:
                    errors.append(_issue(
                        "clearance",
                        f"网络 {tr['net']} 的走线距 {pad['ref']} 焊盘{pad['pad_no']} 过近"))
    for i, s1 in enumerate(segments):
        for s2 in segments[i + 1:]:
            if s1["net"] == s2["net"] and s1["layer"] == s2["layer"]:
                continue
            if s1["layer"] != s2["layer"]:
                continue
            need = max(s1["clearance_mm"], s2["clearance_mm"])
            dist = _seg_seg_dist(s1["a"], s1["b"], s2["a"], s2["b"])
            if dist + 1e-9 < s1["width_mm"] / 2 + s2["width_mm"] / 2 + need:
                errors.append(_issue("clearance", f"网络 {s1['net']} 与 {s2['net']} 的走线净距不足"))
    for via in vias:
        if not (0.2 <= via["x"] <= width - 0.2 and 0.2 <= via["y"] <= height - 0.2):
            errors.append(_issue("edge", f"过孔 ({via['x']},{via['y']}) 太靠近板边或在板外"))
        if region and not _in_region([via["x"], via["y"]], region, 0.05):
            errors.append(_issue("scope", "过孔超出点名区域"))
        for pad in pads:
            if pad.get("net") == via["net"]:
                continue
            dist = math.hypot(via["x"] - pad["x"], via["y"] - pad["y"])
            pad_r = 0.5 * max(float(pad.get("w") or 1), float(pad.get("h") or 1))
            if dist + 1e-9 < pad_r + via["diameter_mm"] / 2 + floor_c:
                errors.append(_issue("clearance", f"过孔距 {pad['ref']} 异网焊盘过近"))
        for seg in segments:
            if seg["net"] == via["net"]:
                continue
            dist = _seg_point_dist(seg["a"], seg["b"], via["x"], via["y"])
            if dist + 1e-9 < via["diameter_mm"] / 2 + seg["width_mm"] / 2 + floor_c:
                errors.append(_issue("clearance", f"过孔与网络 {seg['net']} 的走线净距不足"))
        for ko in keepouts:
            if ko.get("net") and ko.get("net") == via["net"]:
                continue
            if _point_in_rect(via["x"], via["y"], ko, via["diameter_mm"] / 2):
                errors.append(_issue("keepout", "过孔进入禁布区"))


def _check_connectivity(traces, vias, geometry, named, errors) -> None:
    pads = geometry.get("pads") or []
    for tr in traces:
        if not _touches_net_copper(tr["points"][0], tr["net"], pads, traces, vias) and \
                not _touches_net_copper(tr["points"][-1], tr["net"], pads, traces, vias):
            # 折线中间点也可以接到焊盘
            if not any(_touches_net_copper(pt, tr["net"], pads, traces, vias) for pt in tr["points"]):
                errors.append(_issue("connectivity", f"网络 {tr['net']} 的走线没有接到该网焊盘或过孔"))
        for pt in (tr["points"][0], tr["points"][-1]):
            other = _pad_at(pt, pads, exclude_net=tr["net"])
            if other:
                errors.append(_issue(
                    "short",
                    f"网络 {tr['net']} 的走线碰到 {other['ref']} 的 {other['net']} 焊盘"))
    for via in vias:
        others = [p for p in pads if p.get("net") and p.get("net") != via["net"]
                  and math.hypot(via["x"] - p["x"], via["y"] - p["y"]) <= _JOIN]
        if others:
            errors.append(_issue("short", f"过孔碰到异网焊盘 {others[0]['ref']}"))
        same = _touches_net_copper([via["x"], via["y"]], via["net"], pads, traces, vias, skip_via=via)
        if not same:
            errors.append(_issue("connectivity", f"网络 {via['net']} 的过孔没有接到该网铜皮"))
    for net in named:
        if not any(p.get("net") == net for p in pads):
            errors.append(_issue("intent", f"点名网络 {net} 在板上没有焊盘", net=net))


def _check_intent(traces, vias, spec, named, errors) -> None:
    known = set(spec.get("nets") or [])
    for item in list(traces) + list(vias):
        if item["net"] not in known:
            errors.append(_issue("intent", f"网络 {item['net']} 与已验证网表不一致", net=item["net"]))
        if item["net"] not in named:
            errors.append(_issue("intent", f"网络 {item['net']} 超出本轮局部范围", net=item["net"]))


def _touches_net_copper(pt, net, pads, traces, vias, skip_via=None) -> bool:
    for pad in pads:
        if pad.get("net") == net and math.hypot(pt[0] - pad["x"], pt[1] - pad["y"]) <= max(_JOIN, 0.5 * max(pad["w"], pad["h"])):
            return True
    for via in vias:
        if skip_via is not None and via is skip_via:
            continue
        if via["net"] == net and math.hypot(pt[0] - via["x"], pt[1] - via["y"]) <= _JOIN:
            return True
    for tr in traces:
        if tr["net"] != net:
            continue
        for a, b in zip(tr["points"], tr["points"][1:]):
            if _seg_point_dist(a, b, pt[0], pt[1]) <= _JOIN:
                # 自身端点也算碰到自己，调用方已排除“只碰自己”的情形：
                # 这里要求碰到别的铜，所以跳过刚好是本折线端点且没有焊盘的情况。
                if math.hypot(pt[0] - a[0], pt[1] - a[1]) > 1e-6 and math.hypot(pt[0] - b[0], pt[1] - b[1]) > 1e-6:
                    return True
    return False


def _pad_at(pt, pads, exclude_net: str):
    for pad in pads:
        if pad.get("net") == exclude_net:
            continue
        radius = max(_JOIN, 0.45 * max(float(pad.get("w") or 1), float(pad.get("h") or 1)))
        if math.hypot(pt[0] - pad["x"], pt[1] - pad["y"]) <= radius:
            return pad
    return None


def _pad_offsets(comp: dict, n: int) -> list[tuple[float, float, float, float]]:
    fp = str(comp.get("footprint") or "")
    part = str(comp.get("part") or "")
    pitch = 2.54
    match = _PITCH.search(fp)
    if match:
        pitch = float(match.group(1))
    if "DIP-8" in fp or part.startswith("LM358_DIP"):
        coords = []
        for i in range(4):
            coords.append((-3.81, -3.81 + i * 2.54, 1.6, 1.6))
        for i in range(4):
            coords.append((3.81, 3.81 - i * 2.54, 1.6, 1.6))
        return coords[:n] or [(0, 0, 1.6, 1.6)]
    if "SOIC-8" in fp or part.startswith("LM358_SOIC"):
        coords = []
        for i in range(4):
            coords.append((-2.7, -1.905 + i * 1.27, 1.5, 0.6))
        for i in range(4):
            coords.append((2.7, 1.905 - i * 1.27, 1.5, 0.6))
        return coords[:n] or [(0, 0, 1.5, 0.6)]
    if "PinHeader" in fp or part.startswith("CONN_"):
        if n <= 1:
            return [(0.0, 0.0, 1.7, 1.7)]
        return [(0.0, i * pitch, 1.7, 1.7) for i in range(n)]
    if n == 2:
        # KiCad 轴向电阻/瓷片电容的原点在 1 脚，2 脚沿 +X 走出脚距。
        span = pitch if pitch else 2.54
        return [(0.0, 0.0, 1.6, 1.6), (span, 0.0, 1.6, 1.6)]
    if n == 3:
        return [(-pitch, 0.0, 1.5, 1.5), (0.0, 0.0, 1.5, 1.5), (pitch, 0.0, 1.5, 1.5)]
    return [(0.0, 0.0, 1.5, 1.5) for _ in range(max(n, 1))]


def _preview_usable(preview: dict) -> bool:
    pads = preview.get("pads") or []
    if len(pads) < 2:
        return False
    xs = {round(float(p.get("x") or 0), 2) for p in pads}
    ys = {round(float(p.get("y") or 0), 2) for p in pads}
    return len(xs) > 1 or len(ys) > 1


def _net_class_map(rules: dict) -> dict:
    out = {}
    for cls in rules.get("net_classes") or []:
        for net in cls.get("nets") or []:
            out[str(net)] = cls
    return out


def _in_region(pt, region, slack: float) -> bool:
    return (region["x"] - slack <= pt[0] <= region["x"] + region["w"] + slack
            and region["y"] - slack <= pt[1] <= region["y"] + region["h"] + slack)


def _point_in_rect(x, y, rect, grow: float) -> bool:
    return (float(rect["x"]) - grow <= x <= float(rect["x"]) + float(rect["w"]) + grow
            and float(rect["y"]) - grow <= y <= float(rect["y"]) + float(rect["h"]) + grow)


def _seg_hits_rect(a, b, rect, grow: float) -> bool:
    if _point_in_rect(a[0], a[1], rect, grow) or _point_in_rect(b[0], b[1], rect, grow):
        return True
    samples = 8
    for i in range(1, samples):
        t = i / samples
        x = a[0] + (b[0] - a[0]) * t
        y = a[1] + (b[1] - a[1]) * t
        if _point_in_rect(x, y, rect, grow):
            return True
    return False


def _seg_point_dist(a, b, x, y) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    if length2 <= 1e-12:
        return math.hypot(x - a[0], y - a[1])
    t = max(0.0, min(1.0, ((x - a[0]) * dx + (y - a[1]) * dy) / length2))
    return math.hypot(x - (a[0] + t * dx), y - (a[1] + t * dy))


def _seg_seg_dist(a, b, c, d) -> float:
    if _segments_intersect(a, b, c, d):
        return 0.0
    return min(
        _seg_point_dist(a, b, c[0], c[1]),
        _seg_point_dist(a, b, d[0], d[1]),
        _seg_point_dist(c, d, a[0], a[1]),
        _seg_point_dist(c, d, b[0], b[1]),
    )


def _segments_intersect(a, b, c, d) -> bool:
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    o1, o2 = orient(a, b, c), orient(a, b, d)
    o3, o4 = orient(c, d, a), orient(c, d, b)
    return o1 * o2 < 0 and o3 * o4 < 0


def _result(errors, checks, normalized) -> dict:
    # 去重，避免同一净距被报很多次
    uniq = []
    seen = set()
    for err in errors:
        key = (err.get("code"), err.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(err)
    return {"ok": not uniq, "errors": uniq, "checks": checks, "normalized": normalized}


def _archive(folder: Path, record: dict, raw, checks, applied=None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "proposal.json", raw if isinstance(raw, dict) else {"raw": None if raw is None else str(raw)[:500]})
    _write(folder / "checks.json", checks or {})
    result = {k: v for k, v in record.items() if k != "normalized"}
    if applied is not None:
        result["apply"] = applied
    _write(folder / "result.json", result)
    _write(folder / "record.json", result)


def _write(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def public_record(record: dict) -> dict:
    out = copy.deepcopy(record)
    out.pop("normalized", None)
    return out
