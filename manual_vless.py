"""Operator-supplied VLESS profiles. No server provisioning is performed."""
from datetime import datetime, timezone
from urllib.parse import urlsplit, parse_qs
import uuid
from flask import jsonify, request

def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS manual_vless (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        uri TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 1)""")

def profiles(db):
    ensure(db)
    return [r["uri"] for r in db.execute("SELECT uri FROM manual_vless WHERE enabled=1 ORDER BY id").fetchall()]

def register(api, db_connection, require_role):
    @api.route("/webapp/admin/manual-vless", methods=["POST", "OPTIONS"])
    def manual_vless():
        if request.method == "OPTIONS":
            return "", 204
        actor, error = require_role("deputy_owner")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        action = body.get("action", "list")
        with db_connection() as db:
            ensure(db)
            if action == "add":
                name = body.get("name", "")
                uri = body.get("uri", "")
                if not isinstance(name, str) or not name.strip() or len(name)>80 or not isinstance(uri,str) or len(uri)>8192:
                    return jsonify(error="invalid_fields"), 400
                try:
                    uri = uri.strip()
                    p = urlsplit(uri)
                    uuid.UUID(p.username or "")
                    q = parse_qs(p.query)
                    if p.scheme != "vless" or not p.hostname or not p.port or p.password or p.port>65535 or any(c.isspace() for c in uri):
                        raise ValueError()
                    if q.get("type", [""])[0] not in ("ws","grpc") or q.get("security", [""])[0] not in ("tls","reality"):
                        raise ValueError()
                except (ValueError, TypeError):
                    return jsonify(error="invalid_vless_uri"), 400
                import sqlite3
                try:
                    db.execute("INSERT INTO manual_vless(name,uri) VALUES(?,?)", (name.strip(),uri))
                except sqlite3.IntegrityError:
                    return jsonify(error="duplicate"), 409
            elif action in ("delete","toggle"):
                try:
                    ident=int(body.get("id"))
                except (ValueError,TypeError):
                    return jsonify(error="invalid_id"), 400
                if action=="delete":
                    db.execute("DELETE FROM manual_vless WHERE id=?", (ident,))
                else:
                    db.execute("UPDATE manual_vless SET enabled=1-enabled WHERE id=?", (ident,))
            elif action!="list":
                return jsonify(error="invalid_action"), 400
            rows=db.execute("SELECT id,name,enabled FROM manual_vless ORDER BY id").fetchall()
            return jsonify(servers=[dict(r) for r in rows])
