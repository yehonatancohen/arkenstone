"""Flask app: roadmap, V0 measurement (providers + calibration), a page per client, and a raw table browser."""
from __future__ import annotations

import math
import re
from datetime import date
from pathlib import Path

from flask import Flask, Response, abort, g, render_template, request
from markupsafe import Markup, escape

from geo.web import data, roadmap


def create_app(db_path=None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path

    def conn():
        if "conn" not in g:
            p = app.config["DB_PATH"]
            g.conn = data.connect_ro(Path(p).resolve() if p else None)
        return g.conn

    @app.teardown_appcontext
    def _close(_exc):
        c = g.pop("conn", None)
        if c is not None:
            c.close()

    # ---------- filters ----------
    def _ok(x):
        return x is not None and not (isinstance(x, float) and math.isnan(x))

    @app.template_filter("pct")
    def pct(x, digits=0):
        if not _ok(x):
            return "—"
        if digits == 0 and 0 < x < 0.01:
            return f"{x * 100:.1f}%"
        return f"{x * 100:.{digits}f}%"

    @app.template_filter("ci")
    def ci(r):
        """{'p','lo','hi','hits','n'} -> '22% (15–31%)'; unknown -> '—'."""
        if not r or not _ok(r.get("p")):
            return Markup('<span class="muted">—</span>')
        return Markup(f'<span class="rate">{pct(r["p"])}</span> <span class="ci">({pct(r["lo"])}–{pct(r["hi"])})</span>')

    @app.template_filter("eng")
    def eng(e):
        return data.ENGINE_NAMES.get(e, e)

    @app.template_filter("num")
    def num(x):
        return f"{x:,}" if isinstance(x, int) else ("—" if not _ok(x) else f"{x:,.1f}")

    @app.template_filter("md")
    def md(text):
        """Inline markdown from the roadmap: `code` and **bold** only."""
        s = str(escape(text or ""))
        s = re.sub(r"`([^`]+)`", r'<code dir="ltr">\1</code>', s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        return Markup(s)

    def phases():
        return roadmap.load(data.ROOT / "docs" / "roadmap.md")

    @app.template_filter("dict_without")
    def dict_without(d, key):
        return {k: v for k, v in d.items() if k != key}

    @app.template_filter("phase_name")
    def phase_name(title):
        return roadmap.name(title)

    @app.context_processor
    def _globals():
        return {"projects": data.projects(), "today": date.today().isoformat(), "nav": request.endpoint}

    def need_db():
        c = conn()
        if c is None:
            abort(503, f"אין מסד נתונים ב־{data.db_path()}")
        return c

    # ---------- pages ----------
    @app.route("/")
    def home():
        ph = phases()
        c = conn()
        cal = [(p, s) for p in data.projects() for s in [data.calibration_status(c, p)] if s] if c else []
        focus = roadmap.focus_step(data.ROOT / ".claude" / "roadmap-focus.json")
        return render_template("roadmap.html", phases=ph, here=roadmap.where_am_i(ph, focus), cal=cal)

    @app.route("/questions/<pid>")
    def questions(pid):
        c = need_db()
        p = data.project(pid) or abort(404)
        return render_template("questions.html", p=p, q=data.questions(c, p))

    @app.route("/questions/<pid>/answers")
    def answers(pid):
        c = need_db()
        p = data.project(pid) or abort(404)
        prompt = request.args.get("q", "")
        rows = data.answers(c, p, prompt)
        engines = sorted({r["engine"] for r in rows})
        sel = request.args.get("engine")
        return render_template("answers.html", p=p, prompt=prompt, engines=engines, sel=sel,
                               rows=[r for r in rows if not sel or r["engine"] == sel], total=len(rows))

    @app.route("/site/<pid>")
    def site(pid):
        c = need_db()
        p = data.project(pid) or abort(404)
        if not p["page_map"]:
            abort(404)
        return render_template("site.html", p=p, r=data.site_report(c, p))

    @app.route("/v0")
    def v0():
        c = need_db()
        projs = data.projects()
        cal = []
        for p in projs:
            st = data.calibration_status(c, p)
            if st:
                nz = data.noise(c, p)
                cal.append({"p": p, "status": st, "noise": nz, "summary": data.engine_summary(nz, p["cfg"]["domain"]),
                            "power": data.power_plan(c, p)})
        return render_template("v0.html", providers=data.provider_stats(c, projs), fields=data.FIELDS, cal=cal,
                               budget=data.budget(c), log=data.latest_log(), primaries=data.primaries(projs),
                               ps=data.power_settings())

    @app.route("/stage/<key>")
    def stage(key):
        """A page per later phase. Until a phase starts it shows its roadmap section only."""
        if key == "v0":
            return v0()
        ph = next((p for p in phases() if roadmap.slug(p["title"]) == key), None)
        if not ph:
            abort(404)
        return render_template("stage.html", ph=ph)

    @app.route("/client/<pid>")
    def client(pid):
        c = need_db()
        p = data.project(pid)
        if not p:
            abort(404)
        rep = data.client_report(c, p)
        for e in rep["engines"]:
            e["funnel_rows"] = data.funnel_rows(e.get("funnel"))
        return render_template("client.html", p=p, rep=rep, breaks=data.engine_breaks(c, p),
                               checks=data.engine_checks(c, p), status=data.calibration_status(c, p))

    @app.route("/tables")
    def tables():
        return render_template("tables.html", tables=data.tables(need_db()))

    @app.route("/tables/<name>")
    def table(name):
        c = need_db()
        names = {t["name"] for t in data.tables(c)}
        if name not in names:  # whitelist: never interpolate a name that is not a real table
            abort(404)
        page = max(1, request.args.get("page", 1, type=int))
        filters = {k[2:]: v for k, v in request.args.items() if k.startswith("f_")}
        if request.args.get("col") and request.args.get("val", "") != "":
            filters[request.args["col"]] = request.args["val"]
        order = request.args.get("order")
        desc = request.args.get("desc", "1") == "1"
        cols, rows, total = data.table_page(c, name, filters, order, desc, page)
        return render_template("table.html", name=name, cols=cols, rows=rows, total=total, page=page,
                               pages=max(1, math.ceil(total / 50)), filters=filters, order=order, desc=desc)

    @app.route("/tables/<name>/<int:rowid>")
    def table_row(name, rowid):
        c = need_db()
        if name not in {t["name"] for t in data.tables(c)}:
            abort(404)
        cols, row = data.table_row(c, name, rowid)
        if row is None:
            abort(404)
        return render_template("row.html", name=name, cols=cols, row=row, rowid=rowid)

    @app.route("/run/<run_id>")
    def run(run_id):
        d = data.run_detail(need_db(), run_id)
        if not d:
            abort(404)
        p = data.project(d["run"]["project"])
        return render_template("run.html", d=d, me=p["cfg"]["domain"] if p else None)

    @app.route("/run/<run_id>/raw")
    def run_raw(run_id):
        r = need_db().execute("SELECT raw_json FROM run WHERE id = ?", (run_id,)).fetchone()
        if not r or r["raw_json"] is None:
            abort(404)
        return Response(r["raw_json"], mimetype="application/json",
                        headers={"Content-Disposition": f"attachment; filename=raw-{run_id}.json"})

    @app.errorhandler(404)
    @app.errorhandler(503)
    def _err(e):
        return render_template("error.html", e=e), e.code

    return app
