"""离线冒烟测试：不依赖 LLM，验证仿真器/解析/绘图/检查器链路。

运行：python tests/test_offline.py   （零依赖自写断言，不引入 pytest）
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ngspice 须在 PATH 中，或设 VOLTPROOF_NGSPICE 指向 ngspice.exe（见 README）
import os

from app import checks, llm, measure  # noqa: E402
from app.ngspice_runner import run_netlist  # noqa: E402
from app.render_wave import render_wave  # noqa: E402

import numpy as np  # noqa: E402

RC_NETLIST = """\
* RC charging circuit
V1 in 0 DC 5
R1 in out 1k
C1 out 0 1u
.control
set filetype=ascii
tran 10u 5m
write out.raw v(out)
.endc
.end
"""

BAD_NETLIST = """\
* no ground + floating node
V1 in gndx DC 5
R1 in mid 1k
R2 mid floater 2k
.control
op
write out.raw v(mid)
.endc
.end
"""

AC_NETLIST = """\
* RC lowpass 1kHz
V1 in 0 AC 1
R1 in out 1.59k
C1 out 0 100n
.control
set filetype=ascii
ac dec 20 10 100k
write out.raw v(out)
.endc
.end
"""

OP_NETLIST = """\
* voltage divider
V1 in 0 DC 12
R1 in out 7k
R2 out 0 5k
.control
set filetype=ascii
op
write out.raw v(out)
.endc
.end
"""

SIN_NETLIST = """\
* 1kHz sine through divider (symbol/frequency regression)
V1 in 0 SIN(0 2.5 1k)
R1 in out 1k
R2 out 0 1k
.control
set filetype=ascii
tran 5u 10m
write out.raw v(out)
.endc
.end
"""

DUP_NETLIST = """\
* op with duplicate v(in) -> forces fallback parser; negative DC
V1 in 0 DC -5
R1 in out 1k
R2 out 0 1k
.control
set filetype=ascii
op
write out.raw v(in) v(out)
.endc
.end
"""

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def _run_safety_filter_tests(tmp: Path) -> None:
    """过滤器单测：这些输入应在启动 ngspice / 读出文件正文之前被拒绝。"""
    from unittest.mock import patch

    from app.ngspice_runner import (check_netlist_safety, ngspice_argv, ngspice_env,
                                     redact_foreign_source, run_netlist)
    from app.sandbox import ast_check, minimal_env

    def probs(text: str, root: Path | None = None) -> list[str]:
        return check_netlist_safety(text, root=root)

    def has(text: str, needle: str, root: Path | None = None) -> bool:
        return any(needle in p for p in probs(text, root))

    shell_nl = ("* evil\nV1 a 0 1\nR1 a 0 1k\n.control\n"
                "shell echo PWNED > C:/pwned.txt\nop\n.endc\n.end")
    check("安全: .control shell 命令被拒绝", has(shell_nl, "系统命令"))
    check("安全: 绝对路径 .include 被拒绝",
          has("* x\n.include C:/Users/secret.txt\nV1 a 0 1\n.end\n", "路径"))
    check("安全: POSIX 绝对路径 .include 被拒绝",
          has("* x\n.include /outside/secret.lib\nV1 a 0 1\n.end\n", "路径"))
    check("安全: .inc 绝对路径被拒绝",
          has("* x\n.inc /outside/secret.lib\nV1 a 0 1\n.end\n", "路径"))
    check("安全: .INC 大小写被拒绝",
          has("* x\n.INC /outside/secret.lib\nV1 a 0 1\n.end\n", "路径"))
    check("安全: .lib 绝对路径被拒绝",
          has("* x\n.lib /outside/secret.lib dmod\nV1 a 0 1\n.end\n", "路径"))
    check("安全: UNC include 被拒绝",
          has("* x\n.include //share/secret.lib\nV1 a 0 1\n.end\n", "路径"))
    check("安全: ~ include 被拒绝",
          has("* x\n.include ~/secret.lib\nV1 a 0 1\n.end\n", "路径"))
    check("安全: .. include 离开仿真目录被拒绝",
          has("* x\n.include ../adder_common.inc\nV1 a 0 1\n.end\n", "路径"))
    check("安全: 注释里的 include 不误伤",
          probs("* .include /outside/secret.lib\nV1 a 0 1\n.end\n") == [])
    check("安全: .ic 不是 include",
          probs("* x\nV1 a 0 1\n.ic v(a)=1\n.control\nop\nwrite out.raw v(a)\n.endc\n.end\n") == [])
    check("安全: quit 放行（无副作用）",
          probs("* x\nV1 a 0 1\n.control\nop\nquit\n.endc\n.end\n") == [])
    check("安全: .control gnuplot 被拒绝",
          has("* gp\nV1 a 0 1\n.control\ngnuplot gpout1 v(a)\nop\n.endc\n.end", "外部程序"))
    check("安全: .control edit 被拒绝",
          has("* e\nV1 a 0 1\n.control\nedit\n.endc\n.end", "外部程序"))
    check("安全: .control pyplot 被拒绝",
          has("* e\nV1 a 0 1\n.control\npyplot out v(a)\n.endc\n.end", "外部程序"))
    check("安全: .control aspice 被拒绝",
          has("* evil\nV1 a 0 1\n.control\naspice echo PWNED > C:/pwned.txt\nop\n.endc\n.end",
              "系统命令"))
    check("安全: .control ! 前缀 shell 逃逸被拒绝",
          has("* e\nV1 a 0 1\n.control\n!del C:/x\n.endc\n.end", "系统命令"))
    check("安全: shell 缩写被拒绝",
          has("* e\nV1 a 0 1\n.control\nshel echo hi\n.endc\n.end", "系统命令"))
    check("安全: 分号后的 shell 被拒绝",
          has("* e\nV1 a 0 1\n.control\nop ; shell echo hi\n.endc\n.end", "系统命令"))
    check("安全: .control hardcopy 被拒绝",
          has("* e\nV1 a 0 1\n.control\nhardcopy C:/Users/x.ps v(a)\n.endc\n.end", "系统命令"))
    check("安全: fourier 不被 fopen 缩写误伤",
          probs("* e\nV1 a 0 1\n.control\nfourier 1k v(a)\n.endc\n.end") == [])
    for name, nl in (
        ("wrdata 绝对路径", "* e\nV1 a 0 1\n.control\nwrdata /outside/a.txt v(a)\n.endc\n.end"),
        ("wrdata ..", "* e\nV1 a 0 1\n.control\nwrdata ../a.txt v(a)\n.endc\n.end"),
        ("write 绝对路径", "* e\nV1 a 0 1\n.control\nwrite /outside/a.raw v(a)\n.endc\n.end"),
        ("write ..", "* e\nV1 a 0 1\n.control\nwrite ../a.raw v(a)\n.endc\n.end"),
        ("write 变量路径", "* e\nV1 a 0 1\n.control\nwrite $inputdir/a.raw v(a)\n.endc\n.end"),
        ("fopen", "* e\nV1 a 0 1\n.control\nfopen h local.txt w\n.endc\n.end"),
        ("fwrite", "* e\nV1 a 0 1\n.control\nfwrite h hello\n.endc\n.end"),
        ("fread", "* e\nV1 a 0 1\n.control\nfread h line\n.endc\n.end"),
        ("重定向", "* e\nV1 a 0 1\n.control\necho hello > /outside/a.txt\n.endc\n.end"),
        ("sourcepath", "* e\nV1 a 0 1\n.control\nset sourcepath = ( /outside )\n.endc\n.end"),
    ):
        check(f"安全: {name} 被拒绝", has(nl, "路径"), nl)
    check("安全: codemodel 被拒绝",
          has("* e\nV1 a 0 1\n.control\ncodemodel analog.cm\n.endc\n.end", "代码"))
    check("安全: pre_osdi 被拒绝",
          has("* e\nV1 a 0 1\n.control\npre_osdi diode.osdi\n.endc\n.end", "代码"))
    check("安全: osdi 被拒绝",
          has("* e\nV1 a 0 1\n.control\nosdi diode.osdi\n.endc\n.end", "代码"))
    check("安全: 控制块外的 pre_osdi 被拒绝",
          has("pre_osdi /outside/diode.osdi\nV1 a 0 1\n.end\n", "代码"))
    check("安全: 正常网表零误报", probs(RC_NETLIST) == [])

    root = tmp / "inc-root"
    (root / "models").mkdir(parents=True)
    (root / "models" / "ok.lib").write_text(".model d D\n", encoding="utf-8")
    (root / "models" / "bad.lib").write_text(
        "* MARKER_SHOULD_NOT_LEAK\n.include /outside/no-such.lib\n", encoding="utf-8")
    check("安全: 仿真目录内的 .include 放行",
          probs("* t\n.include models/ok.lib\nV1 a 0 1\nR1 a 0 1k\n.end\n", root) == [])
    check("安全: 解析后仍在仿真目录的 include 放行",
          probs("* t\n.include sub/../models/ok.lib\nV1 a 0 1\n.end\n", root) == [])
    check("安全: 带根目录时 .. include 被拒绝",
          has("* t\n.include ../outside.lib\nV1 a 0 1\n.end\n", "路径", root))
    nested = probs("* t\n.include models/bad.lib\nV1 a 0 1\n.end\n", root)
    check("安全: 嵌套绝对 include 被拒绝", any("路径" in p for p in nested))
    check("安全: 被拒 include 的正文不进报错",
          not any("MARKER_SHOULD_NOT_LEAK" in p for p in nested))
    check("安全: 正常网表在仿真目录内仍放行", probs(RC_NETLIST, root) == [])

    log = ("Error: no model type given in line FOREIGN_MARKER!\n"
           "Error on line 9 :\n"
           "  NEXT_FOREIGN_MARKER\n"
           "unknown parameter\n"
           "Warning: singular matrix:  check node a\n")
    red = redact_foreign_source(log, "* t\nV1 a 0 1\n.end\n")
    check("安全: 行内引用的外部源码被抹掉", "FOREIGN_MARKER" not in red and "已省略" in red)
    check("安全: 下一行外部源码被抹掉", "NEXT_FOREIGN_MARKER" not in red)
    check("安全: 诊断行仍保留", "unknown parameter" in red and "singular matrix" in red)
    kept = redact_foreign_source("Error: bad in line V1 a 0 1!\n", "* t\nV1 a 0 1\n.end\n")
    check("安全: 网表自身的源码行仍保留", "V1 a 0 1" in kept)

    saved = {k: os.environ.get(k) for k in ("VOLTPROOF_API_KEY", "HOME", "LD_PRELOAD")}
    os.environ["VOLTPROOF_API_KEY"] = "sk-test-dummy"
    os.environ["HOME"] = str(tmp / "home")
    os.environ["LD_PRELOAD"] = str(tmp / "none.so")
    try:
        env = ngspice_env()
        penv = minimal_env()
        check("安全: ngspice 环境不含密钥和用户目录",
              "VOLTPROOF_API_KEY" not in env and "HOME" not in env
              and "LD_PRELOAD" not in env and env.get("LC_ALL") == "C")
        check("安全: 沙箱环境不含任何凭据",
              "VOLTPROOF_API_KEY" not in penv
              and not any(("KEY" in k or "SECRET" in k or "TOKEN" in k) for k in penv))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    argv = ngspice_argv(Path("circuit.cir"), Path("ngspice.log"))
    check("安全: ngspice 使用 -n/--no-spiceinit", "-n" in argv and "-b" in argv)

    started = {"v": False}

    def _boom(*_a, **_k):
        started["v"] = True
        raise RuntimeError("simulator started")

    blocked = (
        "* x\n.include /outside/no-such.lib\nV1 a 0 1\n.end\n",
        "* e\nV1 a 0 1\n.control\nwrdata /outside/a.txt v(a)\n.endc\n.end\n",
        "* e\nV1 a 0 1\n.control\nwrite /outside/a.raw v(a)\n.endc\n.end\n",
        "* e\nV1 a 0 1\n.control\ncodemodel /outside/analog.cm\n.endc\n.end\n",
        "* e\nV1 a 0 1\n.control\npre_osdi /outside/diode.osdi\n.endc\n.end\n",
    )
    try:
        with patch("app.ngspice_runner.subprocess.Popen", side_effect=_boom):
            for nl in blocked:
                started["v"] = False
                try:
                    sim = run_netlist(nl, workdir=tmp / "no-start")
                except RuntimeError:
                    sim = None
                check("安全: 拒绝发生在启动仿真器之前",
                      sim is not None and not sim.ok and not started["v"]
                      and ("路径" in sim.stderr or "代码" in sim.stderr),
                      "" if sim is None else sim.stderr[:120])
    except Exception as exc:
        check("安全: 拒绝发生在启动仿真器之前", False, str(exc))

    escape = ('cw = [c for c in (1).__class__.__base__.__subclasses__() '
              'if c.__name__ == "catch_warnings"][0]')
    modules = {"schemdraw", "schemdraw.elements", "math"}
    check("安全: dunder 逃逸链被 AST 拦截",
          ast_check("import schemdraw\n" + escape, {"schemdraw"}) is False)
    check("安全: __getattribute__ 被 AST 拦截",
          ast_check("import schemdraw\nx = (1).__getattribute__('__class__')\n",
                    {"schemdraw"}) is False)
    check("安全: __builtins__ 名字被 AST 拦截",
          ast_check("import schemdraw\n__builtins__\n", {"schemdraw"}) is False)
    check("安全: __dict__ 被 AST 拦截",
          ast_check("import schemdraw\nx = (1).__dict__\n", {"schemdraw"}) is False)
    check("安全: f_globals 被 AST 拦截",
          ast_check("import schemdraw\nx.f_globals\n", {"schemdraw"}) is False)
    check("安全: 正常 schemdraw 代码放行",
          ast_check("import schemdraw\nimport schemdraw.elements as elm\n"
                    "d = schemdraw.Drawing(show=False)\n"
                    "d += elm.Resistor().label('R1')\n"
                    "d += elm.Capacitor().down()\n"
                    "d.save('schematic.png', dpi=150, transparent=False)\n",
                    modules) is True)
    check("安全: 正常 skidl 代码放行",
          ast_check("from skidl import generate_netlist\n"
                    "from skidl.pyspice import R, C, V, gnd, Net\n"
                    "inp, out = Net('IN'), Net('OUT')\n"
                    "r1 = R(value='1k')\n"
                    "inp += r1[1]\n"
                    "gnd += r1[2]\n"
                    "generate_netlist()\n"
                    "print('ANALYSIS: tran 10u 1m')\n"
                    "print('OUT_NODES: v(OUT)')\n",
                    {"skidl", "skidl.pyspice", "math"}) is True)


def _run_ux_checks(tmp: Path) -> None:
    """五个可用性修复：提示能看懂、页面互相找得到、静态图同时有输入和输出。"""
    import matplotlib.pyplot as plt

    from app import draw_api, i18n

    tok = i18n.use("zh-CN")
    zh = i18n.t("api.llm.private", host="api.deepseek.com", ip="198.18.0.1")
    zh_loop = i18n.t("api.llm.loop")
    i18n.reset(tok)
    check("私有地址提示说明是网络检查并指向模型设置",
          "不是电路" in zh and "网络地址安全检查" in zh and "模型设置" in zh
          and "api.deepseek.com" in zh and "198.18.0.1" in zh)
    check("localhost 提示同样说明是网络检查", "不是电路" in zh_loop and "模型设置" in zh_loop)
    tok = i18n.use("en")
    en = i18n.translate(zh)
    en_loop = i18n.t("api.llm.loop")
    i18n.reset(tok)
    check("同一条私有地址提示在英文里仍指向 Model settings",
          "not a circuit error" in en.lower() and "Model settings" in en and "198.18.0.1" in en)
    check("localhost 英文提示指向 Model settings",
          "not a circuit error" in en_loop.lower() and "Model settings" in en_loop)
    os.environ.pop("VOLTPROOF_ALLOW_PRIVATE_LLM", None)
    try:
        llm.validate_base_url("http://198.18.0.1/v1")
        refused_ip = ""
    except llm.LLMError as exc:
        refused_ip = str(exc)
    try:
        llm.validate_base_url("http://127.0.0.1:11434/v1")
        refused_loop = False
    except llm.LLMError:
        refused_loop = True
    check("保留地址检查没有放宽", "198.18.0.1" in refused_ip and "模型设置" in refused_ip)
    check("环回地址检查没有放宽", refused_loop)

    tok = i18n.use("zh-CN")
    missing = draw_api._sim_hint(i18n.t("api.ngspice_missing", name="ngspice"))
    wiring = draw_api._sim_hint("Error: unknown analysis foo")
    i18n.reset(tok)
    check("找不到 ngspice 时不叫人改连线",
          "VOLTPROOF_NGSPICE" in missing and "安装 ngspice" in missing and "连线" not in missing)
    check("其他仿真失败仍提示检查连线", "连线" in wiring)
    tok = i18n.use("en")
    missing_en = draw_api._sim_hint("Could not find the ngspice executable (ngspice)")
    i18n.reset(tok)
    check("英文缺 ngspice 提示安装而不是改电路",
          "VOLTPROOF_NGSPICE" in missing_en and "wiring" not in missing_en.lower())

    t = np.linspace(0, 0.004, 500)
    both = measure.Traces(
        time=t,
        signals={"v(in)": np.sin(2 * np.pi * 1000 * t),
                 "v(out)": 0.6 * np.sin(2 * np.pi * 1000 * t - 0.7)},
        analysis="tran")
    png = render_wave(both, tmp / "both-signals.png", title="both")
    img = plt.imread(png)
    rgb = img[..., :3]
    blue_rows = np.any((rgb[..., 2] > 0.45) & (rgb[..., 2] > rgb[..., 0] + 0.15), axis=1)
    orange_rows = np.any((rgb[..., 0] > 0.75) & (rgb[..., 1] > 0.35)
                          & (rgb[..., 1] < 0.85) & (rgb[..., 2] < 0.4), axis=1)
    check("默认静态图同时画出输入和输出",
          int(blue_rows.sum()) > 8 and int(orange_rows.sum()) > 8,
          f"{img.shape[1]}x{img.shape[0]} blue={int(blue_rows.sum())} orange={int(orange_rows.sum())}")
    check("静态图矮到结果区放得下整段", img.shape[0] <= 320, str(img.shape[0]))

    static = Path(__file__).resolve().parent.parent / "app" / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    draw = (static / "draw.html").read_text(encoding="utf-8")
    compare = (static / "compare.html").read_text(encoding="utf-8")
    pcb_js = (static / "pcb.js").read_text(encoding="utf-8")
    board_js = (static / "board.js").read_text(encoding="utf-8")
    check("工作台能去画板和同题对照",
          'href="/draw.html"' in index and 'href="/compare.html"' in index)
    check("画板返回工作台，中英文用同一条文案",
          'data-i18n="back.workbench"' in draw and "返回对话" not in draw
          and 'href="/compare.html"' in draw)
    check("对照页能回工作台和画板，并展示失败原因",
          'data-i18n="back.workbench"' in compare and 'href="/draw.html"' in compare
          and "l.value.error" in compare)
    preflight = pcb_js.split("async function doPreflight", 1)[1].split("function renderPorts", 1)[0]
    check("预检不再把安装长文贴第二遍", "tool_hints" not in preflight)
    caps_js = pcb_js.split("async function refreshCaps", 1)[1].split("async function doPreflight", 1)[0]
    ready_at = caps_js.find("tt('pcb.notReady')")
    short_at = caps_js.find("tt('pcb.toolsShort')")
    between = caps_js[ready_at:short_at] if 0 <= ready_at < short_at else ""
    messages = json.loads((static / "messages.json").read_text(encoding="utf-8"))
    zh_ready = messages["pcb.notReady"]["zh-CN"]
    zh_short = messages["pcb.toolsShort"]["zh-CN"]
    en_ready = messages["pcb.notReady"]["en"]
    en_short = messages["pcb.toolsShort"]["en"]
    # 换行隔开两句。中文不靠多插空格：句号后直接换行，短说明本身也不以空格开头。
    check("缺工具的两句英文不再粘成 disabled.KiCad",
          "<br>" in between and "disabled.KiCad" not in (en_ready + "\n" + en_short)
          and en_short.startswith("KiCad"))
    check("中文两句之间不加空格",
          not zh_short[:1].isspace() and (zh_ready + zh_short).find("。 ") < 0
          and zh_ready.endswith("。") and zh_short.startswith("KiCad"))
    rendered = board_js.split("function renderResult", 1)[1].split("async function runInterpret", 1)[0]
    check("静态波形排在指标列表前面",
          rendered.find("waveform_b64") < rendered.find('class="metrics"'))
    proof_js = (static / "proof.js").read_text(encoding="utf-8")
    index_html = index
    check("实测指标改用白话名称和单位",
          "measuredChip" in board_js and "describeMeasured" in proof_js
          and "v(in)_mean" not in rendered)
    check("版本对比用可读名称，并保留网表 diff 与采用",
          "versionLabel" in proof_js and "cmp.adoptLeft" in proof_js
          and "cmp.netlist" in proof_js and "data-adopt-left" in proof_js)
    check("参数扫描入口有文字，占位符是示例",
          'data-i18n="whatif.entry"' in index_html
          and "例如：" in messages["whatif.valuesPh"]["zh-CN"]
          and "e.g." in messages["whatif.valuesPh"]["en"])
    check("独立画板有模型设置入口",
          'id="llmBtn"' in draw and 'id="llmDialog"' in draw and "llm.js" in draw)
    check("LM358 按钮不再默认隐藏",
          'id="pcbRealizeBtn"' in index_html
          and 'id="pcbRealizeBtn" data-i18n="pcb.realize" style="display:none"' not in index_html
          and "pcbRealizeHint" in index_html)
    check("对照页预填题目可随语言切换",
          'data-i18n-value="cmp.page.q"' in compare)
    check("英文版本对比不再只写 Compare",
          messages["btn.compare"]["en"] != "Compare")
    from app.metric_labels import describe
    label, unit = describe("v(out)_vpp")
    check("峰峰值标签带伏特", "峰峰" in label and unit == "V", f"{label} {unit}")
    tok = i18n.use("en")
    try:
        en_label, en_unit = describe("v(out)_thd")
        check("英文 THD 标签可读", "THD" in en_label and "v(out)" in en_label, en_label)
        check("启动缺目录的文案存在", bool(i18n.t("cli.workspaceMissing", path="/no/such")))
    finally:
        i18n.reset(tok)
    from app.cli import _check_workspace
    missing = Path(tempfile.mkdtemp(prefix="vp-missing-")) / "nope"
    os.environ["VOLTPROOF_WORKSPACE"] = str(missing)
    try:
        try:
            _check_workspace()
            raised = False
        except SystemExit as exc:
            raised = "不存在" in str(exc)
        check("缺工作区目录时启动检查直接失败", raised)
    finally:
        os.environ.pop("VOLTPROOF_WORKSPACE", None)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cp_test_"))
    try:
        _run_ux_checks(tmp)
    except Exception as exc:
        check("可用性检查自身可运行", False, str(exc))
    # 过滤器不依赖仿真器；环境预检失败时也要留下这些结果。
    try:
        _run_safety_filter_tests(tmp)
    except Exception as exc:
        check("安全: 过滤测试自身可运行", False, str(exc))
    # 环境预检：ngspice 不可用时干净退出并给修复指引。不预检的话，
    # 中途 raw_path=None 会让后续断言连环 TypeError，失败现场不可读
    probe = run_netlist(
        "* probe\nV1 a 0 1\nR1 a 0 1k\n.control\nop\nwrite out.raw v(a)\n.endc\n.end\n",
        workdir=tmp / "probe")
    if not probe.ok:
        shutil.rmtree(tmp, ignore_errors=True)
        print("[环境不可用] 无法运行 ngspice："
              f"{(probe.stderr or probe.error_snippet)[:200]}\n"
              "请安装 ngspice 后把它加入 PATH，或设 VOLTPROOF_NGSPICE 指向可执行文件。")
        if FAILURES:
            print("失败: " + ", ".join(FAILURES))
        return 1 if FAILURES else 2
    try:
        # ---- 1. 好网表：仿真 ok + raw 落盘 ----
        sim = run_netlist(RC_NETLIST, workdir=tmp / "good")
        check("RC 仿真通过", sim.ok, f"stderr={sim.stderr[:200]}")
        check("raw 文件生成", sim.raw_path is not None and sim.raw_path.exists())
        check("仿真耗时 <10s", sim.elapsed < 10, f"{sim.elapsed:.1f}s")

        # ---- 2. 波形解析 + 指标 + 渲染 ----
        if sim.raw_path:
            tr = measure.load_traces(sim.raw_path)
            check("解析到时间轴", tr.time is not None and len(tr.time) > 100,
                  f"len={0 if tr.time is None else len(tr.time)}")
            check("解析到 v(out) 信号", any("out" in k.lower() for k in tr.signals),
                  f"signals={list(tr.signals)}")
            m = measure.extract_metrics(tr)
            check("指标非空", len(m) > 0, f"metrics={m}")
            # RC=1ms：v(out) 终值应接近 5V，均值明显 >0
            out_arr = next((v for k, v in tr.signals.items() if "out" in k.lower()), None)
            if out_arr is not None:
                check("终值≈5V (RC充电)", abs(float(out_arr[-1]) - 5.0) < 0.15,
                      f"final={float(out_arr[-1]):.3f}")
            png = render_wave(tr, tmp / "wave.png", title="RC charging")
            check("波形 PNG 生成", png.exists() and png.stat().st_size > 5000,
                  f"size={png.stat().st_size if png.exists() else 0}")

        # ---- 3. 坏网表：能拿到报错给 LLM ----
        bad = run_netlist(BAD_NETLIST, workdir=tmp / "bad")
        check("坏网表仿真失败", not bad.ok)
        check("报错摘要非空", len(bad.error_snippet.strip()) > 0,
              f"snippet={bad.error_snippet[:150]}")

        # ---- 3b. .ac 频扫：频率轴解析 + -3dB 点实测 ----
        ac = run_netlist(AC_NETLIST, workdir=tmp / "ac")
        check("AC 仿真通过", ac.ok)
        if ac.raw_path:
            tr_ac = measure.load_traces(ac.raw_path)
            check("AC 解析到频率轴", tr_ac.time is not None and len(tr_ac.time) > 50)
            vout = next((v for k, v in tr_ac.signals.items() if "out" in k.lower()), None)
            if vout is not None and tr_ac.time is not None:
                # -3dB 点：|v(out)| 首次跌破 0.707 的频率，应 ≈1kHz
                idx = int(np.argmax(vout < 0.7071))
                fc = float(tr_ac.time[idx])
                check("AC -3dB 截止频率≈1kHz", 700 < fc < 1400, f"fc={fc:.0f}Hz")

        # ---- 3c. .op 工作点：分压 ≈ 5V ----
        opsim = run_netlist(OP_NETLIST, workdir=tmp / "op")
        check("OP 仿真通过", opsim.ok)
        if opsim.raw_path:
            tr_op = measure.load_traces(opsim.raw_path)
            vout = next((v for k, v in tr_op.signals.items() if "out" in k.lower()), None)
            check("分压输出≈5V", vout is not None and abs(float(vout[0]) - 5.0) < 0.05,
                  f"v={None if vout is None else float(vout[0]):.3f}")

        # ---- 3d. 自定义 raw 文件名（LLM 常不守 out.raw 约名）也能被发现 ----
        renamed = run_netlist(AC_NETLIST.replace("out.raw", "my_lpf.raw"), workdir=tmp / "renamed")
        check("自定义 raw 名被发现", renamed.ok and renamed.raw_path is not None
              and renamed.raw_path.name == "my_lpf.raw", str(renamed.raw_path))

        # ---- 3e. 瞬态符号回归：负半周不许被翻正（np.abs 老 bug）----
        sim_sin = run_netlist(SIN_NETLIST, workdir=tmp / "sin")
        check("正弦仿真通过", sim_sin.ok)
        if sim_sin.raw_path:
            tr_sin = measure.load_traces(sim_sin.raw_path)
            vout = tr_sin.signals.get("v(out)")
            check("负半周保留（min<0）", vout is not None and float(np.min(vout)) < -1.0,
                  f"min={None if vout is None else float(np.min(vout)):.3f}")
            check("均值≈0（全波整流老 bug 会得到 0.8）",
                  vout is not None and abs(float(np.mean(vout))) < 0.05,
                  f"mean={None if vout is None else float(np.mean(vout)):.3f}")
            check("vpp≈2.5V（分压一半）", vout is not None
                  and abs(float(np.ptp(vout)) - 2.5) < 0.1,
                  f"vpp={None if vout is None else float(np.ptp(vout)):.3f}")
            m_sin = measure.extract_metrics(tr_sin)
            check("主频实测≈1kHz（重采样+抛物线细化）",
                  abs(m_sin.get("v(out)_freq_Hz", 0) - 1000) < 20,
                  f"freq={m_sin.get('v(out)_freq_Hz')}")

        # ---- 3f. fallback 解析器：重复变量触发降级 + 负直流符号 ----
        sim_dup = run_netlist(DUP_NETLIST, workdir=tmp / "dup")
        check("重复变量网表仿真通过", sim_dup.ok)
        if sim_dup.raw_path:
            tr_dup = measure.load_traces(sim_dup.raw_path)
            check("降级原因已记录（不再静默）", tr_dup.warning is not None and "spyci" in tr_dup.warning,
                  str(tr_dup.warning))
            vd = tr_dup.signals.get("v(out)")
            check("fallback 保留符号（-5V 分压≈-2.5V）",
                  vd is not None and abs(float(vd[0]) + 2.5) < 0.05,
                  f"v={None if vd is None else float(vd[0]):.3f}")

        # ---- 4. 静态检查四类规则 ----
        c1 = checks.run_checks("V1 in x0 DC 5\nR1 in out 1k\nC1 out x0 1u\n.tran 1u 1m\n")
        check("检查器: 缺节点0 报错", any("参考地" in e for e in c1.errors), str(c1.errors))

        c2 = checks.run_checks("V1 in 0 DC 5\nR1 in mid 1k\nR2 mid flt 2k\n.tran 1u 1m\n")
        check("检查器: 浮空节点报错", any("浮空" in e for e in c2.errors), str(c2.errors))

        c3 = checks.run_checks("V1 in 0 DC 5\nR1 in out 1M\nC1 out 0 1u\n.tran 1u 1m\n")
        check("检查器: 1M 毫兆歧义报错", any("M/m" in e or "Meg" in e for e in c3.errors), str(c3.errors))

        c4 = checks.run_checks("V1 in 0 DC 5\nQ1 c b e mynpn\nRc vcc c 1k\n.model npn1 npn\n.tran 1u 1m\n")
        check("检查器: 缺模型报错", any("模型" in e for e in c4.errors), str(c4.errors))

        # 2N2222 等数字开头型号是合法模型名，不能误报（曾导致 ce-amplifier 修不掉）
        c4b = checks.run_checks(
            "V1 in 0 DC 5\nRc in 2 10k\nRb1 in 3 100k\nRb2 3 0 20k\n"
            "Q1 2 3 4 2N2222\nRe 4 0 100\n.model 2N2222 NPN\n.tran 1u 1m\n")
        check("检查器: 2N2222 模型名零误报", c4b.ok, str(c4b.errors))

        # .subckt 体内部节点是局部作用域，不许当顶层浮空误报（exp1 曾卡死 4 轮）
        c6 = checks.run_checks(
            "* top\n"
            "X1 a mid mysub\nR1 a mid 1k\nR2 mid 0 2k\n"
            ".subckt mysub p q\nRin p qq 1k\nRload qq 0 2k\nRout q qq 3k\n.ends\n"
            ".model d1 D\n.tran 1u 1m\n")
        check("检查器: .subckt 体零误报", c6.ok, str(c6.errors))

        c5 = checks.run_checks(RC_NETLIST)
        check("检查器: 好网表零误报", c5.ok, str(c5.errors))

        # ---- 5. extract_code_block ----
        check("code block 提取",
              llm.extract_code_block("说明\n```spice\n* t\nV1 1 0 5\n```\n尾") == "* t\nV1 1 0 5")
        check("无 code block 原样返回", llm.extract_code_block("* plain") == "* plain")

        # ---- 5b. LLM 封装层（DeepSeek 官方文档行为，stub 客户端，零网络） ----
        from types import SimpleNamespace as NS

        import openai as openai_mod
        try:
            import httpx
        except ModuleNotFoundError:
            # openai 3.x 起传递依赖改为 httpx 的 fork（httpx2）——测试替身
            # 必须与 openai 实际使用的 HTTP 客户端同源，Response/Request 才对得上
            import httpx2 as httpx

        def _mk_client(captured, resp=None, err=None):
            def create(**kw):
                captured.update(kw)
                if err is not None:
                    raise err
                return resp
            return NS(chat=NS(completions=NS(create=create)))

        def _usage_ns():
            return NS(prompt_tokens=100, completion_tokens=7, total_tokens=107,
                      prompt_cache_hit_tokens=64, prompt_cache_miss_tokens=36,
                      completion_tokens_details=NS(reasoning_tokens=1024))

        old_client = llm._client
        cap: dict = {}
        try:
            resp_ok = NS(choices=[NS(finish_reason="stop",
                                     message=NS(content="网表内容", reasoning_content=""))],
                         usage=_usage_ns())
            llm._client = _mk_client(cap, resp=resp_ok)

            # 思考默认开启（官方默认）：thinking=enabled 且不下发 temperature
            out = llm.chat("sys", "usr")
            check("llm: 默认思考开启且不下发 temperature",
                  out == "网表内容"
                  and cap["extra_body"] == {"thinking": {"type": "enabled"}}
                  and "temperature" not in cap, str(cap.get("extra_body")))
            check("llm: usage 统计（KV 缓存命中 + 思考 token）",
                  llm.last_usage.get("prompt_cache_hit_tokens") == 64
                  and llm.last_usage.get("prompt_cache_miss_tokens") == 36
                  and llm.last_usage.get("reasoning_tokens") == 1024)

            # 关思考：temperature 真正下发（官方：思考模式下被静默忽略）
            llm.chat("sys", "usr", temperature=0.5, thinking=False)
            check("llm: 关思考时下发 temperature",
                  cap["temperature"] == 0.5
                  and cap["extra_body"]["thinking"]["type"] == "disabled")

            # reasoning_effort 官方别名映射（minimal→low / medium→high）
            llm.chat("sys", "usr", reasoning_effort="medium")
            check("llm: reasoning_effort 别名归一 medium->high",
                  cap.get("reasoning_effort") == "high")
            try:
                llm.chat("sys", "usr", reasoning_effort="ultra")
                check("llm: 非法 effort 被拒", False)
            except ValueError:
                check("llm: 非法 effort 被拒", True)

            # user_id 官方格式校验（限速隔离用，[A-Za-z0-9_-]{1,512}）
            try:
                llm.chat("sys", "usr", user_id="带空格的 id")
                check("llm: 非法 user_id 被拒", False)
            except ValueError:
                check("llm: 非法 user_id 被拒", True)
            llm.chat("sys", "usr", user_id="voltproof_01")
            check("llm: 合法 user_id 经 extra_body 下发",
                  cap["extra_body"].get("user_id") == "voltproof_01")

            # 空 content 回落含代码块的 reasoning_content（推理模型实测行为）
            llm._client = _mk_client(cap, resp=NS(
                choices=[NS(finish_reason="stop",
                            message=NS(content="", reasoning_content="想过了```V1 1 0 5```"))],
                usage=None))
            check("llm: 空 content 回落含代码块的 reasoning",
                  llm.chat("sys", "usr") == "想过了```V1 1 0 5```")

            # 官方错误码 -> 中文解释（402 余额不足 / 429 并发超限）
            def _status_err(code, msg):
                r = httpx.Response(code, request=httpx.Request(
                    "POST", "https://api.deepseek.com/chat/completions"))
                return openai_mod.APIStatusError(msg, response=r, body=None)

            llm._client = _mk_client(cap, err=_status_err(402, "Insufficient Balance"))
            try:
                llm.chat("sys", "usr")
                check("llm: 402 报 LLMError 并提示余额", False)
            except llm.LLMError as e:
                check("llm: 402 报 LLMError 并提示余额", "余额" in str(e), str(e))
            llm._client = _mk_client(cap, err=_status_err(429, "Concurrency Limit"))
            try:
                llm.chat("sys", "usr")
                check("llm: 429 提示并发超限", False)
            except llm.LLMError as e:
                check("llm: 429 提示并发超限", "并发" in str(e), str(e))

            # JSON 模式（官方指南：须含 json 字样 / 截断报错 / 空 content 重试）
            llm._client = _mk_client(cap, resp=NS(
                choices=[NS(finish_reason="stop",
                            message=NS(content='{"fc_hz": 1000}', reasoning_content=""))],
                usage=None))
            check("llm: JSON 模式解析成功",
                  llm.chat_json("输出 json", '求截止频率，示例 {"fc_hz": 1000}')
                  == {"fc_hz": 1000})

            llm._client = _mk_client(cap, resp=NS(
                choices=[NS(finish_reason="stop",
                            message=NS(content='{"fc_hz": 1000}', reasoning_content=""))],
                usage=None))
            llm.chat_json("系统提示", "用户问题（完全没提那个词）")
            check("llm: prompt 缺 json 字样时自动补",
                  "json" in cap["messages"][1]["content"].lower()
                  and cap.get("response_format") == {"type": "json_object"})

            llm._client = _mk_client(cap, resp=NS(
                choices=[NS(finish_reason="length",
                            message=NS(content='{"fc_hz": 10', reasoning_content=""))],
                usage=None))
            try:
                llm.chat_json("输出 json", '求 {"fc_hz": 1000}')
                check("llm: 截断报截断错（finish_reason=length）", False)
            except llm.LLMError as e:
                check("llm: 截断报截断错（finish_reason=length）", "截断" in str(e), str(e))

            seq = {"n": 0}

            def _flaky_json(**kw):
                seq["n"] += 1
                content = "" if seq["n"] == 1 else '{"ok": 1}'
                return NS(choices=[NS(finish_reason="stop",
                                      message=NS(content=content, reasoning_content=""))],
                          usage=None)

            llm._client = NS(chat=NS(completions=NS(create=_flaky_json)))
            check("llm: JSON 空 content 自动重试一次",
                  llm.chat_json("输出 json", "x") == {"ok": 1} and seq["n"] == 2)

            # 流式：reasoning 与 content 分流累计（官方 delta 分流示例）+ 末块 usage
            def _stream_create(**kw):
                cap.update(kw)
                return iter([
                    NS(choices=[], usage=None),
                    NS(choices=[NS(finish_reason=None,
                                   delta=NS(content=None, reasoning_content="思考中"))],
                       usage=None),
                    NS(choices=[NS(finish_reason=None,
                                   delta=NS(content="你好", reasoning_content=None))],
                       usage=None),
                    NS(choices=[NS(finish_reason="stop",
                                   delta=NS(content=None, reasoning_content=None))],
                       usage=_usage_ns()),
                ])

            llm._client = NS(chat=NS(completions=NS(create=_stream_create)))
            got = list(llm.chat_stream("s", "u", yield_reasoning=True))
            text = "".join(t for k, t in got if k == "content")
            reasoning = "".join(t for k, t in got if k == "reasoning")
            check("llm: 流式 content/reasoning 分流累计",
                  text == "你好" and reasoning == "思考中"
                  and cap.get("stream") is True
                  and cap.get("stream_options") == {"include_usage": True},
                  str(got))
            check("llm: 流式 usage 取自末块",
                  llm.last_usage.get("prompt_cache_hit_tokens") == 64)
        finally:
            llm._client = old_client

        # ---- 6. SKiDL 双轨构建器 ----
        from app.skidl_builder import build_netlist as skidl_build

        SKIDL_OK = """\
from skidl import generate_netlist
from skidl.pyspice import R, C, V, gnd, Net
inp, out = Net("IN"), Net("OUT")
v1 = V(value="AC 1")
r1 = R(value="1.59k")
c1 = C(value="100n")
inp += v1[1], r1[1]
out += r1[2], c1[1]
gnd += v1[2], c1[2]
generate_netlist()
print("ANALYSIS: ac dec 20 10 100k")
print("OUT_NODES: v(OUT)")
"""
        nl, err = skidl_build(SKIDL_OK)
        check("skidl: 构建成功", nl is not None, err)
        if nl:
            check("skidl: 拼接 .control/write/.end",
                  "set filetype=ascii" in nl and "write out.raw v(OUT)" in nl and nl.strip().endswith(".end"))
            sim_sk = run_netlist(nl, workdir=tmp / "skidl")
            check("skidl: 产出的网表能过 ngspice 且有 raw",
                  sim_sk.ok and sim_sk.raw_path is not None, (sim_sk.log or "")[-200:])
            if sim_sk.raw_path:
                tr_sk = measure.load_traces(sim_sk.raw_path)
                check("skidl: 解析到 v(OUT)", any("out" in k.lower() for k in tr_sk.signals))
        nl_bad, _err = skidl_build("import os\nos.system('echo hi')")
        check("skidl: import os 被拒", nl_bad is None)

        # ---- 7. 确定性原理图布局（graphviz dot + schemdraw 按位渲染）----
        from app.schematic_layout import parse_to_graph, render_netlist_schematic

        g = parse_to_graph(RC_NETLIST)
        check("布局: RC 网表解析 3 元件", len(g) == 3 and g[0].name == "V1"
              and g[1].nets == ["in", "out"], str([(e.name, e.nets) for e in g]))
        for nm, nl in [("rc", RC_NETLIST), ("op", OP_NETLIST)]:
            png = render_netlist_schematic(nl, tmp / f"sch_{nm}.png", title=nm)
            check(f"布局: {nm} 渲染出有内容的图",
                  png is not None and png.exists() and png.stat().st_size > 8000,
                  str(png))
        EXP3_NL = ("* synth\nV1 n1 0 DC 0 SIN(0 1 1000)\nV2 n2 0 DC 0 SIN(0 0.33 3000)\n"
                   "R1 n1 sum 10k\nR2 n2 sum 30k\nRf sum out 10k\n"
                   "X1 sum 0 out vcc vee opamp\nVcc vcc 0 12\n"
                   ".subckt opamp a b c p m\nE1 c 0 a b 100000\n.ends\n.end\n")
        png3 = render_netlist_schematic(EXP3_NL, tmp / "sch_exp3.png", title="exp3")
        check("布局: 多端元件(X)+子电路 网表渲染成功", png3 is not None and png3.exists())

        # ---- 8. 程序化数值调参（tune_hint → 确定性改源幅度/频率）----
        from app.tuner import _spice_val, numeric_tune

        NL2 = ("* synth\nV1 a 0 SIN(0 1 1000)\nV2 b 0 SIN(0 0.33 3000)\n"
               "R1 a sum 10k\nR2 b sum 30k\n.end\n")
        tuned, note = numeric_tune(NL2, [
            {"kind": "vpp", "measured": 2.5, "target": 5.0, "freq": 1000},
            {"kind": "freq", "measured": 950.0, "target": 1000.0, "freq": 950.0},
        ])
        check("tuner: 返回新网表", tuned is not None, note)
        if tuned:
            l1 = [ln for ln in tuned.splitlines() if ln.startswith("V1")][0]
            l2 = [ln for ln in tuned.splitlines() if ln.startswith("V2")][0]
            check("tuner: 1kHz 源幅度按比例缩放", "SIN(0 2 " in l1, l1)
            check("tuner: 偏差源频率被校正（3000 源不动）", "3000" in l2 or "3157" in l2, l2)
        tuned2, _ = numeric_tune("* osc\nVcc vcc 0 12\nQ1 a b c m\n.model m NPN\n.end\n",
                                 [{"kind": "vpp", "measured": 3, "target": 6, "freq": 1000}])
        check("tuner: 无匹配 SIN 源时返回 None（回退 LLM）", tuned2 is None)

        # 谐波比调参：加法器 R_h 与谐波比成反比
        SYN = ("* synth\nV1 n1 0 SIN(0 1 1000)\nV3 n3 0 SIN(0 1 3000)\n"
               "R1 n1 sum 10k\nR3 n3 sum 200k\nRf sum out 10k\n.end\n")
        tuned3, note3 = numeric_tune(SYN, [{"kind": "harmonic", "measured": 0.05,
                                            "target": 1 / 3, "signal": "sum", "freq": 3000}])
        check("tuner: 谐波 hint 定位加权电阻", tuned3 is not None, note3)
        if tuned3:
            r3_line = [ln for ln in tuned3.splitlines() if ln.startswith("R3")][0]
            new_r3 = _spice_val(r3_line.split()[3])
            check("tuner: R3 按反比缩放（200k×0.15=30k）", abs(new_r3 - 30000) < 1, r3_line)
            r1_line = [ln for ln in tuned3.splitlines() if ln.startswith("R1")][0]
            check("tuner: 基波电阻不动", "10k" in r1_line, r1_line)

        # 过滤用例在 main 开头已经跑过。这里只确认 -n 确实没加载仿真目录里的 spiceinit。
        spice_dir = tmp / "spiceinit"
        spice_dir.mkdir()
        (spice_dir / ".spiceinit").write_text("echo SPICEINIT_LOADED\n", encoding="utf-8")
        sim_sp = run_netlist(RC_NETLIST, workdir=spice_dir)
        check("安全: -n 不加载 .spiceinit",
              sim_sp.ok and "SPICEINIT_LOADED" not in (sim_sp.stdout + sim_sp.stderr + sim_sp.log),
              (sim_sp.stderr or sim_sp.log)[:160])

        # ---- 10. Traces.analysis 字段（AC 数据被当 tran 判分曾致 sensor 假失败）----
        sim_ac2 = run_netlist(AC_NETLIST, workdir=tmp / "an_ac")
        if sim_ac2.raw_path:
            check("analysis: ac 网表识别为 ac",
                  measure.load_traces(sim_ac2.raw_path).analysis == "ac")
        sim_tr2 = run_netlist(RC_NETLIST, workdir=tmp / "an_tran")
        if sim_tr2.raw_path:
            check("analysis: tran 网表识别为 tran",
                  measure.load_traces(sim_tr2.raw_path).analysis == "tran")
        sim_op2 = run_netlist(OP_NETLIST, workdir=tmp / "an_op")
        if sim_op2.raw_path:
            check("analysis: op 网表识别为 op",
                  measure.load_traces(sim_op2.raw_path).analysis == "op")

        # ---- 11. 起振/限幅确定性修复（bench 两失败任务的闭环）----
        OSC_NL = ("* square osc 1k (relaxation)\nV1 vcc 0 DC 12\n"
                  "Rf out in 4.55k\nC1 in 0 100n\nR1 out fb 10k\nR2 fb 0 10k\n"
                  "X1 fb in out opamp\n.subckt opamp a b c\nE1 c 0 a b 100000\n.ends\n"
                  ".control\nset filetype=ascii\ntran 5u 10m\n"
                  "write out.raw v(out) v(in)\n.endc\n.end\n")
        tuned_up, note_up = numeric_tune(OSC_NL, [{"kind": "startup", "message": ""}])
        check("tuner: startup hint 插入 .ic", tuned_up is not None and ".ic v(in)=" in tuned_up,
              note_up)
        if tuned_up:
            ic_idx = next(i for i, ln in enumerate(tuned_up.splitlines())
                          if ln.startswith(".ic"))
            ctrl_idx = next(i for i, ln in enumerate(tuned_up.splitlines())
                            if ln.strip() == ".control")
            check("tuner: .ic 插在 .control 之前", ic_idx < ctrl_idx)
        # 双电容场景（bench 实锤）：最大的是控制脚旁路 10n 而非定时 7.16n，
        # 只插一个会挑错——必须两个节点都插
        TWO_CAP = ("* 555-ish\nVcc vcc 0 DC 5\nR1 vcc dis 1k\nR2 dis thr 3.6k\n"
                   "C1 thr 0 7.16n\nC2 ctrl 0 10n\n.end\n")
        tuned_tc, note_tc = numeric_tune(TWO_CAP, [{"kind": "startup", "message": ""}])
        ics = [ln for ln in (tuned_tc or "").splitlines() if ln.startswith(".ic")]
        check("tuner: 双电容插两行 .ic（定时+旁路都覆盖）",
              tuned_tc is not None and len(ics) == 2
              and ".ic v(ctrl)=" in tuned_tc and ".ic v(thr)=" in tuned_tc,
              (note_tc, tuned_tc))
        tuned_up2, _ = numeric_tune(tuned_up or OSC_NL, [{"kind": "startup", "message": ""}])
        check("tuner: 已有 .ic 时不再重复插", tuned_up2 is None)

        SUM_NL = ("* summer\nVcc vcc 0 DC 15\nV1 a 0 DC 1\nE1 out 0 a 0 1\nE2 mid 0 a 0 100000\n"
                  "R1 out 0 1meg\nR2 mid 0 1meg\n.end\n")
        tuned_cl, note_cl = numeric_tune(SUM_NL, [{"kind": "clamp", "message": ""}])
        check("tuner: clamp 只改高增益 E 源（增益1求和源不动）",
              tuned_cl is not None
              and "E1 out 0 a 0 1" in tuned_cl
              and "max(-14.5, min(100000*v(a,0), 14.5))" in tuned_cl,
              (note_cl, tuned_cl))
        # 端到端：对称不振 → .ic 起振 → 幅度上天 → min/max 钳位 → ~1kHz 方波
        # （链式依赖三段仿真，任一段失败只判该段 FAIL，不许带崩后续断言）
        from app.measure import dominant_freq
        sim_o1 = run_netlist(OSC_NL, workdir=tmp / "osc")
        check("osc: 原网表仿真通过（静态亚稳）", sim_o1.ok)
        if sim_o1.raw_path:
            tr_o1 = measure.load_traces(sim_o1.raw_path)
            vo1 = next(v for k, v in tr_o1.signals.items() if "out" in k.lower())
            check("osc: 对称网表判非周期（未起振）", dominant_freq(tr_o1.time, vo1) is None)
        if tuned_up:
            sim_o2 = run_netlist(tuned_up, workdir=tmp / "osc")
            if sim_o2.raw_path:
                tr_o2 = measure.load_traces(sim_o2.raw_path)
                vo2 = next(v for k, v in tr_o2.signals.items() if "out" in k.lower())
                dom2 = dominant_freq(tr_o2.time, vo2)
                check("osc: .ic 打破静态点，输出有明显变化", float(np.ptp(vo2)) > 0.5)
                check("osc: 无钳位时幅度上天（>1e6V，触发 clamp 的场景）",
                      float(np.ptp(vo2)) > 1e6, f"vpp={float(np.ptp(vo2)):.3g}")
                tuned_cl2, _ = numeric_tune(tuned_up, [{"kind": "clamp", "message": ""}])
                if tuned_cl2:
                    sim_o3 = run_netlist(tuned_cl2, workdir=tmp / "osc")
                    if sim_o3.raw_path:
                        tr_o3 = measure.load_traces(sim_o3.raw_path)
                        vo3 = next(v for k, v in tr_o3.signals.items() if "out" in k.lower())
                        dom3 = dominant_freq(tr_o3.time, vo3)
                        check("osc: 钳位后 vpp≈23V（±11.5 轨）",
                              abs(float(np.ptp(vo3)) - 23.0) < 0.5,
                              f"vpp={float(np.ptp(vo3)):.3g}")
                        check("osc: 钳位后频率≈1kHz",
                              dom3 is not None and abs(dom3[0] - 1000) < 60,
                              f"f={None if dom3 is None else dom3[0]:.0f}")

        # ---- 12. 兼容层：多 plot raw + CIDER 静态拦截 + 超时报错透出 ----
        from app.measure import _fallback_parse, split_plot_sections

        mp = tmp / "multiplot.raw"
        mp.write_text(
            "Title: demo\nPlotname: Transient Analysis\nFlags: real\n"
            "No. Variables: 2\nNo. Points: 2\nVariables:\n\t0\ttime\ttime\n\t1\tv(out)\tvoltage\n"
            "Values:\n0 0.0\n\t0.0\n1 0.001\n\t9.9\n"
            "Title: demo\nPlotname: AC Analysis\nFlags: complex\n"
            "No. Variables: 2\nNo. Points: 2\nVariables:\n\t0\tfrequency\tfrequency\n\t1\tv(out)\tvoltage\n"
            "Values:\n0 10\n\t1.0,0.5\n1 100\n\t0.5,0.2\n")
        secs = split_plot_sections(mp.read_text())
        check("多plot: 按 Title 切出 2 段", len(secs) == 2)
        tr_mp = measure.load_traces(mp)
        check("多plot: 取末段(AC)且警告带段名",
              tr_mp.analysis == "ac"
              and tr_mp.warning is not None and "2 个 plot" in tr_mp.warning
              and "AC Analysis" in tr_mp.warning, str(tr_mp.warning))
        check("多plot: 数据是末段的（|1+0.5j|≈1.118 开头）",
              abs(float(tr_mp.signals["v(out)"][0]) - 1.118) < 0.01
              and len(tr_mp.signals["v(out)"]) == 2)
        tr_mp2 = _fallback_parse(mp)
        check("多plot: fallback 分段后不再搅拌（老实现产出混杂数据）",
              len(tr_mp2.signals.get("v(out)", [])) == 2
              and abs(float(tr_mp2.signals["v(out)"][0]) - 1.118) < 0.01,
              str(tr_mp2.signals))

        cc = checks.run_checks("* c\nQ1 c b e mq\n.model mq nbjt level=2\n.tran 1u 1m\nV1 b 0 0\n")
        check("兼容: CIDER NBJT 模型被拦截并给出改法",
              any("CIDER" in e and "compact" in e for e in cc.errors), str(cc.errors))
        cc2 = checks.run_checks("* c\nQ1 c b e mq\n.model mq npn\n.tran 1u 1m\nV1 b 0 0\n")
        cc3 = checks.run_checks("* m\nM1 d g s b mm\n.model mm nmos\n.tran 1u 1m\nV1 g 0 0\n")
        check("兼容: 标准 NPN/NMOS 不被误伤",
              not any("CIDER" in e for e in cc2.errors + cc3.errors))

        # 超时报错透出：步长收到 1us，保证 2s 上限内杀得掉（10us/10s 在 ngspice-42 上能跑完）
        from app import ngspice_runner

        _old_to = ngspice_runner._TIMEOUT
        try:
            ngspice_runner._TIMEOUT = 2
            t0 = time.monotonic()
            sim_to = run_netlist(
                "* long nonlinear tran\nV1 in 0 SIN(0 5 1k)\nD1 in mid d1\n"
                "R1 mid out 1k\nC1 out 0 10n\n.model d1 D\n"
                ".control\nset filetype=ascii\ntran 1u 30\nwrite out.raw v(out)\n.endc\n.end\n",
                workdir=tmp / "hang")
            check("兼容: 超时网表按上限被杀且报错点明原因",
                  not sim_to.ok and "超时" in sim_to.error_snippet
                  and "收敛死循环" in sim_to.error_snippet
                  and time.monotonic() - t0 < 15,
                  sim_to.error_snippet[:120])
        finally:
            ngspice_runner._TIMEOUT = _old_to

        # ---- 工作区（Workspace：路径守卫 / 任务清单 / 会话持久化）----
        from app.workspace import Workspace, WorkspaceError, default_workspace

        def _perm(fn) -> bool:
            try:
                fn()
                return False
            except PermissionError:
                return True

        wsroot = (tmp / "ws1").resolve()
        wsroot.mkdir()
        ws = Workspace(wsroot)
        try:
            Workspace("relative/path")
            rel_bad = False
        except WorkspaceError:
            rel_bad = True
        check("工作区: 相对路径被拒", rel_bad)
        check("工作区: 正常 resolve 返回区内绝对路径",
              ws.resolve("docs/a.txt") == (wsroot / "docs" / "a.txt").resolve())
        check("工作区: .. 逃逸被拒", _perm(lambda: ws.resolve("docs/../../evil.txt")))
        check("工作区: 区外绝对路径被拒",
              _perm(lambda: ws.resolve(wsroot.parent / "evil.txt")))
        check("工作区: 恶意 task_id 被守卫拦截",
              _perm(lambda: ws.task_sim_dir("../../evil")))
        tid = ws.new_task_id()
        check("工作区: task_id 含时间戳且唯一", "-" in tid and tid != ws.new_task_id())
        d = ws.task_docs_dir(tid)
        (d / "evidence.json").write_text(
            '{"ok": true, "request": "r", "metrics": {"a": 1}}', encoding="utf-8")
        (d / "wave.png").write_bytes(b"png")
        tasks = ws.list_tasks()
        check("工作区: list_tasks 读到任务与文件清单",
              len(tasks) == 1 and tasks[0]["task_id"] == tid and tasks[0]["ok"] is True
              and tasks[0]["files"] == ["evidence.json", "wave.png"], str(tasks))
        ws.save_sessions({"s1": {"id": "s1", "netlist": "N", "history": []}})
        check("工作区: 会话状态落盘可往返",
              Workspace(wsroot).load_sessions().get("s1", {}).get("netlist") == "N")
        check("工作区: 缺省工作区指向应用根 out/",
              str(default_workspace().root)
              == str(Path(__file__).resolve().parent.parent / "out"))

        # ---- LLM 供应商配置（前端可配 + SSRF 校验 + 多供应商方言）----
        def _llm_reject(url: str) -> str:
            try:
                llm.validate_base_url(url)
                return ""
            except llm.LLMError as e:
                return str(e)

        for bad in ("ftp://example.com/v1", "example.com/v1",
                    "http://localhost:11434/v1", "http://api.localhost/v1",
                    "http://127.0.0.1:8000/v1", "http://192.168.1.5/v1",
                    "http://10.0.0.1/v1", "http://169.254.169.254/v1",
                    "http://[::1]:8000/v1"):
            check(f"LLM配置: 拒绝 {bad}", bool(_llm_reject(bad)))

        # 测试占位 Key（运行时拼接，非任何真实凭据）
        _test_key = "sk-" + "dummy" * 8
        _old_llm = (llm._BASE_URL, llm._MODEL, llm._API_KEY, llm._client)
        _old_settings_env = os.environ.get("VOLTPROOF_SETTINGS")
        _old_priv = os.environ.get("VOLTPROOF_ALLOW_PRIVATE_LLM")
        _setf = tmp / "llm_settings.json"
        os.environ["VOLTPROOF_SETTINGS"] = str(_setf)
        try:
            # 豁免开关：机主显式放行本机模型服务（Ollama/LM Studio）
            os.environ["VOLTPROOF_ALLOW_PRIVATE_LLM"] = "1"
            check("LLM配置: 豁免开关放行本机地址", _llm_reject("http://localhost:11434/v1") == "")
            d = llm.configure(base_url="http://127.0.0.1:1234/v1/",
                              api_key=_test_key,
                              model="local-model-x")
            check("LLM配置: configure 生效且 Key 脱敏",
                  d["base_url"] == "http://127.0.0.1:1234/v1"
                  and d["model"] == "local-model-x"
                  and d["has_key"] is True
                  and _test_key not in str(d) and d.get("api_key") is None, str(d))
            check("LLM配置: 配置落盘且可回读",
                  _setf.exists() and llm.load_runtime_config().get("model") == "local-model-x")
            check("LLM配置: 客户端已重置待重建", llm._client is None)
            check("LLM配置: 非 DeepSeek 方言判定", llm._deepseek_dialect() is False)
            # 方言落到请求参数：非 DeepSeek 供应商不下发 thinking，temperature 恒可调
            cap2: dict = {}
            llm._client = NS(chat=NS(completions=NS(create=lambda **kw: cap2.update(kw) or NS(
                choices=[NS(finish_reason="stop", message=NS(content="ok", reasoning_content=""))],
                usage=None))))
            llm.chat("s", "u", temperature=0.7)
            check("LLM配置: 非 DeepSeek 供应商不下发 thinking 扩展",
                  "extra_body" not in cap2 and cap2.get("temperature") == 0.7,
                  str(cap2.get("extra_body")))
            # 非法 URL：先校验后改动，状态不被污染
            os.environ.pop("VOLTPROOF_ALLOW_PRIVATE_LLM", None)
            _before = llm._BASE_URL
            try:
                llm.configure(base_url="http://192.168.0.1/v1")
                rejected = False
            except llm.LLMError:
                rejected = True
            check("LLM配置: 非法 URL 拒绝且状态不变",
                  rejected and llm._BASE_URL == _before)
        finally:
            llm._BASE_URL, llm._MODEL, llm._API_KEY, llm._client = _old_llm
            if _old_settings_env is None:
                os.environ.pop("VOLTPROOF_SETTINGS", None)
            else:
                os.environ["VOLTPROOF_SETTINGS"] = _old_settings_env
            if _old_priv is None:
                os.environ.pop("VOLTPROOF_ALLOW_PRIVATE_LLM", None)
            else:
                os.environ["VOLTPROOF_ALLOW_PRIVATE_LLM"] = _old_priv
            _setf.unlink(missing_ok=True)

        # ---- 13. 画板直仿（/api/draw 系列的确定性核心：零 LLM 验证）----
        from app import draw_api as _draw
        from app.workspace import Workspace as _WS
        _dws = _WS(tmp / "draw_ws")
        _dws.ensure()
        _dr = _draw.verify_drawn(OP_NETLIST, "分压实测", _dws)
        check("画板: 分压直仿通过", _dr["ok"] and _dr["stage"] == "done",
              f"stage={_dr['stage']} err={_dr['error'][:120]}")
        check("画板: 分压实测 v(out)=5V",
              _dr["metrics"] and abs(_dr["metrics"].get("v(out)_mean", 0) - 5.0) < 0.05,
              str(_dr.get("metrics")))
        check("画板: 波形/原理图 base64 产出",
              bool(_dr["waveform_b64"]) and bool(_dr["schematic_b64"]))
        check("画板: evidence.json 落盘",
              (_dws.docs_dir / _dr["task_id"] / "evidence.json").is_file())

        _dbg = _draw.verify_drawn(BAD_NETLIST, "无地+浮空", _dws)
        check("画板: 无地/浮空被静态检查拦下",
              (not _dbg["ok"]) and _dbg["stage"] == "checks" and _dbg["errors"],
              f"stage={_dbg['stage']}")

        _devil = """* evil
V1 a 0 1
R1 a 0 1k
.control
system calc
.endc
.end
"""
        _dsec = _draw.verify_drawn(_devil, "危险指令", _dws)
        check("画板: 危险 control 指令被安全门拦截",
              (not _dsec["ok"]) and _dsec["stage"] == "safety", f"stage={_dsec['stage']}")

        _dsing = """* capacitive divider: 静态检查能过（无浮空/有地），op 无直流通路报奇异矩阵
V1 a 0 DC 1
C1 a b 1u
C2 b 0 1u
.control
set filetype=ascii
op
write out.raw v(b)
.endc
.end
"""
        _dsn = _draw.verify_drawn(_dsing, "悬空矩阵", _dws)
        check("画板: 仿真失败带画板提示",
              (not _dsn["ok"]) and _dsn["stage"] == "simulate" and _dsn["hint"],
              f"stage={_dsn['stage']}")

        _dcid = "drawoff99"  # 项目制：画板轮不再写会话（历史由任务档案承载）
        _pnl = _dws.load_project().get("netlist") or ""
        check("画板: 成功结果写入项目上下文（what-if 可用）",
              "R2" in _pnl and "DC 12" in _pnl, _pnl[:80])
        check("画板: 画板轮不创建会话（线程与画板解耦）",
              not (_dws.convs_dir / f"{_dcid}.json").exists()
              and not list(_dws.convs_dir.glob("*.json")))

        # AI 解读：先验证"空项目给可读错误"（此时 project.netlist 已被分压实测
        # 填入，用独立空工作区验证），再 stub llm.chat 验证正常路径（零网络）
        from app.workspace import Workspace as _WS2
        _dws_empty = _WS2(tmp / "draw_ws_empty")
        _dws_empty.ensure()
        _derr = _draw.interpret_drawn(_dws_empty)
        check("画板: 无电路时解读给可读错误", "error" in _derr and "先点" in _derr["error"])
        _old_chat = llm.chat
        try:
            llm.chat = lambda *a, **kw: "这是测试解读。"
            _dint = _draw.interpret_drawn(_dws)
            check("画板: 解读文本返回", _dint.get("text") == "这是测试解读。")
            _evj = (_dws.docs_dir / _dr["task_id"] / "evidence.json").read_text(encoding="utf-8")
            check("画板: 解读回写任务档案（实验报告随之完整）",
                  "这是测试解读。" in _evj)
        finally:
            llm.chat = _old_chat

        # ---- 14. AI 画图：网表 → 画布的确定性转换（拓扑零短路的硬约束）----
        from app import canvas_layout as _cl
        from app.canvas_layout import netlist_to_canvas

        CE_NETLIST = """\\
* CE amplifier
Vcc vcc 0 DC 12
Vin in 0 SIN(0 0.02 1k)
Cin in base 10u
Rb1 vcc base 120k
Rb2 base 0 20k
Q1 col base emit 2N2222
Rc vcc col 6k
Re emit 0 500
Cout col out 10u
Rload out 0 100k
.model 2N2222 NPN(bf=150)
.control
set filetype=ascii
tran 10u 5m
write out.raw v(out) v(in)
.endc
.end
"""
        BRIDGE_NETLIST = """\\
* bridge rectifier
V1 a b SIN(0 12 50)
D1 a p DM1
D2 b p DM2
D3 n b DM3
D4 n a DM4
R1 p n 1k
C1 p n 100u
.model DM1 D
.model DM2 D
.model DM3 D
.model DM4 D
.control
set filetype=ascii
tran 100u 60m
write out.raw v(p) v(n)
.endc
.end
"""
        _c1 = netlist_to_canvas(AC_NETLIST)
        check("画布: RC 低通转换成功", _c1 is not None)
        if _c1:
            _types = [c["type"] for c in _c1["comps"]]
            check("画布: RC 元件/接地映射正确",
                  _types.count("R") == 1 and _types.count("C") == 1
                  and _types.count("GND") >= 1)
            check("画布: 分析类型回填（ac 10→100k）",
                  (_c1["analysis"] or {}).get("type") == "ac"
                  and (_c1["analysis"] or {}).get("fstop") == "100k")
            check("画布: write 输出网络贴标签", "out" in {l["text"] for l in _c1["labels"]})

        _c2 = netlist_to_canvas(CE_NETLIST)
        check("画布: 共射放大转换成功（拓扑终检过）", _c2 is not None)
        if _c2:
            _t2 = [c["type"] for c in _c2["comps"]]
            check("画布: 三极管→QN / 正弦源→VSIN",
                  "QN" in _t2 and "VSIN" in _t2)
            _l2 = {l["text"] for l in _c2["labels"]}
            check("画布: 电源与输出网络标签", {"vcc", "out", "in"} <= _l2)
            check("画布: 画板边界内落位",
                  all(0 <= c["x"] <= 50 and 0 <= c["y"] <= 35 for c in _c2["comps"]))

        _c3 = netlist_to_canvas(BRIDGE_NETLIST)
        check("画布: 桥式整流转换成功（非平面拓扑也能布）", _c3 is not None)
        if _c3:
            check("画布: 桥式四二极管齐全",
                  [c["type"] for c in _c3["comps"]].count("D") == 4)

        check("画布: 空网表返回 None", netlist_to_canvas("* empty\\n.end\\n") is None)

        # GND 引脚必须落在导线格点上（前端"共格点即连通"，否则合成网表失去节点 0）
        def _gnd_wired(cv):
            cover = set()
            for w in cv["wires"]:
                cover |= _cl._wire_pts([tuple(p) for p in w["pts"]])
            for c in cv["comps"]:
                if c["type"] == "GND":
                    if (c["x"], c["y"]) not in cover:
                        return False
            return True
        for _nm, _cv in (("RC", _c1), ("CE", _c2), ("桥式", _c3)):
            if _cv:
                check(f"画布: {_nm} 接地符号接入导线网", _gnd_wired(_cv))

        # ---- 15. 项目制：电路唯一权威在 project.json，会话是纯讨论线程 ----
        _pws = _WS(tmp / "proj_ws")
        _pws.ensure()
        _pws.save_project({"name": "测试项目", "canvas": {"comps": [{"type": "R", "x": 5, "y": 5,
                              "rot": 0, "name": "R1", "value": "1k"}], "wires": [], "labels": []},
                           "analysis": {"type": "op"}})
        _pr = _pws.load_project()
        check("项目: 读写往返", _pr.get("name") == "测试项目"
              and _pr["canvas"]["comps"][0]["name"] == "R1"
              and _pr["analysis"]["type"] == "op")
        (_pws.cp_dir / "project.json").write_text("{broken", encoding="utf-8")
        check("项目: 损坏容错返回空", _pws.load_project() == {})
        _pws.save_project({})

        # chat 线程（stub LLM）：项目上下文更新、线程文件无 netlist 写入
        from app import pipeline as _pl
        _pl._CONVERSATIONS.clear()
        _RC_CHAT = """```spice
* RC chat
V1 in 0 SIN(0 1 1k)
R1 in out 2k
C1 out 0 100n
.control
set filetype=ascii
tran 10u 5m
write out.raw v(out)
.endc
.end
```"""
        _old_chat2 = llm.chat
        _d_chat = {}
        try:
            llm.chat = lambda *a, **kw: _RC_CHAT
            _d_chat = _pl.chat_with_conversation("proj-thread-1", "做一个RC低通", workspace=_pws)
        finally:
            llm.chat = _old_chat2
        _thr = json.loads((_pws.convs_dir / "proj-thread-1.json").read_text(encoding="utf-8"))
        check("项目: chat 线程成功轮写入项目电路",
              "R1" in (_pws.load_project().get("netlist") or ""))
        _pcv = (_pws.load_project().get("canvas") or {}).get("comps") or []
        check("项目: chat 轮画布同步落布（统一页左栏刷新的数据源）",
              _d_chat.get("canvas_synced") is True
              and {c.get("name") for c in _pcv} >= {"V1", "R1", "C1"}
              and (_pws.load_project().get("analysis") or {}).get("type") == "tran",
              f"synced={_d_chat.get('canvas_synced')} comps={sorted(c.get('name') for c in _pcv)}")
        check("项目: 线程不再存电路快照",
              not _thr.get("netlist") and len(_thr["messages"]) == 2)

        # whatif 扫描元件清单走项目电路
        from app.whatif import scan_components
        check("项目: what-if 元件清单来自项目电路",
              any(c["name"] == "R1" for c in scan_components(_pws.load_project()["netlist"])))

        # source 标记：画板轮/线程轮的任务档案可区分（项目时间线数据源）
        _draw2 = _draw.verify_drawn(OP_NETLIST, "项目制分压", _pws)
        _srcs = {t.get("source") for t in _pws.list_tasks(limit=20)}
        check("项目: 任务档案带 source 标记", {"chat", "draw-sim"} <= _srcs, str(_srcs))

        print(f"\n{'='*40}\n{'全部通过' if not FAILURES else '失败: ' + ', '.join(FAILURES)}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
