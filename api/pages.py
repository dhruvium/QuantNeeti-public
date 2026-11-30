"""Static page rendering Blueprint (local workbench shell)."""
from __future__ import annotations

from flask import Blueprint, current_app, redirect, render_template, url_for

pages_bp = Blueprint("pages_bp", __name__)


@pages_bp.get("/")
@pages_bp.get("/lab")
def lab_page():
    return render_template("index.html")


@pages_bp.get("/dashboard")
def dashboard_redirect():
    return redirect(url_for(".lab_page"), code=302)


@pages_bp.get("/favicon.ico")
def favicon_ico():
    resp = current_app.send_static_file("images/favicon.ico")
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp
