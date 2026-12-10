"""HTTP Basic roles and CSRF protection for same-origin dashboard controls."""

import hashlib
import hmac
import os
from pathlib import Path

from flask import abort, g, jsonify, request

PREFIX = "SNAPCHAT"


def configure_access(app, reader_endpoints, public_endpoints):
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

    @app.before_request
    def authorize():
        if request.endpoint in public_endpoints:
            return
        auth = request.authorization
        role = auth.username if auth and auth.type == "basic" else None
        secret = None
        if role in ("operator", "reader"):
            setting = f"{PREFIX}_{role.upper()}_TOKEN"
            secret_file = os.getenv(setting + "_FILE")
            if secret_file:
                try:
                    secret = Path(secret_file).read_text(encoding="utf-8").rstrip("\r\n")
                except (OSError, UnicodeError):
                    pass
            else:
                secret = os.getenv(setting)
        if not secret or not hmac.compare_digest((auth.password or "").encode(), secret.encode()):
            return (
                jsonify(error="Authentication required"),
                401,
                {"WWW-Authenticate": 'Basic realm="SNAPCHAT", charset="UTF-8"'},
            )
        g.role = role
        if role != "operator" and request.endpoint not in reader_endpoints:
            abort(403)
        g.csrf_token = hmac.new(secret.encode(), b"SNAPCHAT dashboard form", hashlib.sha256).hexdigest()
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if role != "operator":
                abort(403)
            # Browsers cannot add this header cross-origin without a permitted CORS preflight.
            if request.headers.get("X-Dashboard-Request") != "1" and not hmac.compare_digest(
                request.form.get("csrf", "").encode(), g.csrf_token.encode()
            ):
                abort(403)

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
            "img-src https://*.sc-cdn.net https://sc-cdn.net https://*.snapchat.com https://snapchat.com"
        )
        return response
