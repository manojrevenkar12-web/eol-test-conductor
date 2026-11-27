"""Gate, evaluation report, README results block and the dashboard, all generated from reports/*.json.

python -m sim.report
"""

from __future__ import annotations

import hashlib
import html
import json
from collections import defaultdict
from typing import Any

import yaml

from eol.domain.plan import ROOT

REPORTS = ROOT / "reports"
DESIGNS = ["naive", "conductor", "conductor_no_guard_band"]
LABEL = {"naive": "Naive first version", "conductor": "Conductor", "conductor_no_guard_band": "Conductor, no guard band"}
SUM = [
    "units",
    "shipped",
    "failed",
    "quarantined",
    "truly_bad",
    "escapes",
    "false_rejects",
    "quarantined_good",
    "passed_without_full_evidence",
    "misattributed_rows",
    "rows_written",
    "lost_results",
    "duplicate_rows",
    "duplicate_deliveries_absorbed",
    "line_stop_min",
    "crashes",
    "records",
    "records_verified",
    "erp_units_missing",
    "line_hours",
]


def pooled(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[r["design"]].append(r)
    for d, rs in by.items():
        p: dict[str, Any] = {k: round(sum((r.get(k) or 0) for r in rs), 3) for k in SUM}
        p["seeds"] = [r["seed"] for r in rs]
        p["throughput_per_h"] = round(p["shipped"] / p["line_hours"], 1)
        p["false_reject_rate"] = round(p["false_rejects"] / p["units"], 4)
        p["escape_rate"] = round(p["escapes"] / max(1, p["shipped"]), 4)
        p["records_verified_share"] = round(p["records_verified"] / p["records"], 4) if p["records"] else 0.0
        p["erp_units_missing"] = None if any(r.get("erp_units_missing") is None for r in rs) else p["erp_units_missing"]
        out[d] = p
    if "naive" in out:
        for d in out:
            out[d]["throughput_vs_naive"] = round(out[d]["throughput_per_h"] / out["naive"]["throughput_per_h"], 3)
    return out


def gate(p: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rules = yaml.safe_load((ROOT / "config" / "gate.yaml").read_text())
    checks = []
    for design, metrics in rules.items():
        for metric, rule in metrics.items():
            v = p[design][metric]
            ok = v is not None and (("max" not in rule or v <= rule["max"]) and ("min" not in rule or v >= rule["min"]))
            checks.append({"design": design, "metric": metric, "value": v, "rule": rule, "ok": ok})
    return checks


def load(which: str) -> list[dict[str, Any]] | None:
    f = REPORTS / f"{which}.json"
    return json.loads(f.read_text()) if f.exists() else None


def heldout_lock_ok() -> bool:
    lock, f = REPORTS / "heldout.lock", REPORTS / "heldout.json"
    return lock.exists() and f.exists() and lock.read_text().strip() == hashlib.sha256(f.read_bytes()).hexdigest()


ROWS = [
    ("escapes", "Bad units shipped"),
    ("false_rejects", "Good units failed"),
    ("misattributed_rows", "Results stored for the wrong unit"),
    ("passed_without_full_evidence", "Passed without a full set of results"),
    ("lost_results", "Results lost"),
    ("duplicate_rows", "Duplicate result rows"),
    ("line_stop_min", "Line stopped waiting for the service (min)"),
    ("throughput_per_h", "Units shipped per line hour"),
    ("records_verified_share", "Judged units with a verified signed record"),
]


def fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float) and not v.is_integer():
        return f"{v:.1%}" if v <= 1.0 and v > 0 and v != round(v, 1) else f"{v:g}"
    return f"{int(v):,}" if isinstance(v, (int, float)) else str(v)


def table(p: dict[str, dict[str, Any]]) -> str:
    designs = [d for d in DESIGNS if d in p]
    lines = ["| | " + " | ".join(LABEL[d] for d in designs) + " |", "|---|" + "--:|" * len(designs)]
    for k, name in ROWS:
        cells = []
        for d in designs:
            v = p[d].get(k)
            cells.append(
                "n/a"
                if (k == "records_verified_share" and not p[d]["records"])
                else (f"{v:.0%}" if k == "records_verified_share" else fmt(v))
            )
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def gate_md(checks: list[dict[str, Any]]) -> str:
    out = ["| Check | Rule | Value | |", "|---|---|--:|---|"]
    for c in checks:
        rule = " and ".join(f"{k} {v}" for k, v in c["rule"].items())
        out.append(f"| {c['metric']} | {rule} | {c['value']} | {'pass' if c['ok'] else '**FAIL**'} |")
    return "\n".join(out)


def readme_block(dev: dict[str, Any], held: dict[str, Any] | None, gates: dict[str, bool]) -> str:
    n = dev["conductor"]
    s = [
        f"Simulated shifts of {n['units'] // len(n['seeds'])} units each, three product variants, the same units and the same faults "
        f"for every design (instrument timeouts and stale replies, lost acknowledgements, PLC drops, parts scanned early at the infeed, "
        f"duplicate deliveries, {n['crashes'] // len(n['seeds'])} orchestrator crashes and service outages per shift).",
        "",
        f"**Dev seeds {dev['conductor']['seeds']}** (gate: {'pass' if gates['dev'] else 'FAIL'})",
        "",
        table(dev),
    ]
    if held:
        s += [
            "",
            f"**Held-out seeds {held['conductor']['seeds']}, run once** (gate: {'pass' if gates['heldout'] else 'FAIL'}; "
            f"lock {'verified' if heldout_lock_ok() else 'MISSING'})",
            "",
            table(held),
        ]
    s += ["", "Generated by `eol report` from `reports/*.json`; the dashboard is `reports/dashboard.html`."]
    return "\n".join(s)


# --- dashboard -------------------------------------------------------------------------------

CSS = """
:root{--paper:#f6f5f1;--card:#fff;--ink:#14171c;--ink2:#545a64;--ink3:#8a8f98;--rule:#e2dfd7;--grid:#eeebe4;
--naive:#c8442f;--cond:#1668a8;--abl:#b7861f;--ok:#2f7a4f;--bad:#b3261e;--r:10px;--gap:16px;
--mono:"IBM Plex Mono","JetBrains Mono",ui-monospace,monospace;--sans:"IBM Plex Sans","Inter",ui-sans-serif,system-ui,sans-serif}
@media (prefers-color-scheme:dark){:root{--paper:#121417;--card:#191b1f;--ink:#ecebe7;--ink2:#a8adb5;--ink3:#7c818a;--rule:#2b2e34;
--grid:#23262b;--naive:#e0705a;--cond:#5ea3d6;--abl:#b8862a;--ok:#5fbf86;--bad:#ef6f66}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:14px/1.5 var(--sans)}
main{max-width:1140px;margin:0 auto;padding:36px 28px 56px}
.kicker{font:600 11px var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--ink3)}
h1{font:600 30px/1.15 var(--sans);margin:6px 0 0;letter-spacing:-.01em}.sub{color:var(--ink2);max-width:78ch;margin:10px 0 24px}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:var(--gap)}
.tile{background:var(--card);border:1px solid var(--rule);border-radius:var(--r);padding:14px 16px}
.tile b{display:block;font:600 28px/1.1 var(--mono);font-variant-numeric:tabular-nums}.tile span{color:var(--ink2);font-size:12px}
.tile small{display:block;color:var(--ink3);font:11px var(--mono);margin-top:4px}
.card{background:var(--card);border:1px solid var(--rule);border-radius:var(--r);padding:18px 20px;margin-bottom:var(--gap)}
.card h2{font:600 15px var(--sans);margin:0 0 2px}.card p{color:var(--ink2);font-size:13px;margin:0 0 12px}
.legend{display:flex;gap:18px;font-size:12px;color:var(--ink2);margin:0 0 10px;flex-wrap:wrap}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.rows{display:grid;grid-template-columns:240px 1fr;row-gap:10px;column-gap:16px;align-items:center}
.rows .name{font-size:13px;color:var(--ink)}.rows svg{width:100%;height:auto;display:block;overflow:visible}
.lbl{fill:var(--ink2);font:11px var(--mono)}.v{fill:var(--ink);font:600 11px var(--mono)}
.bar{rx:3}.bar:hover{opacity:.85}
.split{display:grid;grid-template-columns:1fr 1fr;gap:var(--gap)}
table{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
th,td{padding:6px 6px;border-bottom:1px solid var(--rule);text-align:right}th:first-child,td:first-child{text-align:left}
th{color:var(--ink3);font-weight:500;font-family:var(--mono);font-size:11px}
.seeds td:nth-child(2),.seeds th:nth-child(2){text-align:left}
.ok{color:var(--ok);font-weight:600}.bad{color:var(--bad);font-weight:600}
.tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--paper);font:12px var(--mono);padding:6px 8px;border-radius:6px;
opacity:0;transform:translateY(4px);transition:opacity .12s cubic-bezier(.2,0,0,1),transform .12s cubic-bezier(.2,0,0,1)}
.tip.on{opacity:1;transform:none}
footer{color:var(--ink3);font-size:12px;margin-top:8px}
@media (max-width:860px){.tiles{grid-template-columns:repeat(2,1fr)}.split{grid-template-columns:1fr}.rows{grid-template-columns:1fr}}
@media (prefers-reduced-motion:reduce){.tip{transition:none}}
"""

COLOR = {"naive": "var(--naive)", "conductor": "var(--cond)", "conductor_no_guard_band": "var(--abl)"}


def bars(p: dict[str, dict[str, Any]], key: str, unit: str = "") -> str:
    designs = [d for d in DESIGNS if d in p]
    vals = [float(p[d].get(key) or 0) for d in designs]
    top = max(vals) or 1.0
    w, bh, gap = 560.0, 14.0, 4.0
    out = [f'<svg viewBox="0 0 {w + 90:.0f} {len(designs) * (bh + gap):.0f}" role="img" aria-label="{html.escape(key)}">']
    for i, (d, v) in enumerate(zip(designs, vals, strict=True)):
        y = i * (bh + gap)
        bw = max(2.0, w * v / top) if v else 0.0
        tip = f"{LABEL[d]}: {fmt(v)}{unit}"
        if bw:
            out.append(
                f'<rect class="bar" x="0" y="{y:.0f}" width="{bw:.1f}" height="{bh:.0f}" fill="{COLOR[d]}" data-tip="{html.escape(tip)}"/>'
            )
        out.append(f'<text class="v" x="{bw + 6:.1f}" y="{y + bh - 3:.0f}">{fmt(v)}{unit}</text>')
    out.append("</svg>")
    return "".join(out)


def per_seed(rows: list[dict[str, Any]]) -> str:
    head = "<tr><th>seed</th><th>design</th><th>shipped</th><th>bad shipped</th><th>good failed</th><th>wrong unit</th><th>line stop min</th><th>units/h</th></tr>"
    body = []
    for r in rows:
        body.append(
            f"<tr><td>{r['seed']}</td><td>{LABEL[r['design']]}</td><td>{r['shipped']}</td><td>{r['escapes']}</td>"
            f"<td>{r['false_rejects']}</td><td>{r['misattributed_rows']}</td><td>{r['line_stop_min']}</td><td>{r['throughput_per_h']}</td></tr>"
        )
    return f'<table class="seeds">{head}{"".join(body)}</table>'


def dashboard(
    dev: dict[str, Any],
    held: dict[str, Any] | None,
    dev_rows: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    gates: dict[str, bool],
) -> str:
    src = held or dev
    n, c = src["naive"], src["conductor"]
    tiles = [
        (f"{c['escapes']}", "bad units shipped by the conductor", f"naive: {n['escapes']} of {n['shipped']:,} shipped"),
        (f"{c['misattributed_rows']}", "results stored for the wrong unit", f"naive: {n['misattributed_rows']:,}"),
        (f"{c['line_stop_min']:g}", "minutes the line waited for the service", f"naive: {n['line_stop_min']:g} min"),
        (
            f"{c['throughput_vs_naive']:.2f}x",
            "units shipped per line hour vs naive",
            f"{c['throughput_per_h']:g} vs {n['throughput_per_h']:g} per h",
        ),
    ]
    tiles_html = "".join(f'<div class="tile"><b>{a}</b><span>{b}</span><small>{s}</small></div>' for a, b, s in tiles)
    legend = "".join(f'<span><i style="background:{COLOR[d]}"></i>{LABEL[d]}</span>' for d in DESIGNS if d in src)
    rows = "".join(f'<div class="name">{name}</div>{bars(src, k)}' for k, name in ROWS[:7])
    rows += f'<div class="name">{ROWS[7][1]}</div>{bars(src, "throughput_per_h")}'
    gate_rows = "".join(
        f"<tr><td>{c['metric']}</td><td>{' and '.join(f'{k} {v}' for k, v in c['rule'].items())}</td><td>{c['value']}</td>"
        f'<td class="{"ok" if c["ok"] else "bad"}">{"pass" if c["ok"] else "FAIL"}</td></tr>'
        for c in checks
    )
    which = f"held-out seeds {src['conductor']['seeds']} (run once, locked)" if held else f"dev seeds {src['conductor']['seeds']}"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>EOL Test Conductor: shift results</title><style>{CSS}</style></head><body><main>
<div class="kicker">eol-test-conductor · simulated production shifts</div>
<h1>The same units, the same faults, three ways to run the end-of-line test</h1>
<p class="sub">Each shift: {src["conductor"]["units"] // len(src["conductor"]["seeds"])} units of three variants through ICT, functional/IMU calibration and
provisioning, motor bench and 3D scan stations, with instrument timeouts and stale replies, lost acknowledgements, PLC link drops, early infeed scans,
duplicate deliveries, orchestrator crashes and service outages. Truth is known to the simulator only; every number below is scored against it.
Showing {which}.</p>
<section class="tiles">{tiles_html}</section>
<section class="card"><h2>Outcomes, pooled over the seeds</h2><p>Each row has its own scale. Lower is better except throughput.</p>
<div class="legend">{legend}</div><div class="rows">{rows}</div></section>
<div class="split">
<section class="card"><h2>Release gate</h2><p>config/gate.yaml · dev {"pass" if gates["dev"] else "FAIL"}{" · held-out " + ("pass" if gates.get("heldout") else "FAIL") if held else ""}</p>
<table><tr><th>check</th><th>rule</th><th>value</th><th></th></tr>{gate_rows}</table></section>
<section class="card"><h2>Per seed (dev)</h2><p>Same luck per seed: the designs differ only in how they run the test.</p>{per_seed(dev_rows)}</section>
</div>
<footer>Generated by <code>eol report</code> from reports/*.json. Simulated line; see the README for what is and is not simulated.</footer>
</main><div class="tip" id="tip"></div>
<script>
const tip=document.getElementById('tip');
document.querySelectorAll('[data-tip]').forEach(el=>{{
 el.addEventListener('mousemove',e=>{{tip.textContent=el.dataset.tip;tip.style.left=(e.clientX+12)+'px';tip.style.top=(e.clientY-28)+'px';tip.classList.add('on')}});
 el.addEventListener('mouseleave',()=>tip.classList.remove('on'));
}});
</script></body></html>
"""


def main() -> None:
    dev_rows = load("dev")
    if dev_rows is None:
        raise SystemExit("run `eol shift dev` first")
    held_rows = load("heldout")
    dev = pooled(dev_rows)
    held = pooled(held_rows) if held_rows else None
    dev_checks = gate(dev)
    held_checks = gate(held) if held else []
    gates = {"dev": all(c["ok"] for c in dev_checks), "heldout": bool(held_checks) and all(c["ok"] for c in held_checks)}
    summary = {
        "dev": dev,
        "heldout": held,
        "gate": {"dev": dev_checks, "heldout": held_checks, **gates},
        "heldout_lock_verified": heldout_lock_ok(),
    }
    (REPORTS / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    ev = [
        "# Evaluation",
        "",
        "Generated by `eol report`. Do not edit by hand.",
        "",
        "## Dev seeds",
        "",
        table(dev),
        "",
        gate_md(dev_checks),
    ]
    if held:
        ev += ["", "## Held-out seeds (run once)", "", table(held), "", gate_md(held_checks)]
    (REPORTS / "EVALUATION.md").write_text("\n".join(ev) + "\n")
    (REPORTS / "dashboard.html").write_text(dashboard(dev, held, dev_rows, held_checks or dev_checks, gates))
    readme = ROOT / "README.md"
    if readme.exists():
        text = readme.read_text()
        a, b = "<!-- results:start -->", "<!-- results:end -->"
        if a in text and b in text:
            pre, rest = text.split(a, 1)
            _, post = rest.split(b, 1)
            readme.write_text(pre + a + "\n" + readme_block(dev, held, gates) + "\n" + b + post)
    print(json.dumps({"gate": gates, "heldout_lock_verified": summary["heldout_lock_verified"]}))
    if not gates["dev"] or (held and not gates["heldout"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
