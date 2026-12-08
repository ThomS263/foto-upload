import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import smtplib
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from email.message import EmailMessage
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pyzipper
from flask import (
    Blueprint,
    Response,
    after_this_request,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    stream_with_context,
    url_for,
)
from werkzeug.security import check_password_hash

from .media import files_in, media_file, preview, read_names, zip_chunks, zip_response
from .storage import Problem, directory, locked, read_json, safe_name, write_json
from .views import admin_ok, admin_stamp, payload, require_admin, share_target, storage

admin = Blueprint("admin", __name__, url_prefix="/admin")
VERSION = "4.2.0"

MAINTENANCE_DEFAULTS = {"trash_days": 30, "pending_hours": 24}
CLOUD_REMOTE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,62}")
CLOUD_PATH_RE = re.compile(r"[A-Za-z0-9_ ./-]{0,180}")
CLOUD_BACKUP_RE = re.compile(r"foto-upload-(\d{8})-(\d{6})\.zip")


def totp_file():
    return storage().root / ".admin-totp"


def recovery_file():
    return storage().root / ".admin-recovery-codes"


def use_recovery_code(code):
    path = recovery_file()
    if not path.is_file() or not isinstance(code, str):
        return False
    digest = hashlib.sha256(code.strip().upper().encode()).hexdigest()
    with locked(storage().locks / "recovery-codes"):
        remaining = [row.strip() for row in path.read_text().splitlines() if row.strip()]
        match = next((row for row in remaining if hmac.compare_digest(row, digest)), None)
        if not match:
            return False
        remaining.remove(match)
        from .storage import atomic_text
        atomic_text(path, "\n".join(remaining) + ("\n" if remaining else ""))
        os.chmod(path, 0o600)
    storage().audit("admin.recovery_code_used", remaining=len(remaining))
    return True


def totp_code(secret, moment=None):
    counter = int((moment or time.time()) // 30)
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 15
    return str((struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7fffffff) % 1_000_000).zfill(6)


def valid_totp(secret, code):
    return isinstance(code, str) and any(
        hmac.compare_digest(totp_code(secret, time.time() + step * 30), code.strip())
        for step in (-1, 0, 1)
    )


@admin.route("", methods=["GET", "POST"])
def panel():
    if request.method == "POST":
        store = storage()
        identity = request.remote_addr or "local"
        store.limit("admin", identity, 10, fail_only=True)
        password = request.form.get("password", "")
        if len(password) > 256 or not check_password_hash(store.admin_hash(), password):
            store.limit("admin", identity, 10)
            store.audit("admin.login_failed", reason="password")
            return render_template(
                "login.html",
                manager=True,
                first_login=store.bootstrap.is_file(),
                error="Das Passwort stimmt nicht.",
            ), 401
        otp_path = totp_file()
        otp = request.form.get("otp", "")
        if otp_path.is_file() and not (
            valid_totp(otp_path.read_text().strip(), otp) or use_recovery_code(otp)
        ):
            store.limit("admin", identity, 10)
            store.audit("admin.login_failed", reason="totp")
            return render_template("login.html", manager=True, totp_enabled=True,
                first_login=False, error="Der Sicherheitscode stimmt nicht."), 401
        session.permanent = True
        session["manager"] = admin_stamp()
        session["manager_seen"] = int(time.time())
        store.audit("admin.login")
        return redirect(url_for(".panel"), 303)
    if not admin_ok():
        return render_template(
            "login.html", manager=True, first_login=storage().bootstrap.is_file(),
            totp_enabled=totp_file().is_file()
        )
    return render_template("admin.html", managed_password=bool(storage().configured_hash))


@admin.route("/api/totp", methods=["GET", "PUT", "DELETE"])
def totp_settings():
    require_admin()
    path = totp_file()
    if request.method == "GET":
        return jsonify(enabled=path.is_file())
    data = request.get_json(silent=True) or {}
    if request.method == "DELETE":
        if not path.is_file() or not valid_totp(path.read_text().strip(), data.get("code", "")):
            raise Problem("Der Sicherheitscode stimmt nicht.", 403)
        path.unlink()
        recovery_file().unlink(missing_ok=True)
        storage().audit("admin.totp_disabled")
        return jsonify(ok=True, enabled=False)
    if path.is_file():
        raise Problem("Zwei-Faktor-Anmeldung ist bereits aktiviert.", 409)
    secret = str(data.get("secret", ""))
    if not secret:
        secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
        return jsonify(ok=True, secret=secret)
    if len(secret) != 32 or not valid_totp(secret, data.get("code", "")):
        raise Problem("Der Sicherheitscode stimmt nicht.")
    from .storage import atomic_text
    atomic_text(path, secret + "\n")
    os.chmod(path, 0o600)
    codes = [secrets.token_hex(4).upper() for _ in range(10)]
    atomic_text(
        recovery_file(),
        "\n".join(hashlib.sha256(code.encode()).hexdigest() for code in codes) + "\n",
    )
    os.chmod(recovery_file(), 0o600)
    storage().audit("admin.totp_enabled")
    return jsonify(ok=True, enabled=True, recovery_codes=codes)


@admin.post("/api/admin-sessions/revoke")
def revoke_sessions():
    require_admin()
    store = storage()
    store.revoke_admin_sessions()
    session["manager"] = admin_stamp()
    session["manager_seen"] = int(time.time())
    store.audit("admin.sessions_revoked")
    return jsonify(ok=True)


@admin.post("/logout")
def logout():
    if admin_ok():
        storage().audit("admin.logout")
    session.pop("manager", None)
    session.pop("manager_seen", None)
    return redirect(url_for("pages.home"), 303)


def orphan_previews(folder):
    return (
        thumb
        for thumb in (folder / ".thumbs").iterdir()
        if safe_name(thumb.name)
        and thumb.suffix == ".jpg"
        and not thumb.is_symlink()
        and thumb.is_file()
        and not (folder / thumb.name[:-4]).is_file()
        and not (folder / ".trash" / thumb.name[:-4]).is_file()
    )


@admin.get("/api/storage")
def disk_space():
    require_admin()
    usage = shutil.disk_usage(storage().root)
    return jsonify(total=usage.total, free=usage.free, reserve=current_app.config["MIN_FREE_BYTES"])


@admin.get("/api/status-token")
def status_token():
    """Expose the read-only monitoring token only inside an admin session."""
    require_admin()
    return jsonify(token=storage().status_token())


@admin.post("/api/status-token/rotate")
def rotate_status_token():
    """Invalidate the old read-only monitoring token."""
    require_admin()
    return jsonify(token=storage().rotate_status_token())


@admin.route("/api/public-url", methods=["GET", "PUT"])
def public_url():
    require_admin()
    if request.method == "GET":
        configured = storage().public_url(current_app.config["PUBLIC_URL"])
        return jsonify(url=configured, managed=bool(current_app.config["PUBLIC_URL"]))
    value = str((request.get_json(silent=True) or {}).get("url", "")).strip().rstrip("/")
    if value:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise Problem("Bitte eine vollständige HTTPS-Adresse ohne zusätzlichen Pfad eingeben.")
    storage().set_public_url(value)
    storage().audit("settings.public_url", configured=bool(value))
    return jsonify(ok=True, url=value)


@admin.get("/api/version")
def version():
    require_admin()
    result = {"current": VERSION, "latest": None}
    try:
        req = Request(
            "https://api.github.com/repos/ThomS263/foto-upload/releases/latest",
            headers={"User-Agent": "Foto-Upload"},
        )
        with urlopen(req, timeout=4) as response:
            tag = json.load(response).get("tag_name", "")
        if isinstance(tag, str) and len(tag) <= 32:
            result["latest"] = tag.lstrip("v")
    except (OSError, URLError, ValueError):
        pass
    return jsonify(result)


@admin.get("/api/diagnostics")
def diagnostics():
    require_admin()
    store = storage()
    public = store.public_url(current_app.config["PUBLIC_URL"])
    usage = shutil.disk_usage(store.root)
    backup_status = store.root / ".backup-status.json"
    backup = read_json(backup_status) if backup_status.exists() else {}
    issues = []
    if not public:
        issues.append("Keine feste öffentliche HTTPS-Adresse für QR-Codes eingerichtet.")
    elif not public.startswith("https://"):
        issues.append("Die öffentliche Adresse verwendet kein HTTPS.")
    if usage.free <= current_app.config["MIN_FREE_BYTES"] * 2:
        issues.append("Der freie Speicher wird knapp.")
    if not backup.get("success"):
        issues.append("Noch keine erfolgreiche automatische Sicherung vorhanden.")
    expired = sum(
        1 for event in store.events().values()
        if event.get("share_expires") and event["share_expires"] <= time.time()
    )
    if expired:
        issues.append(f"{expired} abgelaufene Gästefreigabe(n) können deaktiviert werden.")
    return jsonify(
        public_url=public,
        https=bool(public and public.startswith("https://")),
        free=usage.free,
        backup=backup.get("success", 0),
        expired=expired,
        issues=issues,
        update_command="cd foto-upload && git pull --ff-only origin main && docker compose up -d --build --wait",
    )


@admin.get("/api/events/<slug>/files")
def album_files(slug):
    require_admin()
    event = storage().events().get(slug)
    if not event:
        raise Problem("Album nicht gefunden.", 404)
    folder = storage().folder(event)
    names = read_names(folder)
    files = []
    for path in files_in(folder):
        stat = path.stat()
        files.append(
            {
                "name": path.name,
                "guest": names.get(path.name, ""),
                "size": stat.st_size,
                "time": int(stat.st_mtime),
            }
        )
    files.sort(key=lambda item: (item["time"], item["name"]), reverse=True)
    return jsonify(files=files)


@admin.get("/api/events/<slug>/duplicates")
def album_duplicates(slug):
    require_admin()
    event = storage().events().get(slug)
    if not event:
        raise Problem("Album nicht gefunden.", 404)
    folder = storage().folder(event)
    groups = {}
    for path in files_in(folder):
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while chunk := source.read(1024**2):
                digest.update(chunk)
        groups.setdefault((path.stat().st_size, digest.hexdigest()), []).append(path.name)
    duplicates = [
        {"size": size, "files": sorted(names)}
        for (size, _digest), names in groups.items() if len(names) > 1
    ]
    duplicates.sort(key=lambda row: (-row["size"], row["files"]))
    storage().audit("album.duplicates_checked", album=slug, groups=len(duplicates))
    return jsonify(groups=duplicates, files=sum(len(row["files"]) for row in duplicates))


@admin.get("/api/events/<slug>/export")
def album_export(slug):
    require_admin()
    store = storage()
    event = store.events().get(slug)
    if not event:
        raise Problem("Album nicht gefunden.", 404)
    folder = store.folder(event)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=store.root, prefix=".album-export-", suffix=".json",
        encoding="utf-8", delete=False,
    ) as handle:
        info = Path(handle.name)
        json.dump({"version": VERSION, "slug": slug, "album": {
            key: value for key, value in event.items() if key != "password_hash"
        }}, handle, ensure_ascii=False, indent=2)
    entries = [("album.json", info)]
    for name, archive_name in (
        (".meta.jsonl", "metadata.jsonl"),
        (".gallery.json", "gallery.json"),
        (".cover.jpg", "cover.jpg"),
    ):
        path = folder / name
        if path.is_file() and not path.is_symlink():
            entries.append((archive_name, path))
    entries.extend(("originals/" + path.name, path) for path in files_in(folder))
    entries.extend(
        ("thumbnails/" + path.name, path) for path in (folder / ".thumbs").iterdir()
        if path.is_file() and not path.is_symlink() and path.suffix == ".jpg"
    )

    def generate():
        try:
            yield from zip_chunks(entries)
        finally:
            info.unlink(missing_ok=True)

    store.audit("album.export", album=slug, files=len(entries))
    return Response(
        stream_with_context(generate()), mimetype="application/zip",
        headers={"Content-Disposition": f'attachment; filename="foto-upload-{slug}.zip"',
                 "X-Accel-Buffering": "no"},
    )


@admin.delete("/api/events/<slug>/files/<path:filename>")
def delete_file(slug, filename):
    require_admin()
    event = storage().events().get(slug)
    if not event:
        raise Problem("Album nicht gefunden.", 404)
    folder = storage().folder(event)
    with locked(folder / ".metadata.lock"):
        path = media_file(folder, filename)
        trash = directory(folder / ".trash")
        target = trash / filename
        if target.exists() or target.is_symlink():
            raise Problem("Eine Datei mit diesem Namen liegt bereits im Papierkorb.", 409)
        os.replace(path, target)
    storage().audit("file.trash", album=slug, file=filename)
    return jsonify(ok=True)


@admin.route("/api/events/<slug>/trash", methods=["GET", "POST"])
def trash_files(slug):
    require_admin()
    event = storage().events().get(slug)
    if not event:
        raise Problem("Album nicht gefunden.", 404)
    folder = storage().folder(event)
    with locked(folder / ".metadata.lock"):
        trash = directory(folder / ".trash")
        if request.method == "GET":
            return jsonify(
                files=[{"name": p.name, "size": p.stat().st_size} for p in files_in(trash)]
            )
        filename = payload().get("name")
        source = media_file(trash, filename)
        target = folder / filename
        if target.exists() or target.is_symlink():
            raise Problem("Im Album gibt es bereits eine Datei mit diesem Namen.", 409)
        os.replace(source, target)
    storage().audit("file.restore", album=slug, file=filename)
    return jsonify(ok=True)


@admin.route("/api/events", methods=["GET", "POST"])
def albums():
    require_admin()
    store = storage()
    if request.method == "POST":
        data = payload()
        store.change(data.get("slug"), data, "create")
        store.audit("album.create", album=data.get("slug"))
        return jsonify(ok=True), 201
    results = []
    for slug, event in store.events().items():
        folder = store.folder(event)
        stats = [p.stat() for p in files_in(folder)]
        result = {key: event[key] for key in (
            "title", "subtitle", "folder", "archived", "public_access", "allow_upload",
            "allow_gallery", "allow_download", "expose_gps", "allow_reactions",
            "allow_comments", "event_date", "tone"
        )}
        result.update(
            slug=slug,
            files=len(stats),
            bytes=sum(item.st_size for item in stats),
            latest=max((int(item.st_mtime) for item in stats), default=0),
            orphan_thumbs=sum(1 for _ in orphan_previews(folder)),
            needs_password=event.get("needs_password", False),
            share_expires=event.get("share_expires", 0),
            quota_bytes=int(event.get("quota_bytes", 0)),
        )
        if not event["archived"] and event["public_access"]:
            result.update(share=share_target(slug, event), qr=url_for("pages.qr", slug=slug))
        results.append(result)
    return jsonify(results)


@admin.route("/api/events/<slug>", methods=["PUT", "DELETE"])
def edit(slug):
    require_admin()
    if request.method == "DELETE":
        storage().change(slug, {}, "archive")
    else:
        storage().change(slug, payload(), "edit")
    storage().audit("album.archive" if request.method == "DELETE" else "album.edit", album=slug)
    return jsonify(ok=True)


@admin.post("/api/events/<slug>/cover")
def event_cover(slug):
    require_admin()
    event = storage().events().get(slug)
    if not event:
        raise Problem("Album nicht gefunden.", 404)
    image = request.files.get("cover")
    if not image or not image.filename:
        raise Problem("Bitte ein Titelbild auswählen.")
    target = storage().folder(event) / ".cover.jpg"
    with locked(storage().locks / ("cover-" + slug)):
        if not preview(image.stream, target):
            raise Problem("Das Titelbild konnte nicht gelesen werden.")
    storage().audit("album.cover_changed", album=slug)
    return jsonify(ok=True)


@admin.post("/api/events/<slug>/restore")
def restore(slug):
    require_admin()
    storage().change(slug, {}, "restore")
    storage().audit("album.restore", album=slug)
    return jsonify(ok=True)


@admin.put("/api/admin-password")
def password():
    require_admin()
    storage().rotate_admin(payload().get("password"))
    session["manager"] = admin_stamp()
    session["manager_seen"] = int(time.time())
    storage().audit("admin.password_changed")
    return jsonify(ok=True)


@admin.post("/api/cleanup")
def cleanup():
    require_admin()
    store = storage()
    removed = 0
    for event in store.events().values():
        folder = store.folder(event)
        with locked(folder / ".metadata.lock"):
            for thumb in orphan_previews(folder):
                thumb.unlink()
                removed += 1
    store.audit("storage.cleanup", removed=removed)
    return jsonify(ok=True, removed=removed)


def maintenance_settings(store):
    path = store.root / ".maintenance.json"
    values = read_json(path) if path.exists() else {}
    return {
        "trash_days": int(values.get("trash_days", MAINTENANCE_DEFAULTS["trash_days"])),
        "pending_hours": int(values.get("pending_hours", MAINTENANCE_DEFAULTS["pending_hours"])),
    }


def run_maintenance(store, force=False):
    settings = maintenance_settings(store)
    stamp = store.locks / "last-maintenance"
    with locked(store.locks / "maintenance"):
        if not force and stamp.exists() and stamp.stat().st_mtime > time.time() - 3600:
            return {"trash": 0, "pending": 0, "skipped": True}
        now = time.time()
        removed = {"trash": 0, "pending": 0, "skipped": False}
        for event in store.events().values():
            folder = store.folder(event)
            trash = folder / ".trash"
            if settings["trash_days"] > 0 and trash.is_dir() and not trash.is_symlink():
                cutoff = now - settings["trash_days"] * 86400
                for path in files_in(trash):
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed["trash"] += 1
                        thumb = folder / ".thumbs" / f"{path.name}.jpg"
                        thumb.unlink(missing_ok=True)
            pending = folder / ".pending"
            if settings["pending_hours"] > 0 and pending.is_dir() and not pending.is_symlink():
                cutoff = now - settings["pending_hours"] * 3600
                for job in pending.iterdir():
                    if (job.is_symlink() or not job.is_dir()
                            or not re.fullmatch(r"[a-f0-9]{32}", job.name)
                            or job.stat().st_mtime >= cutoff):
                        continue
                    shutil.rmtree(job)
                    removed["pending"] += 1
        stamp.touch()
    if removed["trash"] or removed["pending"] or force:
        store.audit("storage.maintenance", **removed, **settings)
    return removed


@admin.route("/api/maintenance", methods=["GET", "PUT", "POST"])
def maintenance():
    require_admin()
    store = storage()
    path = store.root / ".maintenance.json"
    if request.method == "PUT":
        data = payload()
        try:
            trash_days = int(data.get("trash_days"))
            pending_hours = int(data.get("pending_hours"))
        except (TypeError, ValueError):
            raise Problem("Bitte gültige Aufbewahrungszeiten eingeben.") from None
        if not 0 <= trash_days <= 3650 or not 0 <= pending_hours <= 8760:
            raise Problem("Die Aufbewahrungszeit liegt außerhalb des erlaubten Bereichs.")
        write_json(path, {"trash_days": trash_days, "pending_hours": pending_hours})
        store.audit("maintenance.setting", trash_days=trash_days, pending_hours=pending_hours)
    result = run_maintenance(store, force=True) if request.method == "POST" else None
    return jsonify(settings=maintenance_settings(store), result=result)


@admin.get("/api/audit")
def audit_records():
    require_admin()
    store = storage()
    records = [
        {key: value for key, value in record.items() if key not in {"hash", "previous"}}
        for record in store.audit_records()
    ]
    return jsonify(records=records, integrity=store.audit_integrity())


def backup_entries(store):
    paths = [
        store.catalog,
        store.root / ".secret",
        store.admin_file,
        store.bootstrap,
        store.root / ".backup-settings.json",
        store.root / ".maintenance.json",
        store.root / ".admin-totp",
        store.root / ".admin-recovery-codes",
        store.admin_generation,
        store.audit_file,
    ]
    for event in store.events().values():
        folder = store.folder(event)
        paths.extend([folder / ".meta.jsonl", folder / ".gallery.json", folder / ".cover.jpg"])
        trash = folder / ".trash"
        if trash.is_dir() and not trash.is_symlink():
            paths.extend(files_in(trash))
        paths.extend(
            p for p in folder.iterdir() if safe_name(p.name) and p.suffix.lower() != ".zip"
        )
        paths.extend(
            p for p in (folder / ".thumbs").iterdir()
            if p.suffix == ".jpg" and not p.name.startswith(".")
        )
    return [
        (p.relative_to(store.root).as_posix(), p)
        for p in paths
        if not p.is_symlink() and p.is_file()
    ]


def cloud_paths(store):
    return (
        store.root / ".cloud-settings.json",
        store.root / ".cloud-status.json",
        store.root / ".rclone.conf",
    )


def notification_paths(store):
    return store.root / ".notification-settings.json", store.root / ".notification-status.json"


def notification_settings(store, public=False):
    path, _ = notification_paths(store)
    values = read_json(path) if path.exists() else {}
    result = {
        "enabled": bool(values.get("enabled", False)),
        "webhook_url": str(values.get("webhook_url", "")),
        "email_to": str(values.get("email_to", "")),
        "smtp_host": str(values.get("smtp_host", "")),
        "smtp_port": int(values.get("smtp_port", 587)),
        "smtp_user": str(values.get("smtp_user", "")),
        "smtp_tls": bool(values.get("smtp_tls", True)),
        "upload_batch": int(values.get("upload_batch", 10)),
    }
    if not public:
        result["smtp_password"] = str(values.get("smtp_password", ""))
    else:
        result["smtp_password_set"] = bool(values.get("smtp_password"))
    return result


def deliver_notification(store, title, message):
    settings = notification_settings(store)
    if not settings["enabled"]:
        return {"sent": False, "error": "Benachrichtigungen sind deaktiviert."}
    errors = []
    delivered = 0
    webhook = settings["webhook_url"]
    if webhook:
        try:
            data = json.dumps({"title": title, "message": message, "source": "Foto-Upload"}).encode()
            with urlopen(Request(webhook, data=data, headers={"Content-Type": "application/json"}), timeout=8):
                delivered += 1
        except (OSError, URLError) as error:
            errors.append("Webhook: " + str(error))
    if settings["email_to"] and settings["smtp_host"]:
        try:
            mail = EmailMessage()
            mail["Subject"] = title
            mail["From"] = settings["smtp_user"] or "foto-upload@localhost"
            mail["To"] = settings["email_to"]
            mail.set_content(message)
            with smtplib.SMTP(settings["smtp_host"], settings["smtp_port"], timeout=10) as smtp:
                if settings["smtp_tls"]:
                    smtp.starttls()
                if settings["smtp_user"]:
                    smtp.login(settings["smtp_user"], settings["smtp_password"])
                smtp.send_message(mail)
            delivered += 1
        except (OSError, smtplib.SMTPException) as error:
            errors.append("E-Mail: " + str(error))
    result = {"sent": delivered > 0, "delivered": delivered, "error": " · ".join(errors), "time": int(time.time())}
    status_path = notification_paths(store)[1]
    with locked(store.locks / "notifications"):
        status = read_json(status_path) if status_path.exists() else {}
        status.update(result)
        write_json(status_path, status)
    return result


def send_notification(store, title, message):
    threading.Thread(
        target=deliver_notification, args=(store, title, message), daemon=True,
        name="foto-upload-notification",
    ).start()


def record_upload_notification(store, album):
    settings = notification_settings(store)
    if not settings["enabled"]:
        return
    _, status_path = notification_paths(store)
    with locked(store.locks / "notifications"):
        status = read_json(status_path) if status_path.exists() else {}
        pending = int(status.get("pending_uploads", 0)) + 1
        status["pending_uploads"] = pending
        write_json(status_path, status)
        if pending >= settings["upload_batch"]:
            status["pending_uploads"] = 0
            write_json(status_path, status)
            send_notification(store, "Neue Fotos", f"{pending} neue Dateien wurden zuletzt hochgeladen. Letztes Album: {album}.")


def check_admin_notifications(app):
    store = app.extensions["albums"]
    settings = notification_settings(store)
    if not settings["enabled"]:
        return
    free = shutil.disk_usage(store.root).free
    _, status_path = notification_paths(store)
    status = read_json(status_path) if status_path.exists() else {}
    if free < max(app.config["MIN_FREE_BYTES"] * 2, 2 * 1024**3) and time.time() > status.get("low_storage", 0) + 86400:
        status["low_storage"] = int(time.time())
        write_json(status_path, status)
        send_notification(store, "Speicher wird knapp", f"Foto-Upload hat nur noch {free / 1024**3:.1f} GiB freien Speicher.")


def cloud_settings(store):
    settings_path, status_path, config_path = cloud_paths(store)
    settings = read_json(settings_path) if settings_path.exists() else {}
    status = read_json(status_path) if status_path.exists() else {}
    return {
        "enabled": bool(settings.get("enabled", False)),
        "remote": str(settings.get("remote", "")),
        "path": str(settings.get("path", "Foto-Upload")),
        "keep_daily": int(settings.get("keep_daily", 14)),
        "keep_weekly": int(settings.get("keep_weekly", 8)),
        "keep_monthly": int(settings.get("keep_monthly", 12)),
        "configured": config_path.is_file(),
        "status": status,
    }


def rclone(store, *arguments, timeout=90):
    config_path = cloud_paths(store)[2]
    if not shutil.which("rclone"):
        raise Problem("rclone ist in diesem Container nicht installiert.", 503)
    if not config_path.is_file():
        raise Problem("Bitte zuerst eine rclone-Konfiguration hochladen.")
    try:
        return subprocess.run(
            ["rclone", "--config", str(config_path), "--contimeout", "15s", *arguments],
            check=True, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "RCLONE_CONFIG_PASS": os.getenv("RCLONE_CONFIG_PASS", "")},
        )
    except subprocess.TimeoutExpired:
        raise Problem("Die Cloud hat nicht rechtzeitig geantwortet.", 504) from None
    except subprocess.CalledProcessError as error:
        message = (error.stderr or error.stdout or "Cloud-Verbindung fehlgeschlagen.").strip()
        raise Problem(message[-500:], 502) from None


def validate_cloud_target(remote, path):
    remote = str(remote or "").strip()
    path = str(path or "").strip().strip("/")
    if (not CLOUD_REMOTE_RE.fullmatch(remote) or not CLOUD_PATH_RE.fullmatch(path)
            or any(part in {".", ".."} for part in Path(path).parts)):
        raise Problem("Remote-Name oder Zielordner ist ungültig.")
    return remote, path or "Foto-Upload"


def cloud_remote_type(store, remote):
    try:
        config = json.loads(rclone(store, "config", "dump", timeout=30).stdout or "{}")
        return str(config.get(remote, {}).get("type", ""))
    except (Problem, ValueError, TypeError):
        return ""


def cloud_backup_list(store, remote, target):
    result = rclone(
        store, "lsjson", f"{remote}:{target}", "--files-only", "--max-depth", "1",
        "--include", "foto-upload-*.zip", timeout=120,
    )
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        raise Problem("Die Cloud-Dateiliste konnte nicht gelesen werden.", 502) from None
    backups = []
    for row in rows:
        name = str(row.get("Name", ""))
        if CLOUD_BACKUP_RE.fullmatch(name):
            backups.append({"name": name, "size": int(row.get("Size", 0)), "time": row.get("ModTime", "")})
    return sorted(backups, key=lambda row: row["name"], reverse=True)


def retention_names(backups, daily, weekly, monthly):
    parsed = []
    for row in backups:
        match = CLOUD_BACKUP_RE.fullmatch(row["name"])
        if match:
            parsed.append((time.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S"), row["name"]))
    parsed.sort(reverse=True)
    keep = set()
    for limit, key in (
        (daily, lambda value: (value.tm_year, value.tm_yday)),
        (weekly, lambda value: (value.tm_year, value.tm_yday // 7)),
        (monthly, lambda value: (value.tm_year, value.tm_mon)),
    ):
        groups = []
        for value, name in parsed:
            group = key(value)
            if group not in groups and len(groups) < limit:
                groups.append(group)
                keep.add(name)
    return keep


def apply_cloud_retention(store, settings, remote, target):
    backups = cloud_backup_list(store, remote, target)
    keep = retention_names(
        backups, int(settings.get("keep_daily", 14)), int(settings.get("keep_weekly", 8)),
        int(settings.get("keep_monthly", 12)),
    )
    removed = 0
    for backup in backups:
        if backup["name"] not in keep:
            rclone(store, "deletefile", f"{remote}:{target}/{backup['name']}", timeout=120)
            removed += 1
    return removed


def run_cloud_backup(app, force=False):
    store = app.extensions["albums"]
    settings_path, status_path, _ = cloud_paths(store)
    with locked(store.locks / "cloud-backup"):
        settings = read_json(settings_path) if settings_path.exists() else {}
        previous = read_json(status_path) if status_path.exists() else {}
        if not settings.get("enabled") and not force:
            return previous
        if not force and time.time() < previous.get("attempted", 0) + 86400:
            return previous
        remote, target = validate_cloud_target(settings.get("remote"), settings.get("path"))
        now = int(time.time())
        result = {"attempted": now, "success": previous.get("success", 0), "error": ""}
        path = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=store.root, prefix=".cloud-backup-", suffix=".zip", delete=False
            ) as output:
                path = Path(output.name)
                for part in zip_chunks(backup_entries(store)):
                    output.write(part)
                output.flush()
                os.fsync(output.fileno())
            with zipfile.ZipFile(path) as archive:
                if archive.testzip() is not None:
                    raise OSError("Die lokale Sicherung ist beschädigt.")
            filename = time.strftime("foto-upload-%Y%m%d-%H%M%S.zip")
            destination = f"{remote}:{target}/{filename}"
            rclone(store, "copyto", str(path), destination, "--retries", "3", timeout=3600)
            rclone(store, "size", destination, "--json", timeout=120)
            removed = apply_cloud_retention(store, settings, remote, target)
            result.update(success=now, filename=filename, pruned=removed)
            store.audit("cloud.backup", remote=remote, success=True)
        except (Problem, OSError, zipfile.BadZipFile) as error:
            result["error"] = str(error)
            store.audit("cloud.backup", remote=remote, success=False)
            send_notification(store, "Cloud-Sicherung fehlgeschlagen", result["error"])
            if force:
                write_json(status_path, result)
                raise
        finally:
            if path:
                path.unlink(missing_ok=True)
        write_json(status_path, result)
        return result


@admin.route("/api/cloud", methods=["GET", "PUT", "POST"])
def cloud_backup():
    require_admin()
    store = storage()
    settings_path, _, _ = cloud_paths(store)
    if request.method == "PUT":
        data = payload()
        enabled = data.get("enabled")
        if not isinstance(enabled, bool):
            raise Problem("Ungültige Einstellung.")
        remote, path = validate_cloud_target(data.get("remote"), data.get("path"))
        try:
            retention = {name: int(data.get(name, default)) for name, default in (
                ("keep_daily", 14), ("keep_weekly", 8), ("keep_monthly", 12)
            )}
        except (TypeError, ValueError):
            raise Problem("Bitte gültige Aufbewahrungswerte eingeben.") from None
        if any(value < 0 or value > 3650 for value in retention.values()):
            raise Problem("Die Cloud-Aufbewahrung liegt außerhalb des erlaubten Bereichs.")
        if enabled and not cloud_paths(store)[2].is_file():
            raise Problem("Bitte zuerst eine rclone-Konfiguration hochladen.")
        write_json(settings_path, {"enabled": enabled, "remote": remote, "path": path, **retention})
        store.audit("cloud.setting", enabled=enabled, remote=remote)
    elif request.method == "POST":
        result = run_cloud_backup(current_app, force=True)
        return jsonify(ok=True, settings=cloud_settings(store), result=result)
    result = cloud_settings(store)
    if result["configured"]:
        remotes = rclone(store, "listremotes", timeout=30).stdout.splitlines()
        result["remotes"] = [name.removesuffix(":") for name in remotes]
        result["remote_type"] = cloud_remote_type(store, result["remote"]) if result["remote"] else ""
    else:
        result["remotes"] = []
    return jsonify(result)


@admin.post("/api/cloud/config")
def cloud_config():
    require_admin()
    upload = request.files.get("config")
    if not upload or not upload.filename:
        raise Problem("Bitte eine rclone.conf auswählen.")
    data = upload.read(256 * 1024 + 1)
    if not data or len(data) > 256 * 1024 or b"[" not in data or b"type" not in data:
        raise Problem("Die rclone-Konfiguration ist ungültig oder zu groß.")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise Problem("Die rclone-Konfiguration muss UTF-8-Text sein.") from None
    path = cloud_paths(storage())[2]
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        output.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    remotes = rclone(storage(), "listremotes", timeout=30).stdout.splitlines()
    storage().audit("cloud.config", remotes=len(remotes))
    return jsonify(ok=True, remotes=[name.removesuffix(":") for name in remotes])


@admin.post("/api/cloud/test")
def cloud_test():
    require_admin()
    data = payload()
    remote, _path = validate_cloud_target(data.get("remote"), data.get("path"))
    rclone(storage(), "lsd", f"{remote}:", "--max-depth", "1", timeout=60)
    storage().audit("cloud.test", remote=remote)
    return jsonify(ok=True)


@admin.route("/api/notifications", methods=["GET", "PUT", "POST"])
def notifications():
    require_admin()
    store = storage()
    settings_path, status_path = notification_paths(store)
    if request.method == "PUT":
        data = payload()
        webhook = str(data.get("webhook_url", "")).strip()[:500]
        if webhook:
            parsed = urlsplit(webhook)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise Problem("Bitte eine gültige Webhook-Adresse eingeben.")
        try:
            smtp_port = int(data.get("smtp_port", 587))
            upload_batch = int(data.get("upload_batch", 10))
        except (TypeError, ValueError):
            raise Problem("Port oder Upload-Anzahl ist ungültig.") from None
        if not 1 <= smtp_port <= 65535 or not 1 <= upload_batch <= 1000:
            raise Problem("Port oder Upload-Anzahl liegt außerhalb des erlaubten Bereichs.")
        existing = notification_settings(store)
        password = str(data.get("smtp_password", ""))[:256] or existing.get("smtp_password", "")
        values = {
            "enabled": bool(data.get("enabled", False)), "webhook_url": webhook,
            "email_to": str(data.get("email_to", "")).strip()[:254],
            "smtp_host": str(data.get("smtp_host", "")).strip()[:253], "smtp_port": smtp_port,
            "smtp_user": str(data.get("smtp_user", "")).strip()[:254],
            "smtp_password": password, "smtp_tls": bool(data.get("smtp_tls", True)),
            "upload_batch": upload_batch,
        }
        write_json(settings_path, values)
        os.chmod(settings_path, 0o600)
        store.audit("notifications.setting", enabled=values["enabled"], webhook=bool(webhook), email=bool(values["email_to"]))
    if request.method == "POST":
        result = deliver_notification(store, "Foto-Upload Test", "Die Admin-Benachrichtigungen funktionieren.")
        if not result["sent"]:
            raise Problem(result["error"] or "Es wurde kein Ziel eingerichtet.", 502)
        return jsonify(ok=True, result=result)
    return jsonify(settings=notification_settings(store, public=True), status=read_json(status_path) if status_path.exists() else {})


def download_cloud_backup(store, name):
    if not isinstance(name, str) or not CLOUD_BACKUP_RE.fullmatch(name):
        raise Problem("Ungültiger Sicherungsname.")
    settings = cloud_settings(store)
    remote, target = validate_cloud_target(settings["remote"], settings["path"])
    with tempfile.NamedTemporaryFile(
        dir=store.root, prefix=".cloud-restore-", suffix=".zip", delete=False
    ) as handle:
        path = Path(handle.name)
    try:
        rclone(store, "copyto", f"{remote}:{target}/{name}", str(path), "--retries", "3", timeout=3600)
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


@admin.get("/api/cloud/backups")
def cloud_backups():
    require_admin()
    store = storage()
    settings = cloud_settings(store)
    remote, target = validate_cloud_target(settings["remote"], settings["path"])
    return jsonify(backups=cloud_backup_list(store, remote, target))


@admin.post("/api/cloud/backups/preview")
def cloud_backup_preview():
    require_admin()
    store = storage()
    path = download_cloud_backup(store, payload().get("name"))
    try:
        result = inspect_backup(path, "")
    finally:
        path.unlink(missing_ok=True)
    store.audit("cloud.restore_preview", files=result["files"], albums=len(result["albums"]))
    return jsonify(ok=True, preview=result)


def apply_restore_archive(store, path):
    # Keep current administrator credentials, session secret and cloud access.
    allowed_roots = {".events.json", ".maintenance.json"}
    rollback = store.root / time.strftime(".restore-rollback-%Y%m%d-%H%M%S.zip")
    with rollback.open("wb") as output:
        for part in zip_chunks(backup_entries(store)):
            output.write(part)
    restored = 0
    with pyzipper.AESZipFile(path) as archive:
        for info in archive.infolist():
            name = info.filename
            if info.is_dir() or (name not in allowed_roots and not name.startswith("uploads/")):
                continue
            destination = store.root / name
            current = store.root
            for part in Path(name).parts[:-1]:
                current = current / part
                if current.exists() and current.is_symlink():
                    raise Problem("Die Wiederherstellung trifft auf einen verknüpften Ordner.", 409)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
                temporary = Path(output.name)
                try:
                    with archive.open(info) as source:
                        shutil.copyfileobj(source, output, 1024**2)
                    output.flush()
                    os.fsync(output.fileno())
                    os.replace(temporary, destination)
                    restored += 1
                finally:
                    temporary.unlink(missing_ok=True)
    return restored, rollback.name


@admin.post("/api/cloud/backups/restore")
def cloud_backup_restore():
    require_admin()
    data = payload()
    if data.get("confirmation") != "WIEDERHERSTELLEN":
        raise Problem("Bitte die Wiederherstellung ausdrücklich bestätigen.")
    store = storage()
    path = download_cloud_backup(store, data.get("name"))
    try:
        preview_result = inspect_backup(path, "")
        restored, rollback = apply_restore_archive(store, path)
    finally:
        path.unlink(missing_ok=True)
    store.audit("cloud.restore", files=restored, albums=len(preview_result["albums"]))
    return jsonify(ok=True, restored=restored, rollback=rollback, restart_required=True)


def write_backup_archive(path, entries, password, albums):
    with pyzipper.AESZipFile(
        path, "w", compression=zipfile.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
    ) as archive:
        archive.setpassword(password.encode("utf-8"))
        archive.setencryption(pyzipper.WZ_AES, nbits=256)
        archive.writestr(
            "backup-manifest.json",
            json.dumps({"format": 1, "version": VERSION, "created": int(time.time()), "albums": albums}),
        )
        for name, source in entries:
            archive.write(source, name)


def inspect_backup(upload, password):
    allowed_root_files = {
        ".events.json", ".secret", ".admin_password_hash", ".initial-admin-password",
        ".backup-settings.json", ".maintenance.json", ".admin-totp", ".admin-recovery-codes",
        ".admin-session-generation", ".audit.jsonl", "backup-manifest.json",
    }
    try:
        with pyzipper.AESZipFile(upload) as archive:
            archive.setpassword(password.encode("utf-8"))
            infos = archive.infolist()
            if not infos or len(infos) > 100_000:
                raise Problem("Die Sicherung enthält zu viele oder keine Dateien.")
            total = sum(info.file_size for info in infos)
            if total > 10 * 1024**4:
                raise Problem("Die entpackte Sicherung ist zu groß.")
            albums = set()
            for info in infos:
                name = info.filename
                parts = Path(name).parts
                if (info.is_dir() or Path(name).is_absolute() or ".." in parts
                        or "\\" in name or (name not in allowed_root_files and not name.startswith("uploads/"))):
                    raise Problem("Die Sicherung enthält einen nicht erlaubten Pfad.")
                if name.startswith("uploads/") and len(parts) >= 2:
                    albums.add(parts[1])
            if archive.testzip() is not None:
                raise Problem("Die Sicherung ist beschädigt.")
            manifest = {}
            if "backup-manifest.json" in archive.namelist():
                manifest = json.loads(archive.read("backup-manifest.json").decode("utf-8"))
                declared = manifest.get("albums", [])
                if isinstance(declared, list):
                    albums.update(name for name in declared if isinstance(name, str) and safe_name(name))
            return {
                "files": sum(not info.is_dir() for info in infos),
                "bytes": total,
                "albums": sorted(albums),
                "version": manifest.get("version", "ältere Sicherung"),
                "encrypted": any(info.flag_bits & 0x1 for info in infos),
            }
    except Problem:
        raise
    except (zipfile.BadZipFile, RuntimeError, ValueError, UnicodeError, json.JSONDecodeError):
        raise Problem("Sicherung oder Passwort ist ungültig.") from None


def automatic_backup(app):
    store = app.extensions["albums"]
    config = store.root / ".backup-settings.json"
    status = store.root / ".backup-status.json"
    with locked(store.locks / "automatic-backup"):
        settings = read_json(config) if config.exists() else {}
        previous = read_json(status) if status.exists() else {}
        if not settings.get("enabled") or time.time() < previous.get("attempted", 0) + 86400:
            return
        now = int(time.time())
        result = {"attempted": now, "success": previous.get("success", 0), "error": ""}
        tmp = None
        try:
            target = Path(app.config["BACKUP_DIR"])
            if not app.config["BACKUP_DIR"] or not target.is_dir():
                raise OSError("Der zweite Speicher ist nicht verfügbar.")
            filename = (
                time.strftime("foto-upload-auto-%Y%m%d-%H%M%S-") + secrets.token_hex(3) + ".zip"
            )
            with tempfile.NamedTemporaryFile(dir=target, prefix=".backup-", delete=False) as out:
                tmp = Path(out.name)
                for part in zip_chunks(backup_entries(store)):
                    out.write(part)
                out.flush()
                os.fsync(out.fileno())
            with zipfile.ZipFile(tmp) as archive:
                if archive.testzip() is not None:
                    raise OSError("Die Sicherung ist beschädigt.")
            os.replace(tmp, target / filename)
            result["success"] = now
        except (OSError, zipfile.BadZipFile) as error:
            result["error"] = str(error)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)
        write_json(status, result)


@admin.route("/api/automatic-backup", methods=["GET", "PUT"])
def backup_settings():
    require_admin()
    store = storage()
    path = store.root / ".backup-settings.json"
    if request.method == "PUT":
        enabled = payload().get("enabled")
        if not isinstance(enabled, bool):
            raise Problem("Ungültige Einstellung.")
        if enabled and (
            not current_app.config["BACKUP_DIR"]
            or not Path(current_app.config["BACKUP_DIR"]).is_dir()
        ):
            raise Problem("Bitte zuerst einen zweiten Speicher als PHOTO_BACKUP_DIR einbinden.")
        with locked(store.locks / "automatic-backup"):
            write_json(path, {"enabled": enabled})
        store.audit("backup.setting", enabled=enabled)
    settings = read_json(path) if path.exists() else {}
    status = store.root / ".backup-status.json"
    return jsonify(
        enabled=settings.get("enabled", False), status=read_json(status) if status.exists() else {}
    )


@admin.get("/backup")
def backup():
    require_admin()
    store = storage()
    entries = backup_entries(store)
    store.audit("backup.download")
    filename = time.strftime("foto-upload-%Y%m%d-%H%M%S-") + secrets.token_hex(3) + ".zip"
    destination = current_app.config["BACKUP_DIR"]
    if not destination:
        return zip_response(entries, filename)
    directory = Path(destination)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".backup-", delete=False) as out:
        tmp = Path(out.name)
        try:
            for part in zip_chunks(entries):
                out.write(part)
            out.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return send_file(path, mimetype="application/zip", as_attachment=True)


@admin.post("/backup/encrypted")
def encrypted_backup():
    require_admin()
    password = request.form.get("password", "")
    if len(password) < 12 or len(password) > 256:
        raise Problem("Das Sicherungspasswort muss 12 bis 256 Zeichen lang sein.")
    store = storage()
    with tempfile.NamedTemporaryFile(
        dir=store.root, prefix=".encrypted-backup-", suffix=".zip", delete=False
    ) as handle:
        path = Path(handle.name)
    try:
        write_backup_archive(
            path, backup_entries(store), password,
            sorted(event["folder"] for event in store.events().values()),
        )
        with pyzipper.AESZipFile(path) as archive:
            archive.setpassword(password.encode("utf-8"))
            if archive.testzip() is not None:
                raise OSError("Die Sicherung konnte nicht geprüft werden.")
    except Exception:
        path.unlink(missing_ok=True)
        raise

    @after_this_request
    def remove_temporary(response):
        path.unlink(missing_ok=True)
        return response

    store.audit("backup.encrypted_download")
    filename = time.strftime("foto-upload-encrypted-%Y%m%d-%H%M%S.zip")
    return send_file(path, mimetype="application/zip", as_attachment=True, download_name=filename)


@admin.post("/api/backup/preview")
def backup_preview():
    require_admin()
    upload = request.files.get("backup")
    password = request.form.get("password", "")
    if not upload or not upload.filename:
        raise Problem("Bitte eine Sicherungsdatei auswählen.")
    if len(password) > 256:
        raise Problem("Das Passwort ist zu lang.")
    result = inspect_backup(upload.stream, password)
    storage().audit(
        "backup.preview", files=result["files"], albums=len(result["albums"]),
        encrypted=result["encrypted"],
    )
    return jsonify(ok=True, preview=result)
