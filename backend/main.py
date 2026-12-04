"""
CCTV Attendance System — FastAPI Backend
Stack:
- FastAPI, Neon PostgreSQL, Redis, Firebase
- Cloudinary, OpenCV LBPH, WebSockets
- Tapo C500 RTSP live video streaming
"""

import os
import re
import io
import csv
import hmac
import json
import sys
import time
import base64
import hashlib
import secrets
import asyncio
import threading
import calendar
import subprocess
import importlib.util

from datetime import datetime, timedelta, date, time as dt_time
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional


def _reexec_in_venv_if_needed() -> None:
    """When run directly without an active venv and missing deps, re-run with repo .venv."""
    if __name__ != "__main__" or sys.prefix != sys.base_prefix:
        return
    required = ("cv2", "fastapi", "uvicorn", "psycopg", "firebase_admin", "redis", "numpy")
    if all(importlib.util.find_spec(pkg) is not None for pkg in required):
        return
    repo_root = Path(__file__).resolve().parents[1]
    venv_python = repo_root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not venv_python.is_file():
        return
    proc = subprocess.Popen([str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]])
    try:
        raise SystemExit(proc.wait())
    except KeyboardInterrupt:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait()
        raise SystemExit(130)


_reexec_in_venv_if_needed()

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

import cloudinary
import cloudinary.uploader
from cloudinary.utils import private_download_url
import cv2
import firebase_admin
from firebase_admin import auth as firebase_auth
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
import numpy as np
import psycopg
from psycopg.rows import dict_row
import requests
from redis import Redis
from redis.asyncio import Redis as AsyncRedis

from fastapi import (
    FastAPI, Request, Response, HTTPException,
    Depends, WebSocket, UploadFile, File, Form,
    Query, Path as PathParam,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse, JSONResponse, RedirectResponse, StreamingResponse
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool


def _parse_cloudinary_url():
    url = os.getenv("CLOUDINARY_URL", "")
    if url and url.startswith("cloudinary://"):
        try:
            rest = url[len("cloudinary://"):]
            credentials, cloud_name = rest.rsplit("@", 1)
            api_key, api_secret = credentials.split(":", 1)
            if not os.getenv("CLOUDINARY_CLOUD_NAME"):
                os.environ["CLOUDINARY_CLOUD_NAME"] = cloud_name
            if not os.getenv("CLOUDINARY_API_KEY"):
                os.environ["CLOUDINARY_API_KEY"] = api_key
            if not os.getenv("CLOUDINARY_API_SECRET"):
                os.environ["CLOUDINARY_API_SECRET"] = api_secret
        except Exception:
            pass


_parse_cloudinary_url()


# ===========================================================================
# 1. CONFIGURATION
# ===========================================================================

DEFAULT_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://47000bc.hexacoresoftwaresolutions.in",
]
APP_ORIGIN      = os.getenv("APP_ORIGIN", "")
APP_ORIGINS     = list(dict.fromkeys(
    [o.strip().rstrip("/") for o in APP_ORIGIN.split(",") if o.strip()] + DEFAULT_ORIGINS
))
_VERCEL_ORIGIN_RE = re.compile(r"^https://[a-zA-Z0-9-]+\.vercel\.app$")
COOKIE_SECURE   = os.getenv("COOKIE_SECURE", "false").lower() == "true"
COOKIE_SAMESITE = os.getenv("COOKIE_SAMESITE", "").strip().lower()
SESSION_MAX_AGE = int(os.getenv("SESSION_MAX_AGE", "28800"))   # 8 hours


def _is_allowed_origin(origin: str) -> bool:
    clean = origin.strip().rstrip("/")
    return bool(clean and (clean in APP_ORIGINS or _VERCEL_ORIGIN_RE.match(clean)))


def _cookie_attrs(request: Request) -> dict:
    is_https = COOKIE_SECURE or request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"
    samesite = COOKIE_SAMESITE or ("none" if is_https else "lax")
    secure = True if samesite == "none" else is_https
    return {"httponly": True, "secure": secure, "samesite": samesite}


TZ              = os.getenv("ATTENDANCE_TIMEZONE", "Asia/Kolkata")
OFFICE_START    = os.getenv("OFFICE_START_TIME", "09:30")
CHANNEL         = "cctv:attendance"
FACE_THRESHOLD  = float(os.getenv("FACE_THRESHOLD", "65"))
CASCADE_PATH    = str(Path(__file__).resolve().parents[1] / "haarcascade_frontalface_default.xml")
UPLOAD_DIR      = Path(__file__).resolve().parents[1] / "uploads"

def _safe_filename_stem(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value).strip("._") or "file"


def _upload_image(
    raw: bytes,
    cloud_folder: str,
    local_subdir: str,
    filename_stem: str,
) -> tuple[str, str]:

    if (
        os.getenv("CLOUDINARY_CLOUD_NAME")
        and os.getenv("CLOUDINARY_API_KEY")
        and os.getenv("CLOUDINARY_API_SECRET")
    ):
        try:
            result = cloudinary.uploader.upload(
                raw,
                folder=cloud_folder,
                type="authenticated",
                resource_type="image",
            )
            return result.get("secure_url", ""), result.get("public_id", "")
        except Exception as exc:
            print(f"[UPLOAD] Cloudinary unavailable: {exc}")

    target_dir = UPLOAD_DIR / local_subdir
    target_dir.mkdir(parents=True, exist_ok=True)

    filename = f"{_safe_filename_stem(filename_stem)}.jpg"
    (target_dir / filename).write_bytes(raw)

    return "", f"local:{local_subdir}/{filename}"


# ===========================================================================
# 2. CAMERA GLOBALS
# ===========================================================================

_camera_stop = threading.Event()
_camera_lock = threading.Lock()
_camera_worker: Optional[threading.Thread] = None
_camera_status = "Stopped"

# Latest encoded CCTV frame for the browser's MJPEG stream.
_latest_jpeg: Optional[bytes] = None
_frame_lock = threading.Lock()
_frame_sequence = 0


def _publish_camera_frame(frame: np.ndarray):
    """Encode the latest camera frame as JPEG for the dashboard."""
    global _latest_jpeg, _frame_sequence

    try:
        success, buffer = cv2.imencode(
            ".jpg",
            frame,
            [cv2.IMWRITE_JPEG_QUALITY, 80],
        )

        if success:
            with _frame_lock:
                _latest_jpeg = buffer.tobytes()
                _frame_sequence += 1

    except Exception as exc:
        print(f"[VIDEO FRAME ERROR] {exc}")


def _clear_camera_frame():
    global _latest_jpeg, _frame_sequence

    with _frame_lock:
        _latest_jpeg = None
        _frame_sequence += 1


# ===========================================================================
# 3. DATABASE HELPERS
# ===========================================================================

def get_db():
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise HTTPException(503, "DATABASE_URL not configured")

    return psycopg.connect(
        url,
        row_factory=dict_row,
        connect_timeout=8,
    )


def get_redis() -> Redis:
    url = os.environ.get("REDIS_URL", "")
    if not url:
        raise HTTPException(503, "REDIS_URL not configured")

    return Redis.from_url(
        url,
        socket_connect_timeout=5,
        socket_timeout=5,
        decode_responses=True,
    )


async def get_async_redis() -> AsyncRedis:
    url = os.environ.get("REDIS_URL", "")
    if not url:
        raise HTTPException(503, "REDIS_URL not configured")

    return AsyncRedis.from_url(
        url,
        socket_connect_timeout=2,
        decode_responses=True,
    )


def run_migrations():
    """Create the required PostgreSQL tables if they do not exist."""

    with get_db() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cctv_employee (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                department TEXT DEFAULT '',
                designation TEXT DEFAULT '',
                phone TEXT DEFAULT '',
                email TEXT DEFAULT '',
                joining_date DATE,
                status TEXT DEFAULT 'Active',
                photo_url TEXT DEFAULT '',
                samples BYTEA[] NOT NULL DEFAULT ARRAY[]::BYTEA[],
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        for sql in (
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS department TEXT DEFAULT ''",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS designation TEXT DEFAULT ''",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS phone TEXT DEFAULT ''",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS email TEXT DEFAULT ''",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS joining_date DATE",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'Active'",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS photo_url TEXT DEFAULT ''",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS samples BYTEA[] NOT NULL DEFAULT ARRAY[]::BYTEA[]",
            "ALTER TABLE cctv_employee ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",
        ):
            conn.execute(sql)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cctv_event (
                id BIGSERIAL PRIMARY KEY,
                employee_id TEXT REFERENCES cctv_employee(id) ON DELETE SET NULL,
                occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                day DATE NOT NULL,
                direction TEXT CHECK(direction IN ('in','out')),
                image_url TEXT NOT NULL DEFAULT '',
                public_id TEXT DEFAULT '',
                UNIQUE(employee_id, day, direction)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id BIGSERIAL PRIMARY KEY,
                uid TEXT NOT NULL,
                action TEXT NOT NULL,
                description TEXT DEFAULT '',
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cctv_admin (
                uid TEXT PRIMARY KEY,
                email TEXT DEFAULT '',
                full_name TEXT NOT NULL DEFAULT '',
                company_name TEXT NOT NULL DEFAULT '',
                phone_number TEXT NOT NULL DEFAULT '',
                employee_count INTEGER,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                role TEXT NOT NULL DEFAULT 'admin',
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        for sql in (
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS full_name TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS company_name TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS phone_number TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS employee_count INTEGER",
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'admin'",
            "ALTER TABLE cctv_admin ADD COLUMN IF NOT EXISTS password_hash TEXT",
        ):
            conn.execute(sql)

        master_email = os.getenv("MASTER_ADMIN_EMAIL", "").strip().lower()
        master_password = os.getenv("MASTER_ADMIN_PASSWORD", "")
        if master_email and master_password:
            existing_master = conn.execute(
                "SELECT uid, password_hash FROM cctv_admin WHERE role = 'master' ORDER BY created_at LIMIT 1"
            ).fetchone()
            if not existing_master:
                conn.execute(
                    """
                    INSERT INTO cctv_admin
                        (uid, email, full_name, password_hash, active, role)
                    VALUES (%s, %s, 'Master Admin', %s, TRUE, 'master')
                    ON CONFLICT (uid) DO NOTHING
                    """,
                    (
                        f"master:{master_email}",
                        master_email,
                        _hash_master_password(master_password),
                    ),
                )
            elif not existing_master["password_hash"]:
                conn.execute(
                    "UPDATE cctv_admin SET password_hash = %s WHERE uid = %s AND password_hash IS NULL",
                    (_hash_master_password(master_password), existing_master["uid"]),
                )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cctv_system_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute(
            "INSERT INTO cctv_system_settings (setting_key, setting_value) VALUES ('admin_logins_enabled', TRUE) ON CONFLICT (setting_key) DO NOTHING"
        )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cctv_salary_structure (
                employee_id TEXT PRIMARY KEY
                    REFERENCES cctv_employee(id) ON DELETE CASCADE,
                basic_salary NUMERIC(12,2) NOT NULL DEFAULT 0,
                hra NUMERIC(12,2) NOT NULL DEFAULT 0,
                allowances NUMERIC(12,2) NOT NULL DEFAULT 0,
                deductions NUMERIC(12,2) NOT NULL DEFAULT 0,
                overtime_rate NUMERIC(10,2) NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cctv_payroll (
                id BIGSERIAL PRIMARY KEY,
                employee_id TEXT NOT NULL
                    REFERENCES cctv_employee(id) ON DELETE CASCADE,
                pay_month INT NOT NULL CHECK (pay_month BETWEEN 1 AND 12),
                pay_year INT NOT NULL CHECK (pay_year BETWEEN 2000 AND 2100),
                working_days INT NOT NULL DEFAULT 22,
                present_days INT NOT NULL DEFAULT 0,
                absent_days INT NOT NULL DEFAULT 0,
                late_days INT NOT NULL DEFAULT 0,
                worked_hours NUMERIC(10,2) NOT NULL DEFAULT 0,
                overtime_hours NUMERIC(10,2) NOT NULL DEFAULT 0,
                overtime_amount NUMERIC(12,2) NOT NULL DEFAULT 0,
                basic_salary NUMERIC(12,2) NOT NULL DEFAULT 0,
                hra NUMERIC(12,2) NOT NULL DEFAULT 0,
                allowances NUMERIC(12,2) NOT NULL DEFAULT 0,
                gross_salary NUMERIC(12,2) NOT NULL DEFAULT 0,
                deductions NUMERIC(12,2) NOT NULL DEFAULT 0,
                net_salary NUMERIC(12,2) NOT NULL DEFAULT 0,
                payment_status TEXT NOT NULL DEFAULT 'Pending'
                    CHECK (payment_status IN ('Pending','Processed','Paid')),
                payment_date DATE,
                generated_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(employee_id, pay_month, pay_year)
            )
        """)


# ===========================================================================
# 4. FIREBASE AND SESSION AUTHENTICATION
# ===========================================================================

_fb_lock = threading.Lock()
_google_request = google_requests.Request()


def _firebase_env(name: str) -> str:
    return (
        os.getenv(f"FIREBASE_{name}", "").strip()
        or os.getenv(f"VITE_FIREBASE_{name}", "").strip()
    )


def _has_firebase_credentials() -> bool:
    sa_path = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "")
    gac = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")

    return bool(
        (sa_path and Path(sa_path).exists())
        or (gac and Path(gac).exists())
    )


def get_firebase_app():
    with _fb_lock:
        try:
            return firebase_admin.get_app()
        except ValueError:
            sa_path = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "")
            project_id = _firebase_env("PROJECT_ID")

            if sa_path and Path(sa_path).exists():
                from firebase_admin import credentials

                cred = credentials.Certificate(sa_path)

                return firebase_admin.initialize_app(
                    cred,
                    {"projectId": project_id},
                )

            return firebase_admin.initialize_app(
                options={"projectId": project_id}
            )


def _verify_firebase_id_token(token: str) -> tuple[dict, bool]:
    """Verify a Firebase ID token using Admin SDK creds or projectId-only public certs."""
    has_creds = _has_firebase_credentials()

    if has_creds:
        claims = firebase_auth.verify_id_token(
            token,
            app=get_firebase_app(),
            check_revoked=True,
        )
        return claims, True

    project_id = _firebase_env("PROJECT_ID")

    if not project_id:
        raise RuntimeError("FIREBASE_PROJECT_ID not configured")

    claims = google_id_token.verify_firebase_token(
        token,
        _google_request,
        audience=project_id,
    )

    claims["uid"] = claims["sub"]

    return claims, False


def _session_secret() -> bytes:
    raw = (
        os.getenv("SESSION_SECRET")
        or os.getenv("CLOUDINARY_API_SECRET")
        or os.getenv("DATABASE_URL")
        or "cctv-attendance-fallback-secret"
    )

    return hashlib.sha256(raw.encode("utf-8")).digest()


def _sign_local_session(uid: str, email: str) -> str:
    payload = json.dumps({
        "uid": str(uid),
        "email": email,
        "exp": int(time.time()) + SESSION_MAX_AGE,
    }, separators=(",", ":")).encode("utf-8")

    b64 = base64.urlsafe_b64encode(payload).decode("ascii")
    sig = hmac.new(
        _session_secret(),
        b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()

    return f"local.{b64}.{sig}"


def _verify_local_session(cookie: str) -> Optional[dict]:
    if not cookie.startswith("local."):
        return None

    parts = cookie.split(".", 2)
    if len(parts) != 3:
        raise HTTPException(401, "Invalid session")

    _, b64, sig = parts
    expected = hmac.new(
        _session_secret(),
        b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(sig, expected):
        raise HTTPException(401, "Invalid session signature")

    try:
        claims = json.loads(
            base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8")
        )
    except Exception:
        raise HTTPException(401, "Invalid session payload")

    if time.time() > claims.get("exp", 0):
        raise HTTPException(401, "Session expired — please sign in again")

    return claims


def _hash_master_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${digest.hex()}"


def _verify_master_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, rounds, salt_hex, digest_hex = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(rounds),
        )
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _admin_logins_enabled() -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT setting_value FROM cctv_system_settings WHERE setting_key = 'admin_logins_enabled'"
        ).fetchone()
    return True if not row else bool(row["setting_value"])


def _check_admin_uid(uid: str, email: str = ""):
    with get_db() as conn:
        account = conn.execute(
            "SELECT active, role FROM cctv_admin WHERE uid = %s",
            (uid,),
        ).fetchone()
    if account and not account["active"]:
        raise HTTPException(403, "This administrator login has been disabled")
    if account and account["role"] == "master":
        return

    admin_uids = [
        item.strip()
        for item in os.getenv("ADMIN_UIDS", "").split(",")
        if item.strip()
    ]

    if admin_uids:
        if uid not in admin_uids:
            raise HTTPException(403, "Administrator access required")
        if not _admin_logins_enabled():
            raise HTTPException(403, "Administrator logins are currently disabled")
        return

    if account:
        if account["role"] != "master" and not _admin_logins_enabled():
            raise HTTPException(403, "Administrator logins are currently disabled")
        return

    with get_db() as conn:
        rows = conn.execute("SELECT uid FROM cctv_admin").fetchall()

        if not rows:
            conn.execute(
                "INSERT INTO cctv_admin (uid, email) VALUES (%s, %s) ON CONFLICT (uid) DO NOTHING",
                (uid, email),
            )
            return

        raise HTTPException(403, "Administrator access required")


def is_master_user(user: dict) -> bool:
    with get_db() as conn:
        account = conn.execute(
            "SELECT role, active FROM cctv_admin WHERE uid = %s",
            (user["uid"],),
        ).fetchone()
    return bool(account and account["role"] == "master" and account["active"])


def verify_session_cookie(cookie: Optional[str]) -> dict:
    if not cookie:
        raise HTTPException(401, "Please sign in")

    claims = _verify_local_session(cookie)

    if claims is None:
        try:
            claims = firebase_auth.verify_session_cookie(
                cookie,
                check_revoked=True,
                app=get_firebase_app(),
            )
        except Exception:
            raise HTTPException(
                401,
                "Session expired — please sign in again",
            )

    _check_admin_uid(claims["uid"], claims.get("email", ""))
    return claims


def admin_user(request: Request) -> dict:
    """FastAPI dependency — verifies the Firebase session cookie."""
    return verify_session_cookie(request.cookies.get("session"))


def master_user(user: dict = Depends(admin_user)) -> dict:
    if not is_master_user(user):
        raise HTTPException(403, "Master administrator access required")
    return user


# ===========================================================================
# 5. FACE RECOGNITION HELPERS
# ===========================================================================

def load_cascade():
    if not Path(CASCADE_PATH).exists():
        raise HTTPException(
            503,
            "Haar cascade file not found on server",
        )

    cascade = cv2.CascadeClassifier(CASCADE_PATH)

    if cascade.empty():
        raise HTTPException(
            503,
            "Failed to load Haar cascade",
        )

    return cascade


def detect_faces(frame: np.ndarray, cascade):
    """Detect faces in CCTV frames and return rectangles plus LBPH-ready crops."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.equalizeHist(gray)

    rects = cascade.detectMultiScale(
        gray,
        scaleFactor=1.1,
        minNeighbors=4,
        flags=cv2.CASCADE_SCALE_IMAGE,
        minSize=(40, 40),
    )

    detections = []
    for (x, y, w, h) in rects:
        face = gray[y:y + h, x:x + w]
        if face.size:
            detections.append((
                (int(x), int(y), int(w), int(h)),
                cv2.resize(face, (200, 200)),
            ))

    return detections


def extract_faces(frame: np.ndarray, cascade) -> list[np.ndarray]:
    """Compatibility helper used by employee photo registration."""
    return [crop for _, crop in detect_faces(frame, cascade)]


def decode_image(raw: bytes) -> Optional[np.ndarray]:
    buffer = np.frombuffer(raw, np.uint8)
    return cv2.imdecode(buffer, cv2.IMREAD_COLOR)


# ===========================================================================
# 6. ATTENDANCE EVENT RECORDING
# ===========================================================================

def _publish_attendance_refresh():
    url = os.environ.get("REDIS_URL", "")

    if not url:
        return

    def _send():
        try:
            redis_client = Redis.from_url(
                url,
                socket_connect_timeout=1,
                socket_timeout=1,
                decode_responses=True,
            )

            redis_client.publish(CHANNEL, "refresh")
            redis_client.close()

        except Exception:
            pass

    threading.Thread(
        target=_send,
        daemon=True,
    ).start()


def _record_attendance(
    employee_id: str,
    crop: np.ndarray,
    direction: str,
):
    """Save attendance and upload the face capture."""
    try:
        with get_db() as conn:
            row = conn.execute(
                """
                INSERT INTO cctv_event
                    (employee_id, day, direction, image_url)
                VALUES (
                    %s,
                    (NOW() AT TIME ZONE %s)::DATE,
                    %s,
                    ''
                )
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (employee_id, TZ, direction),
            ).fetchone()

            if not row:
                return

            success, buffer = cv2.imencode(".jpg", crop)

            if not success:
                raise RuntimeError("Could not encode attendance capture")

            image_url, public_id = _upload_image(
                buffer.tobytes(),
                "cctv-attendance",
                "captures",
                f"event_{row['id']}",
            )

            if not image_url:
                image_url = f"/api/events/{row['id']}/snapshot"

            conn.execute(
                """
                UPDATE cctv_event
                SET image_url = %s, public_id = %s
                WHERE id = %s
                """,
                (image_url, public_id, row["id"]),
            )

        _publish_attendance_refresh()

    except Exception as exc:
        print(f"[RECORD ERROR] {exc}")


# ===========================================================================
# 7. CAMERA WORKER — TAPO C500 RTSP + FACE RECOGNITION
# ===========================================================================

def _camera_capture_loop():
    global _camera_status

    cap = None

    try:
        run_migrations()

        with get_db() as conn:
            employees = conn.execute(
                """
                SELECT id, name, samples
                FROM cctv_employee
                WHERE status = 'Active'
                ORDER BY id
                """
            ).fetchall()

        if not employees:
            _camera_status = "No active employees enrolled"
            return

        images = []
        labels = []

        for index, employee in enumerate(employees):
            for sample in employee["samples"] or []:
                image = cv2.imdecode(
                    np.frombuffer(bytes(sample), np.uint8),
                    cv2.IMREAD_GRAYSCALE,
                )

                if image is not None:
                    images.append(image)
                    labels.append(index)

        if not images:
            _camera_status = "No valid face samples found"
            return

        if not hasattr(cv2, "face"):
            _camera_status = "OpenCV face module unavailable"
            return

        model = cv2.face.LBPHFaceRecognizer_create()
        model.train(
            images,
            np.array(labels, dtype=np.int32),
        )

        cascade = load_cascade()

        rtsp_url = os.getenv("TAPO_RTSP_URL", "")

        if not rtsp_url:
            _camera_status = "TAPO_RTSP_URL not configured"
            return

        print("[CAMERA] Connecting to Tapo C500 RTSP stream...")

        cap = cv2.VideoCapture(
            rtsp_url,
            cv2.CAP_FFMPEG,
            [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000,
            ],
        )

        if not cap.isOpened():
            _camera_status = "Cannot connect to RTSP stream"
            print("[CAMERA] RTSP connection failed")
            return

        streak: dict[int, int] = {}
        recorded: set[int] = set()
        current_day: Optional[date] = None

        direction = os.getenv("CAMERA_DIRECTION", "in")

        while not _camera_stop.is_set():

            ok, frame = cap.read()

            if not ok or frame is None:
                _camera_status = "Camera disconnected — retrying…"
                _clear_camera_frame()

                if cap is not None:
                    cap.release()

                if _camera_stop.wait(3):
                    break

                cap = cv2.VideoCapture(
                    rtsp_url,
                    cv2.CAP_FFMPEG,
                )

                if not cap.isOpened():
                    print("[CAMERA] Reconnection attempt failed")
                    continue

                continue

            _camera_status = "Live"

            # Draw detection overlays before publishing the frame to the dashboard.
            display_frame = frame.copy()

            today = datetime.now(
                ZoneInfo(TZ)
            ).date()

            if today != current_day:
                recorded.clear()
                streak.clear()
                current_day = today

            seen: dict[int, np.ndarray] = {}
            detected_count = 0

            for (x, y, w, h), crop in detect_faces(frame, cascade):
                detected_count += 1
                box_color = (0, 165, 255)
                box_label = "Face detected - Unknown"

                try:
                    label, distance = model.predict(crop)

                    if distance <= FACE_THRESHOLD and 0 <= label < len(employees):
                        seen[label] = crop
                        employee_name = str(employees[label]["name"])
                        box_color = (0, 200, 0)
                        box_label = f"{employee_name} ({distance:.1f})"
                    else:
                        box_label = f"Unknown ({distance:.1f})"

                except Exception as exc:
                    print(f"[FACE RECOGNITION] {exc}")

                cv2.rectangle(
                    display_frame,
                    (x, y),
                    (x + w, y + h),
                    box_color,
                    2,
                )
                cv2.putText(
                    display_frame,
                    box_label,
                    (x, max(25, y - 10)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.65,
                    box_color,
                    2,
                    cv2.LINE_AA,
                )

            cv2.putText(
                display_frame,
                f"Faces detected: {detected_count}",
                (15, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                (255, 255, 0),
                2,
                cv2.LINE_AA,
            )
            _publish_camera_frame(display_frame)

            # Increase the recognition streak for visible employees.
            streak = {
                label: streak.get(label, 0) + 1
                for label in seen
            }

            for label, count in list(streak.items()):

                if count >= 5 and label not in recorded:
                    employee_id = employees[label]["id"]

                    _record_attendance(
                        employee_id,
                        seen[label],
                        direction,
                    )

                    recorded.add(label)

    except Exception as exc:
        _camera_status = (
            f"Camera error: {type(exc).__name__}: {exc}"
        )
        print(f"[CAMERA ERROR] {_camera_status}")

    finally:
        if cap is not None:
            cap.release()

        _clear_camera_frame()

        if _camera_stop.is_set():
            _camera_status = "Stopped"

        print(f"[CAMERA] Worker ended: {_camera_status}")
        # ===========================================================================
# 8. FASTAPI APP SETUP
# ===========================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await run_in_threadpool(run_migrations)
    except Exception as exc:
        print(f"[STARTUP] DB migration warning: {exc}")

    yield

    _camera_stop.set()

    if _camera_worker and _camera_worker.is_alive():
        await run_in_threadpool(
            _camera_worker.join,
            10,
        )


app = FastAPI(
    title="CCTV Attendance System",
    version="2.1.0",
    lifespan=lifespan,
)

# CORS — allow the React frontend origin(s) and Vercel preview deployments
app.add_middleware(
    CORSMiddleware,
    allow_origins=APP_ORIGINS,
    allow_origin_regex=r"^https://[a-zA-Z0-9-]+\.vercel\.app$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ===========================================================================
# 9. AUTHENTICATION ENDPOINTS
# ===========================================================================

class LoginPayload(BaseModel):
    token: str


class EmailAuthPayload(BaseModel):
    email: str
    password: str


class AdminCreatePayload(BaseModel):
    full_name: str
    company_name: str
    email: str
    phone_number: str
    employee_count: Optional[int] = None
    password: str


class AdminStatusPayload(BaseModel):
    active: bool


class AdminLoginSettingPayload(BaseModel):
    enabled: bool


class MasterProfilePayload(BaseModel):
    full_name: str
    company_name: str = ""
    phone_number: str = ""
    email: str
    new_password: Optional[str] = None


class AdminProfilePayload(BaseModel):
    full_name: str
    company_name: str = ""
    phone_number: str = ""
    current_password: Optional[str] = None
    new_password: Optional[str] = None


_FIREBASE_ERROR_MESSAGES = {
    "EMAIL_NOT_FOUND": "Invalid email or password",
    "INVALID_PASSWORD": "Invalid email or password",
    "INVALID_LOGIN_CREDENTIALS": "Invalid email or password",
    "USER_DISABLED": "This account has been disabled",
    "EMAIL_EXISTS": "An account with this email already exists",
    "INVALID_EMAIL": "Please enter a valid email address",
    "WEAK_PASSWORD": "Password must be at least 6 characters",
    "OPERATION_NOT_ALLOWED": "Email/password sign-in is disabled in Firebase",
    "TOO_MANY_ATTEMPTS_TRY_LATER": "Too many attempts — please try again later",
}


def _firebase_identity_auth(operation: str, email: str, password: str) -> str:
    """Authenticate or register via Firebase Identity Toolkit using backend FIREBASE_API_KEY."""
    api_key = _firebase_env("API_KEY")
    if not api_key:
        raise HTTPException(503, "FIREBASE_API_KEY is not configured on backend")

    try:
        resp = requests.post(
            f"https://identitytoolkit.googleapis.com/v1/accounts:{operation}?key={api_key}",
            json={"email": email.strip(), "password": password, "returnSecureToken": True},
            timeout=15,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, f"Unable to reach Firebase Auth: {exc}")

    data = resp.json()
    if resp.status_code != 200:
        code = (data.get("error", {}).get("message") or "").split(":")[0].strip()
        friendly = _FIREBASE_ERROR_MESSAGES.get(code, code or "Firebase authentication failed")
        status = 429 if code == "TOO_MANY_ATTEMPTS_TRY_LATER" else 401 if operation == "signInWithPassword" else 400
        raise HTTPException(status, friendly)

    id_token = data.get("idToken")
    if not id_token:
        raise HTTPException(502, "Firebase Auth did not return an ID token")
    return id_token


def _update_firebase_password(email: str, current_password: str, new_password: str):
    api_key = _firebase_env("API_KEY")
    if not api_key:
        raise HTTPException(503, "FIREBASE_API_KEY is not configured on backend")

    id_token = _firebase_identity_auth("signInWithPassword", email, current_password)
    try:
        resp = requests.post(
            f"https://identitytoolkit.googleapis.com/v1/accounts:update?key={api_key}",
            json={"idToken": id_token, "password": new_password, "returnSecureToken": True},
            timeout=15,
        )
    except requests.RequestException:
        raise HTTPException(502, "Unable to reach Firebase Auth")

    data = resp.json()
    if resp.status_code != 200:
        code = (data.get("error", {}).get("message") or "").split(":")[0].strip()
        raise HTTPException(400, _FIREBASE_ERROR_MESSAGES.get(code, "Unable to change password"))


def _issue_session_from_token(token: str, request: Request, response: Response) -> dict:
    """Verify Firebase ID token, check admin access, and set the session cookie."""
    try:
        claims, has_creds = _verify_firebase_id_token(token)
    except Exception as exc:
        print(f"[AUTH] verify_id_token failed: {type(exc).__name__}: {exc}")
        raise HTTPException(401, "Firebase sign-in failed — invalid token")

    _check_admin_uid(claims["uid"], claims.get("email", ""))

    # Reject tokens from sign-ins that are more than 5 minutes old
    if time.time() - claims["auth_time"] > 300:
        raise HTTPException(401, "Sign in again to continue")

    if has_creds:
        session_cookie = firebase_auth.create_session_cookie(
            token,
            expires_in=timedelta(seconds=SESSION_MAX_AGE),
            app=get_firebase_app(),
        )
    else:
        # Fallback when FIREBASE_SERVICE_ACCOUNT_PATH is not configured
        session_cookie = _sign_local_session(claims["uid"], claims.get("email", ""))

    response.set_cookie(
        "session",
        session_cookie,
        max_age=SESSION_MAX_AGE,
        **_cookie_attrs(request),
    )

    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
                (claims["uid"], "LOGIN", f"User {claims.get('email', claims['uid'])} signed in"),
            )
    except Exception:
        pass

    return {"ok": True, "uid": claims["uid"], "email": claims.get("email", "")}


@app.get("/api/health")
def health():
    """Health check endpoint for Render / load balancers."""
    return {"status": "ok"}


@app.get("/api/config")
def get_firebase_config():
    """Return public Firebase web config (safe to expose)."""
    return {
        "apiKey":            _firebase_env("API_KEY"),
        "authDomain":        _firebase_env("AUTH_DOMAIN"),
        "projectId":         _firebase_env("PROJECT_ID"),
        "storageBucket":     _firebase_env("STORAGE_BUCKET"),
        "messagingSenderId": _firebase_env("MESSAGING_SENDER_ID"),
        "appId":             _firebase_env("APP_ID"),
    }


@app.post("/api/auth/login")
def auth_login(body: EmailAuthPayload, request: Request, response: Response):
    """Sign in a regular administrator with Firebase credentials."""
    if not _admin_logins_enabled():
        raise HTTPException(403, "Administrator logins are currently disabled")
    id_token = _firebase_identity_auth("signInWithPassword", body.email, body.password)
    return _issue_session_from_token(id_token, request, response)


@app.post("/api/master/login")
def master_login(body: EmailAuthPayload, request: Request, response: Response):
    """Authenticate the master account against its password hash in PostgreSQL."""
    email = body.email.strip().lower()
    with get_db() as conn:
        account = conn.execute(
            """
            SELECT uid, email, password_hash, active
            FROM cctv_admin
            WHERE LOWER(email) = %s AND role = 'master'
            LIMIT 1
            """,
            (email,),
        ).fetchone()

    if (
        not account
        or not account["active"]
        or not account["password_hash"]
        or not _verify_master_password(body.password, account["password_hash"])
    ):
        raise HTTPException(401, "Invalid email or password")

    _check_admin_uid(account["uid"], account["email"])
    with get_db() as conn:
        conn.execute(
            "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
            (account["uid"], "LOGIN", "Master administrator signed in"),
        )
    response.set_cookie(
        "session",
        _sign_local_session(account["uid"], account["email"]),
        max_age=SESSION_MAX_AGE,
        **_cookie_attrs(request),
    )
    return {"ok": True, "uid": account["uid"], "email": account["email"]}


@app.post("/api/auth/register")
def auth_register(body: EmailAuthPayload, request: Request, response: Response):
    """Public self-registration is disabled; admins are invited by the master."""
    raise HTTPException(403, "Admin accounts must be created by the master administrator")


@app.post("/api/session")
def login(body: LoginPayload, request: Request, response: Response):
    """Exchange a Firebase ID token for a server-side session cookie."""
    return _issue_session_from_token(body.token, request, response)


@app.delete("/api/session")
def logout(request: Request, response: Response, user: dict = Depends(admin_user)):
    """Revoke the Firebase session cookie."""
    try:
        firebase_auth.revoke_refresh_tokens(user["uid"], app=get_firebase_app())
    except Exception:
        pass
    attrs = _cookie_attrs(request)
    response.delete_cookie("session", path="/", secure=attrs["secure"], samesite=attrs["samesite"])
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(admin_user)):
    """Return the current authenticated user's profile and role."""
    with get_db() as conn:
        profile = conn.execute(
            "SELECT email, full_name, company_name, phone_number, employee_count, role, active FROM cctv_admin WHERE uid = %s",
            (user["uid"],),
        ).fetchone()
    return {
        "uid": user["uid"],
        "email": profile["email"] if profile else user.get("email", ""),
        "is_master": is_master_user(user),
        **(profile or {}),
    }


@app.get("/api/admins")
def list_admins(_: dict = Depends(master_user)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT uid, email, full_name, company_name, phone_number,
                   employee_count, active, created_at
            FROM cctv_admin WHERE role <> 'master' ORDER BY created_at DESC
            """
        ).fetchall()
    return {"total": len(rows), "admins": rows}


@app.get("/api/master/profile")
def get_master_profile(user: dict = Depends(master_user)):
    with get_db() as conn:
        profile = conn.execute(
            """
            SELECT full_name, company_name, phone_number, email
            FROM cctv_admin WHERE uid = %s AND role = 'master'
            """,
            (user["uid"],),
        ).fetchone()
    if not profile:
        raise HTTPException(404, "Master profile not found")
    return profile


@app.put("/api/master/profile")
def update_master_profile(body: MasterProfilePayload, user: dict = Depends(master_user)):
    email = body.email.strip().lower()
    full_name = body.full_name.strip()
    if not full_name or not email:
        raise HTTPException(422, "Full name and email are required")
    if body.new_password and len(body.new_password) < 6:
        raise HTTPException(422, "Password must be at least 6 characters")

    with get_db() as conn:
        duplicate = conn.execute(
            "SELECT uid FROM cctv_admin WHERE LOWER(email) = %s AND uid <> %s LIMIT 1",
            (email, user["uid"]),
        ).fetchone()
        if duplicate:
            raise HTTPException(409, "That email is already used by another account")

        if body.new_password:
            conn.execute(
                """
                UPDATE cctv_admin
                SET full_name = %s, company_name = %s, phone_number = %s,
                    email = %s, password_hash = %s
                WHERE uid = %s AND role = 'master'
                """,
                (
                    full_name,
                    body.company_name.strip(),
                    body.phone_number.strip(),
                    email,
                    _hash_master_password(body.new_password),
                    user["uid"],
                ),
            )
        else:
            conn.execute(
                """
                UPDATE cctv_admin
                SET full_name = %s, company_name = %s, phone_number = %s, email = %s
                WHERE uid = %s AND role = 'master'
                """,
                (full_name, body.company_name.strip(), body.phone_number.strip(), email, user["uid"]),
            )
        conn.execute(
            "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
            (user["uid"], "UPDATE_PROFILE", "Updated master profile"),
        )
    return {"ok": True, "email": email}


@app.get("/api/master/login-settings")
def get_master_login_settings(_: dict = Depends(master_user)):
    return {"admin_logins_enabled": _admin_logins_enabled()}


@app.put("/api/master/login-settings")
def update_master_login_settings(
    body: AdminLoginSettingPayload,
    user: dict = Depends(master_user),
):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO cctv_system_settings (setting_key, setting_value, updated_at)
            VALUES ('admin_logins_enabled', %s, NOW())
            ON CONFLICT (setting_key) DO UPDATE
            SET setting_value = EXCLUDED.setting_value, updated_at = NOW()
            """,
            (body.enabled,),
        )
        conn.execute(
            "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
            (user["uid"], "ADMIN_LOGINS_ENABLED" if body.enabled else "ADMIN_LOGINS_DISABLED", "Updated global admin login access"),
        )
    return {"admin_logins_enabled": body.enabled}


@app.get("/api/profile")
def get_admin_profile(user: dict = Depends(admin_user)):
    if is_master_user(user):
        raise HTTPException(404, "Use the master profile page")
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO cctv_admin (uid, email)
            VALUES (%s, %s) ON CONFLICT (uid) DO NOTHING
            """,
            (user["uid"], user.get("email", "")),
        )
        profile = conn.execute(
            "SELECT full_name, company_name, phone_number, email FROM cctv_admin WHERE uid = %s AND role = 'admin'",
            (user["uid"],),
        ).fetchone()
    if not profile:
        raise HTTPException(404, "Admin profile not found")
    return profile


@app.put("/api/profile")
def update_admin_profile(body: AdminProfilePayload, user: dict = Depends(admin_user)):
    if is_master_user(user):
        raise HTTPException(403, "Use the master profile page")
    full_name = body.full_name.strip()
    if not full_name:
        raise HTTPException(422, "Full name is required")
    if body.new_password:
        if len(body.new_password) < 6:
            raise HTTPException(422, "Password must be at least 6 characters")
        if not body.current_password:
            raise HTTPException(422, "Enter your current password to change it")
        with get_db() as conn:
            account = conn.execute(
                "SELECT email FROM cctv_admin WHERE uid = %s AND role = 'admin'",
                (user["uid"],),
            ).fetchone()
        if not account:
            raise HTTPException(404, "Admin profile not found")
        _update_firebase_password(account["email"], body.current_password, body.new_password)

    with get_db() as conn:
        conn.execute(
            """
            UPDATE cctv_admin SET full_name = %s, company_name = %s, phone_number = %s
            WHERE uid = %s AND role = 'admin'
            """,
            (full_name, body.company_name.strip(), body.phone_number.strip(), user["uid"]),
        )
        conn.execute(
            "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
            (user["uid"], "UPDATE_PROFILE", "Updated profile settings"),
        )
    return {"ok": True}


@app.get("/api/activity/recent")
def get_recent_activity(
    limit: int = Query(30, ge=1, le=100),
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.action, a.description, a.created_at,
                   COALESCE(NULLIF(ad.full_name, ''), NULLIF(ad.email, ''), a.uid) AS actor
            FROM activity_log a
            LEFT JOIN cctv_admin ad ON ad.uid = a.uid
            ORDER BY a.created_at DESC, a.id DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
    return rows


@app.post("/api/admins", status_code=201)
def create_admin(body: AdminCreatePayload, user: dict = Depends(master_user)):
    full_name = body.full_name.strip()
    company_name = body.company_name.strip()
    email = body.email.strip().lower()
    phone_number = body.phone_number.strip()
    if not all((full_name, company_name, email, phone_number)):
        raise HTTPException(422, "Name, company, email, and phone number are required")
    if body.employee_count is not None and body.employee_count < 0:
        raise HTTPException(422, "Employee count cannot be negative")
    if len(body.password) < 6:
        raise HTTPException(422, "Password must be at least 6 characters")

    token = _firebase_identity_auth("signUp", email, body.password)
    try:
        claims, _ = _verify_firebase_id_token(token)
    except Exception as exc:
        print(f"[ADMIN] Firebase token verification failed: {type(exc).__name__}: {exc}")
        raise HTTPException(502, "Could not verify the new admin account")

    try:
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO cctv_admin
                    (uid, email, full_name, company_name, phone_number, employee_count, active, role)
                VALUES (%s, %s, %s, %s, %s, %s, TRUE, 'admin')
                """,
                (claims["uid"], email, full_name, company_name, phone_number, body.employee_count),
            )
            conn.execute(
                "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
                (user["uid"], "CREATE_ADMIN", f"Created admin account for {email}"),
            )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "An admin account with this email already exists")

    return {"uid": claims["uid"], "email": email, "full_name": full_name, "active": True}


@app.put("/api/admins/{uid}/status")
def update_admin_status(uid: str, body: AdminStatusPayload, user: dict = Depends(master_user)):
    with get_db() as conn:
        row = conn.execute(
            "UPDATE cctv_admin SET active = %s WHERE uid = %s AND role <> 'master' RETURNING uid",
            (body.active, uid),
        ).fetchone()
        if row:
            conn.execute(
                "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
                (user["uid"], "ADMIN_LOGIN_ENABLED" if body.active else "ADMIN_LOGIN_DISABLED", f"Changed login access for admin {uid}"),
            )
    if not row:
        raise HTTPException(404, "Admin account not found")
    return {"uid": uid, "active": body.active}


# ===========================================================================
# 10. EMPLOYEE ENDPOINTS
# ===========================================================================

@app.get("/api/employees")
def list_employees(
    q: str = Query("", description="Search by name or ID"),
    status: str = Query("Active"),
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, name, department, designation, phone, email,
                   joining_date, status, photo_url, created_at
            FROM cctv_employee
            WHERE (%s = '' OR name ILIKE %s OR id ILIKE %s)
              AND (%s = 'all' OR status = %s)
            ORDER BY name
            """,
            (
                q,
                f"%{q}%",
                f"%{q}%",
                status.lower(),
                status,
            ),
        ).fetchall()

    return rows


@app.get("/api/employees/{employee_id}")
def get_employee(
    employee_id: str = PathParam(...),
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM cctv_employee WHERE id = %s",
            (employee_id,),
        ).fetchone()

    if not row:
        raise HTTPException(404, "Employee not found")

    return row


@app.get("/api/employees/{employee_id}/photo")
def get_employee_photo(
    employee_id: str = PathParam(...),
    _: dict = Depends(admin_user),
):
    emp_dir = (UPLOAD_DIR / "employees").resolve()

    local_file = (
        emp_dir
        / f"{_safe_filename_stem(employee_id)}.jpg"
    ).resolve()

    if local_file.parent == emp_dir and local_file.is_file():
        return FileResponse(
            local_file,
            media_type="image/jpeg",
        )

    with get_db() as conn:
        row = conn.execute(
            """
            SELECT samples
            FROM cctv_employee
            WHERE id = %s
            """,
            (employee_id,),
        ).fetchone()

    if row and row["samples"]:
        return Response(
            content=bytes(row["samples"][0]),
            media_type="image/png",
        )

    raise HTTPException(404, "Employee photo not found")


@app.post("/api/employees", status_code=201)
def enroll_employee(
    id: str = Form(..., min_length=1, max_length=80),
    name: str = Form(..., min_length=1, max_length=160),
    department: str = Form(""),
    designation: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    joining_date: str = Form(""),
    photos: list[UploadFile] = File(...),
    user: dict = Depends(admin_user),
):
    if not 3 <= len(photos) <= 10:
        raise HTTPException(
            422,
            "Choose between 3 and 10 face photos",
        )

    cascade = load_cascade()

    samples: list[bytes] = []
    first_raw: Optional[bytes] = None

    for index, photo in enumerate(photos):
        raw = photo.file.read(5_000_001)

        if not raw or len(raw) > 5_000_000:
            raise HTTPException(
                422,
                "Each photo must be under 5 MB",
            )

        frame = decode_image(raw)

        if frame is None:
            raise HTTPException(
                422,
                f"Photo {index + 1} could not be decoded",
            )

        crops = extract_faces(frame, cascade)

        if len(crops) != 1:
            raise HTTPException(
                422,
                f"Photo {index + 1} must show exactly one clear face",
            )

        if index == 0:
            first_raw = raw

        success, buffer = cv2.imencode(
            ".png",
            crops[0],
        )

        if not success:
            raise HTTPException(
                422,
                f"Could not process photo {index + 1}",
            )

        samples.append(buffer.tobytes())

    photo_url, _ = _upload_image(
        first_raw or b"",
        "cctv-employees",
        "employees",
        id,
    )

    if not photo_url:
        photo_url = f"/api/employees/{id}/photo"

    jd = None

    if joining_date:
        try:
            jd = datetime.strptime(
                joining_date,
                "%Y-%m-%d",
            ).date()
        except ValueError:
            raise HTTPException(
                422,
                "joining_date must be YYYY-MM-DD",
            )

    with get_db() as conn:
        result = conn.execute(
            """
            INSERT INTO cctv_employee (
                id, name, department, designation, phone,
                email, joining_date, photo_url, samples
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                department = EXCLUDED.department,
                designation = EXCLUDED.designation,
                phone = EXCLUDED.phone,
                email = EXCLUDED.email,
                joining_date = EXCLUDED.joining_date,
                photo_url = EXCLUDED.photo_url,
                samples = EXCLUDED.samples
            WHERE cardinality(cctv_employee.samples) = 0
            RETURNING id
            """,
            (
                id,
                name,
                department,
                designation,
                phone,
                email,
                jd,
                photo_url,
                samples,
            ),
        ).fetchone()

    if not result:
        raise HTTPException(
            409,
            "Employee ID already exists",
        )

    try:
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO activity_log
                    (uid, action, description)
                VALUES (%s, %s, %s)
                """,
                (
                    user["uid"],
                    "ENROLL_EMPLOYEE",
                    f"Enrolled employee {id} ({name})",
                ),
            )
    except Exception:
        pass

    return {
        "ok": True,
        "id": id,
    }


@app.post("/api/employees/import")
def import_employees_excel(
    file: UploadFile = File(...),
    user: dict = Depends(admin_user),
):
    from openpyxl import load_workbook

    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(400, "Upload an .xlsx Excel workbook")
    raw = file.file.read(10 * 1024 * 1024 + 1)
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise HTTPException(413, "Excel workbook must be under 10 MB")

    try:
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        sheet = workbook.active
        headers = [
            re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
            for value in next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
        ]
    except Exception:
        raise HTTPException(400, "Could not read the Excel workbook")

    aliases = {
        "employee_id": "id",
        "employeeid": "id",
        "staff_id": "id",
        "full_name": "name",
        "employee_name": "name",
        "phone_number": "phone",
        "mobile": "phone",
        "joiningdate": "joining_date",
        "date_of_joining": "joining_date",
    }
    headers = [aliases.get(header, header) for header in headers]
    column = {name: index for index, name in enumerate(headers) if name}
    required = {"id", "name"}
    if not required.issubset(column):
        raise HTTPException(422, "Excel must include ID and Name columns")

    def cell_text(values, name):
        index = column.get(name)
        if index is None or index >= len(values) or values[index] is None:
            return ""
        value = values[index]
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip()

    parsed_rows = []
    row_errors = []
    for row_number, values in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
        if not values or not any(value not in (None, "") for value in values):
            continue
        employee_id = cell_text(values, "id")
        name = cell_text(values, "name")
        if not employee_id or not name:
            row_errors.append(f"Row {row_number}: ID and Name are required")
            continue
        if len(employee_id) > 80 or len(name) > 160:
            row_errors.append(f"Row {row_number}: ID or Name is too long")
            continue

        joining_date = None
        raw_joining_date = cell_text(values, "joining_date")
        if raw_joining_date:
            original = values[column["joining_date"]]
            try:
                if isinstance(original, (datetime, date)):
                    joining_date = original.date() if isinstance(original, datetime) else original
                else:
                    for date_format in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
                        try:
                            joining_date = datetime.strptime(raw_joining_date, date_format).date()
                            break
                        except ValueError:
                            pass
                    if joining_date is None:
                        raise ValueError
            except ValueError:
                row_errors.append(f"Row {row_number}: invalid Joining Date")
                continue

        parsed_rows.append((
            employee_id,
            name,
            cell_text(values, "department"),
            cell_text(values, "designation"),
            cell_text(values, "phone"),
            cell_text(values, "email"),
            joining_date,
        ))
        if len(parsed_rows) > 5000:
            raise HTTPException(422, "A workbook may contain at most 5,000 employees")

    imported = 0
    duplicates = 0
    with get_db() as conn:
        for employee in parsed_rows:
            result = conn.execute(
                """
                INSERT INTO cctv_employee
                    (id, name, department, designation, phone, email, joining_date)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO NOTHING
                RETURNING id
                """,
                employee,
            ).fetchone()
            if result:
                imported += 1
            else:
                duplicates += 1
        if imported:
            conn.execute(
                "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
                (user["uid"], "IMPORT_EMPLOYEES", f"Imported {imported} employees from Excel"),
            )

    workbook.close()
    return {
        "ok": True,
        "imported": imported,
        "duplicates": duplicates,
        "skipped": duplicates + len(row_errors),
        "errors": row_errors[:50],
        "face_photos_required": imported > 0,
    }


@app.put("/api/employees/{employee_id}/status")
def update_employee_status(
    employee_id: str = PathParam(...),
    status: str = Form(...),
    user: dict = Depends(admin_user),
):
    if status not in ("Active", "Inactive"):
        raise HTTPException(
            422,
            "status must be 'Active' or 'Inactive'",
        )

    with get_db() as conn:
        result = conn.execute(
            """
            UPDATE cctv_employee
            SET status = %s
            WHERE id = %s
            RETURNING id
            """,
            (status, employee_id),
        ).fetchone()
        if result:
            conn.execute(
                "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
                (user["uid"], "EMPLOYEE_STATUS", f"Set employee {employee_id} to {status}"),
            )

    if not result:
        raise HTTPException(404, "Employee not found")

    return {"ok": True}


@app.delete("/api/employees/{employee_id}")
def delete_employee(
    employee_id: str = PathParam(...),
    user: dict = Depends(admin_user),
):
    with get_db() as conn:
        result = conn.execute(
            """
            DELETE FROM cctv_employee
            WHERE id = %s
            RETURNING id
            """,
            (employee_id,),
        ).fetchone()
        if result:
            conn.execute(
                "INSERT INTO activity_log (uid, action, description) VALUES (%s, %s, %s)",
                (user["uid"], "DELETE_EMPLOYEE", f"Deleted employee {employee_id}"),
            )

    if not result:
        raise HTTPException(404, "Employee not found")

    return {"ok": True}


# ===========================================================================
# 11. CAMERA CONTROL AND LIVE VIDEO STREAMING
# ===========================================================================

@app.get("/api/camera/status")
def camera_status(_: dict = Depends(admin_user)):
    return {
        "status": _camera_status,
    }


@app.post("/api/camera/{action}")
def camera_control(
    action: str = PathParam(...),
    _: dict = Depends(admin_user),
):
    global _camera_worker, _camera_status

    required_env = [
        "DATABASE_URL",
        "TAPO_RTSP_URL",
    ]

    with _camera_lock:

        if action == "stop":
            _camera_stop.set()
            _camera_status = "Stopping…"

            return {
                "status": _camera_status,
            }

        elif action == "start":

            missing = [
                key
                for key in required_env
                if not os.getenv(key)
            ]

            if missing:
                raise HTTPException(
                    503,
                    f"Missing environment variables: {', '.join(missing)}",
                )

            if os.getenv("CAMERA_DIRECTION") not in ("in", "out"):
                raise HTTPException(
                    422,
                    "Set CAMERA_DIRECTION to 'in' or 'out' in .env",
                )

            if _camera_worker and _camera_worker.is_alive():
                return {
                    "status": _camera_status,
                    "message": "Camera already running",
                }

            _camera_stop.clear()
            _clear_camera_frame()

            _camera_status = "Connecting…"

            _camera_worker = threading.Thread(
                target=_camera_capture_loop,
                daemon=True,
                name="TapoC500CameraWorker",
            )

            _camera_worker.start()

        else:
            raise HTTPException(
                404,
                f"Unknown action '{action}'. Use 'start' or 'stop'",
            )

    return {
        "status": _camera_status,
    }


def _mjpeg_frame_generator():
    """
    Send the newest JPEG frame to the browser.

    Each frame is sent as one part of an MJPEG stream.
    The generator ends when the camera stops or cannot connect.
    """

    last_sequence = -1

    terminal_statuses = {
        "Stopped",
        "Cannot connect to RTSP stream",
        "No active employees enrolled",
        "No valid face samples found",
        "TAPO_RTSP_URL not configured",
        "OpenCV face module unavailable",
    }

    while True:

        with _frame_lock:
            frame = _latest_jpeg
            sequence = _frame_sequence

        if frame is None:

            if (
                _camera_stop.is_set()
                or _camera_status in terminal_statuses
                or _camera_status.startswith("Camera error:")
            ):
                break

            time.sleep(0.1)
            continue

        if sequence == last_sequence:
            time.sleep(0.03)
            continue

        last_sequence = sequence

        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n"
            b"Content-Length: "
            + str(len(frame)).encode("ascii")
            + b"\r\n"
            b"\r\n"
            + frame
            + b"\r\n"
        )

        time.sleep(0.04)


@app.get("/api/camera/stream")
def camera_stream(_: dict = Depends(admin_user)):
    """
    Authenticated live CCTV stream for the React dashboard.

    Open in a browser after signing in:
    /api/camera/stream
    """

    return StreamingResponse(
        _mjpeg_frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    # ===========================================================================
# 12. ATTENDANCE HELPERS AND ENDPOINTS
# ===========================================================================

def _parse_day_param(day_str: str) -> date:
    if not day_str:
        return datetime.now(ZoneInfo(TZ)).date()

    try:
        return date.fromisoformat(day_str)
    except ValueError:
        raise HTTPException(
            422,
            "Invalid date format; expected YYYY-MM-DD",
        )

def _parse_office_start_time() -> dt_time:
    try:
        parts = OFFICE_START.split(":")
        return dt_time(
            int(parts[0]),
            int(parts[1]),
        )
    except (ValueError, IndexError):
        return dt_time(9, 30)

class ManualAttendancePayload(BaseModel):
    employee_id: str
    day: str
    direction: Literal["in", "out"]
    time: Optional[str] = None

@app.get("/api/attendance/daily")
def daily_attendance(
    day: str = Query(""),
    q: str = Query(""),
    status: str = Query("all"),
    _: dict = Depends(admin_user),
):
    target_day = _parse_day_param(day)
    tz = ZoneInfo(TZ)
    cutoff = _parse_office_start_time()

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                e.id, e.name, e.department, e.designation,
                e.status AS employee_status, e.photo_url,
                ev_in.id AS check_in_event_id,
                ev_in.occurred_at AS check_in_at,
                ev_in.image_url AS check_in_image_url,
                ev_out.id AS check_out_event_id,
                ev_out.occurred_at AS check_out_at,
                ev_out.image_url AS check_out_image_url
            FROM cctv_employee e
            LEFT JOIN cctv_event ev_in
                ON ev_in.employee_id = e.id
                AND ev_in.day = %s
                AND ev_in.direction = 'in'
            LEFT JOIN cctv_event ev_out
                ON ev_out.employee_id = e.id
                AND ev_out.day = %s
                AND ev_out.direction = 'out'
            WHERE e.status = 'Active'
               OR ev_in.id IS NOT NULL
               OR ev_out.id IS NOT NULL
            ORDER BY e.name, e.id
            """,
            (target_day, target_day),
        ).fetchall()

    all_records = []

    total_active = 0
    present_active = 0
    inside_count = 0
    checked_out_count = 0
    late_count = 0
    total_hours_sum = 0.0

    for row in rows:

        cin = (
            row["check_in_at"].astimezone(tz)
            if row["check_in_at"]
            else None
        )

        cout = (
            row["check_out_at"].astimezone(tz)
            if row["check_out_at"]
            else None
        )

        if cin and cout:
            att_status = "Checked Out"
            hours = round(
                max(
                    0.0,
                    (cout - cin).total_seconds() / 3600.0,
                ),
                2,
            )

        elif cin:
            att_status = "Inside"
            hours = None

        elif cout:
            att_status = "Checked Out"
            hours = None

        else:
            att_status = "Absent"
            hours = None

        is_late = bool(
            cin and cin.time() > cutoff
        )

        if row["employee_status"] == "Active":
            total_active += 1

            if att_status != "Absent":
                present_active += 1

        if att_status == "Inside":
            inside_count += 1

        elif att_status == "Checked Out":
            checked_out_count += 1

        if is_late:
            late_count += 1

        if hours is not None:
            total_hours_sum += hours

        all_records.append({
            "employee_id": row["id"],
            "name": row["name"],
            "department": row["department"] or "",
            "designation": row["designation"] or "",
            "employee_status": row["employee_status"] or "Active",
            "photo_url": row["photo_url"] or "",
            "attendance_status": att_status,
            "is_late": is_late,
            "check_in_event_id": row["check_in_event_id"],
            "check_in_at": cin.isoformat() if cin else None,
            "check_in_source": (
                "CCTV"
                if row["check_in_image_url"]
                else ("Manual" if cin else None)
            ),
            "check_in_has_photo": bool(row["check_in_image_url"]),
            "check_out_event_id": row["check_out_event_id"],
            "check_out_at": cout.isoformat() if cout else None,
            "check_out_source": (
                "CCTV"
                if row["check_out_image_url"]
                else ("Manual" if cout else None)
            ),
            "check_out_has_photo": bool(row["check_out_image_url"]),
            "working_hours": hours,
        })

    q_lower = q.strip().lower()
    status_norm = status.strip().lower()

    filtered = []

    for record in all_records:

        if q_lower and not any(
            q_lower in (record[field] or "").lower()
            for field in (
                "employee_id",
                "name",
                "department",
                "designation",
            )
        ):
            continue

        if (
            status_norm == "present"
            and record["attendance_status"] == "Absent"
        ):
            continue

        if (
            status_norm == "absent"
            and record["attendance_status"] != "Absent"
        ):
            continue

        if (
            status_norm == "inside"
            and record["attendance_status"] != "Inside"
        ):
            continue

        if (
            status_norm == "checked_out"
            and record["attendance_status"] != "Checked Out"
        ):
            continue

        if status_norm == "late" and not record["is_late"]:
            continue

        filtered.append(record)

    absent_active = max(
        0,
        total_active - present_active,
    )

    rate = (
        round(
            present_active / total_active * 100.0,
            1,
        )
        if total_active
        else 0.0
    )

    return {
        "overview": {
            "date": target_day.isoformat(),
            "timezone": TZ,
            "office_start": cutoff.strftime("%H:%M"),
            "total_employees": total_active,
            "present": present_active,
            "absent": absent_active,
            "inside": inside_count,
            "checked_out": checked_out_count,
            "late": late_count,
            "attendance_rate": rate,
            "total_hours": round(total_hours_sum, 2),
        },
        "records": filtered,
    }

@app.post("/api/attendance/manual")
def upsert_manual_attendance(
    body: ManualAttendancePayload,
    user: dict = Depends(admin_user),
):
    target_day = _parse_day_param(body.day)
    tz = ZoneInfo(TZ)

    if body.time:
        parsed_time = None

        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                parsed_time = datetime.strptime(
                    body.time.strip(),
                    fmt,
                ).time()
                break
            except ValueError:
                continue

        if parsed_time is None:
            raise HTTPException(
                422,
                "time must be HH:MM or HH:MM:SS",
            )

    else:
        parsed_time = datetime.now(
            tz
        ).time().replace(microsecond=0)

    occurred_at = datetime.combine(
        target_day,
        parsed_time,
        tzinfo=tz,
    )

    with get_db() as conn:

        emp = conn.execute(
            """
            SELECT id, name
            FROM cctv_employee
            WHERE id = %s
            """,
            (body.employee_id,),
        ).fetchone()

        if not emp:
            raise HTTPException(404, "Employee not found")

        row = conn.execute(
            """
            INSERT INTO cctv_event (
                employee_id, day, direction,
                occurred_at, image_url, public_id
            )
            VALUES (%s, %s, %s, %s, '', '')
            ON CONFLICT (employee_id, day, direction)
            DO UPDATE SET occurred_at = EXCLUDED.occurred_at
            RETURNING id, occurred_at
            """,
            (
                body.employee_id,
                target_day,
                body.direction,
                occurred_at,
            ),
        ).fetchone()

        conn.execute(
            """
            INSERT INTO activity_log
                (uid, action, description)
            VALUES (%s, %s, %s)
            """,
            (
                user["uid"],
                "MANUAL_ATTENDANCE",
                (
                    f"Marked {body.direction} for "
                    f"{body.employee_id} on "
                    f"{target_day.isoformat()} at "
                    f"{parsed_time.strftime('%H:%M:%S')}"
                ),
            ),
        )

    _publish_attendance_refresh()

    return {
        "ok": True,
        "id": row["id"],
        "occurred_at": row["occurred_at"].astimezone(tz).isoformat(),
    }

@app.delete("/api/attendance/manual")
def delete_manual_attendance(
    employee_id: str = Query(...),
    day: str = Query(...),
    direction: str = Query(""),
    user: dict = Depends(admin_user),
):
    target_day = _parse_day_param(day)

    if direction not in ("", "in", "out"):
        raise HTTPException(
            422,
            "direction must be 'in', 'out', or empty",
        )

    with get_db() as conn:

        if direction:
            cur = conn.execute(
                """
                DELETE FROM cctv_event
                WHERE employee_id = %s
                  AND day = %s
                  AND direction = %s
                """,
                (employee_id, target_day, direction),
            )
        else:
            cur = conn.execute(
                """
                DELETE FROM cctv_event
                WHERE employee_id = %s
                  AND day = %s
                """,
                (employee_id, target_day),
            )

        if cur.rowcount == 0:
            raise HTTPException(
                404,
                "No matching attendance record found",
            )

        conn.execute(
            """
            INSERT INTO activity_log
                (uid, action, description)
            VALUES (%s, %s, %s)
            """,
            (
                user["uid"],
                "DELETE_ATTENDANCE",
                (
                    f"Cleared {direction or 'all'} attendance "
                    f"for {employee_id} on {target_day.isoformat()}"
                ),
            ),
        )

    _publish_attendance_refresh()

    return {
        "ok": True,
        "deleted": cur.rowcount,
    }

@app.get("/api/attendance")
def list_attendance(
    start_date: str = Query(str(date.today())),
    end_date: str = Query(str(date.today())),
    employee_id: str = Query(""),
    direction: str = Query(""),
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                e.id,
                p.name,
                e.employee_id,
                e.occurred_at,
                e.day,
                e.direction,
                e.image_url
            FROM cctv_event e
            JOIN cctv_employee p ON p.id = e.employee_id
            WHERE e.day BETWEEN %s AND %s
              AND (%s = '' OR e.employee_id = %s)
              AND (%s = '' OR e.direction = %s)
            ORDER BY e.occurred_at DESC
            LIMIT 500
            """,
            (
                start_date,
                end_date,
                employee_id,
                employee_id,
                direction,
                direction,
            ),
        ).fetchall()

    return rows

# ===========================================================================
# 13. DASHBOARD AND SNAPSHOT ENDPOINTS
# ===========================================================================

@app.get("/api/dashboard")
def dashboard(_: dict = Depends(admin_user)):
    with get_db() as conn:

        events = conn.execute(
            """
            SELECT
                e.id,
                p.name,
                e.employee_id,
                e.occurred_at,
                e.direction,
                e.image_url
            FROM cctv_event e
            JOIN cctv_employee p ON p.id = e.employee_id
            ORDER BY e.id DESC
            LIMIT 200
            """
        ).fetchall()

        employees = conn.execute(
            """
            SELECT id, name, status
            FROM cctv_employee
            ORDER BY name
            """
        ).fetchall()

        today = datetime.now(
            ZoneInfo(TZ)
        ).date().isoformat()

        present_today = conn.execute(
            """
            SELECT COUNT(DISTINCT employee_id) AS cnt
            FROM cctv_event
            WHERE day = %s AND direction = 'in'
            """,
            (today,),
        ).fetchone()

        total_active = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM cctv_employee
            WHERE status = 'Active'
            """
        ).fetchone()

    return {
        "employees": employees,
        "events": events,
        "camera": _camera_status,
        "stats": {
            "present_today": (
                present_today["cnt"]
                if present_today else 0
            ),
            "total_active": (
                total_active["cnt"]
                if total_active else 0
            ),
            "today": today,
        },
    }

@app.get("/api/events/{event_id}/snapshot")
def snapshot(
    event_id: int = PathParam(...),
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT public_id
            FROM cctv_event
            WHERE id = %s
            """,
            (event_id,),
        ).fetchone()

    if not row or not row["public_id"]:
        raise HTTPException(
            404,
            "Snapshot not found",
        )

    public_id = row["public_id"]

    if public_id.startswith("local:"):

        rel = public_id[len("local:"):]
        upload_root = UPLOAD_DIR.resolve()
        local_file = (upload_root / rel).resolve()

        try:
            local_file.relative_to(upload_root)
        except ValueError:
            raise HTTPException(
                403,
                "Invalid snapshot path",
            )

        if not local_file.is_file():
            raise HTTPException(
                404,
                "Snapshot file not found",
            )

        return FileResponse(
            local_file,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    url = private_download_url(
        public_id,
        "jpg",
        type="authenticated",
        expires_at=int(time.time()) + 60,
    )

    return RedirectResponse(
        url,
        headers={"Cache-Control": "no-store"},
    )

# ===========================================================================
# 14. ATTENDANCE CSV REPORT
# ===========================================================================

@app.get("/api/reports/export")
def export_csv(
    start_date: str = Query(str(date.today())),
    end_date: str = Query(str(date.today())),
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                p.name,
                e.employee_id,
                e.day,
                e.direction,
                e.occurred_at AT TIME ZONE %s AS local_time
            FROM cctv_event e
            JOIN cctv_employee p ON p.id = e.employee_id
            WHERE e.day BETWEEN %s AND %s
            ORDER BY e.day DESC, p.name
            """,
            (TZ, start_date, end_date),
        ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Name",
        "Employee ID",
        "Date",
        "Direction",
        "Time",
    ])

    for row in rows:
        local_time = row["local_time"]

        writer.writerow([
            row["name"],
            row["employee_id"],
            str(row["day"]),
            row["direction"],
            (
                local_time.strftime("%H:%M:%S")
                if local_time else ""
            ),
        ])

    filename = f"attendance_{start_date}_{end_date}.csv"

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{filename}"'
            )
        },
    )


@app.get("/api/reports/export.xlsx")
def export_attendance_excel(
    start_date: str = Query(str(date.today())),
    end_date: str = Query(str(date.today())),
    _: dict = Depends(admin_user),
):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT p.name, e.employee_id, e.day, e.direction,
                   e.occurred_at AT TIME ZONE %s AS local_time
            FROM cctv_event e
            JOIN cctv_employee p ON p.id = e.employee_id
            WHERE e.day BETWEEN %s AND %s
            ORDER BY e.day DESC, p.name
            """,
            (TZ, start_date, end_date),
        ).fetchall()

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Attendance"
    headers = ["Name", "Employee ID", "Date", "Direction", "Time"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2563EB")

    for row in rows:
        sheet.append([
            row["name"],
            row["employee_id"],
            row["day"],
            row["direction"],
            row["local_time"],
        ])
    for cell in sheet["C"][1:]:
        cell.number_format = "yyyy-mm-dd"
    for cell in sheet["E"][1:]:
        cell.number_format = "hh:mm:ss"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in (("A", 28), ("B", 18), ("C", 14), ("D", 14), ("E", 14)):
        sheet.column_dimensions[column].width = width

    output = io.BytesIO()
    workbook.save(output)
    filename = f"attendance_{start_date}_{end_date}.xlsx"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

# ===========================================================================
# 15. SALARY STRUCTURE AND PAYROLL
# ===========================================================================

class SalaryStructurePayload(BaseModel):
    employee_id: str
    basic_salary: float = 0
    hra: float = 0
    allowances: float = 0
    deductions: float = 0
    overtime_rate: float = 0

class PayrollGeneratePayload(BaseModel):
    month: int
    year: int
    working_days: Optional[int] = None
    standard_daily_hours: float = 8.0
    employee_id: Optional[str] = None

class PayrollPaymentPayload(BaseModel):
    payment_status: Literal[
        "Pending",
        "Processed",
        "Paid",
    ]

def _default_working_days(year: int, month: int) -> int:
    _, days_in_month = calendar.monthrange(year, month)

    return sum(
        1
        for day in range(1, days_in_month + 1)
        if date(year, month, day).weekday() < 5
    )

def _validate_month_year(month: int, year: int):
    if not 1 <= month <= 12:
        raise HTTPException(
            422,
            "month must be between 1 and 12",
        )

    if not 2000 <= year <= 2100:
        raise HTTPException(
            422,
            "year must be between 2000 and 2100",
        )

@app.get("/api/salary-structures")
def list_salary_structures(
    _: dict = Depends(admin_user),
):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                e.id AS employee_id,
                e.name,
                e.department,
                e.designation,
                e.status,
                COALESCE(s.basic_salary, 0)::FLOAT AS basic_salary,
                COALESCE(s.hra, 0)::FLOAT AS hra,
                COALESCE(s.allowances, 0)::FLOAT AS allowances,
                COALESCE(s.deductions, 0)::FLOAT AS deductions,
                COALESCE(s.overtime_rate, 0)::FLOAT AS overtime_rate,
                (s.employee_id IS NOT NULL) AS configured,
                s.updated_at
            FROM cctv_employee e
            LEFT JOIN cctv_salary_structure s
                ON s.employee_id = e.id
            WHERE e.status = 'Active'
            ORDER BY e.name, e.id
            """
        ).fetchall()

    return rows

@app.post("/api/salary-structures")
def upsert_salary_structure(
    body: SalaryStructurePayload,
    user: dict = Depends(admin_user),
):
    amounts = [
        body.basic_salary,
        body.hra,
        body.allowances,
        body.deductions,
        body.overtime_rate,
    ]

    if any(value < 0 for value in amounts):
        raise HTTPException(
            422,
            "Salary amounts cannot be negative",
        )

    with get_db() as conn:

        emp = conn.execute(
            """
            SELECT id, name
            FROM cctv_employee
            WHERE id = %s
            """,
            (body.employee_id,),
        ).fetchone()

        if not emp:
            raise HTTPException(
                404,
                "Employee not found",
            )

        row = conn.execute(
            """
            INSERT INTO cctv_salary_structure (
                employee_id,
                basic_salary,
                hra,
                allowances,
                deductions,
                overtime_rate,
                updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW())

            ON CONFLICT (employee_id)
            DO UPDATE SET
                basic_salary = EXCLUDED.basic_salary,
                hra = EXCLUDED.hra,
                allowances = EXCLUDED.allowances,
                deductions = EXCLUDED.deductions,
                overtime_rate = EXCLUDED.overtime_rate,
                updated_at = NOW()

            RETURNING
                employee_id,
                basic_salary::FLOAT,
                hra::FLOAT,
                allowances::FLOAT,
                deductions::FLOAT,
                overtime_rate::FLOAT,
                updated_at
            """,
            (
                body.employee_id,
                round(body.basic_salary, 2),
                round(body.hra, 2),
                round(body.allowances, 2),
                round(body.deductions, 2),
                round(body.overtime_rate, 2),
            ),
        ).fetchone()

        conn.execute(
            """
            INSERT INTO activity_log
                (uid, action, description)
            VALUES (%s, %s, %s)
            """,
            (
                user["uid"],
                "SALARY_STRUCTURE",
                f"Updated salary structure for {body.employee_id}",
            ),
        )

    return {
        "ok": True,
        "structure": row,
    }

@app.get("/api/payroll")
def list_payroll(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    q: str = Query(""),
    status: str = Query("all"),
    _: dict = Depends(admin_user),
):
    now_local = datetime.now(
        ZoneInfo(TZ)
    ).date()

    m = month or now_local.month
    y = year or now_local.year

    _validate_month_year(m, y)

    with get_db() as conn:

        rows = conn.execute(
            """
            SELECT
                p.id,
                p.employee_id,
                e.name,
                e.department,
                e.designation,
                p.pay_month,
                p.pay_year,
                p.working_days,
                p.present_days,
                p.absent_days,
                p.late_days,
                p.worked_hours::FLOAT,
                p.overtime_hours::FLOAT,
                p.overtime_amount::FLOAT,
                p.basic_salary::FLOAT,
                p.hra::FLOAT,
                p.allowances::FLOAT,
                p.gross_salary::FLOAT,
                p.deductions::FLOAT,
                p.net_salary::FLOAT,
                p.payment_status,
                p.payment_date,
                p.generated_at
            FROM cctv_payroll p
            JOIN cctv_employee e
                ON e.id = p.employee_id
            WHERE p.pay_month = %s
              AND p.pay_year = %s
            ORDER BY e.name, p.employee_id
            """,
            (m, y),
        ).fetchall()

        unconfigured_cnt = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM cctv_employee e
            LEFT JOIN cctv_salary_structure s
                ON s.employee_id = e.id
            WHERE e.status = 'Active'
              AND s.employee_id IS NULL
            """
        ).fetchone()["cnt"]

        active_cnt = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM cctv_employee
            WHERE status = 'Active'
            """
        ).fetchone()["cnt"]

    total_gross = round(
        sum(row["gross_salary"] for row in rows),
        2,
    )

    total_deductions = round(
        sum(row["deductions"] for row in rows),
        2,
    )

    total_net = round(
        sum(row["net_salary"] for row in rows),
        2,
    )

    total_present = sum(
        row["present_days"] for row in rows
    )

    total_hours = round(
        sum(row["worked_hours"] for row in rows),
        2,
    )

    pending_cnt = sum(
        1 for row in rows
        if row["payment_status"] == "Pending"
    )

    processed_cnt = sum(
        1 for row in rows
        if row["payment_status"] == "Processed"
    )

    paid_cnt = sum(
        1 for row in rows
        if row["payment_status"] == "Paid"
    )

    q_lower = q.strip().lower()
    status_norm = status.strip().lower()

    filtered = []

    for row in rows:

        if q_lower and not any(
            q_lower in (row[field] or "").lower()
            for field in (
                "employee_id",
                "name",
                "department",
                "designation",
            )
        ):
            continue

        if (
            status_norm != "all"
            and row["payment_status"].lower() != status_norm
        ):
            continue

        filtered.append(row)

    return {
        "summary": {
            "month": m,
            "year": y,
            "default_working_days": _default_working_days(y, m),
            "active_employees": active_cnt,
            "unconfigured_structures": unconfigured_cnt,
            "total_records": len(rows),
            "total_gross": total_gross,
            "total_deductions": total_deductions,
            "total_net": total_net,
            "total_present_days": total_present,
            "total_worked_hours": total_hours,
            "pending_count": pending_cnt,
            "processed_count": processed_cnt,
            "paid_count": paid_cnt,
        },
        "records": filtered,
    }

@app.post("/api/payroll/generate")
def generate_payroll(
    body: PayrollGeneratePayload,
    user: dict = Depends(admin_user),
):
    _validate_month_year(
        body.month,
        body.year,
    )

    working_days = (
        body.working_days
        if body.working_days is not None
        else _default_working_days(
            body.year,
            body.month,
        )
    )

    if working_days <= 0 or working_days > 31:
        raise HTTPException(
            422,
            "working_days must be between 1 and 31",
        )

    if (
        body.standard_daily_hours <= 0
        or body.standard_daily_hours > 24
    ):
        raise HTTPException(
            422,
            "standard_daily_hours must be between 1 and 24",
        )

    _, last_dom = calendar.monthrange(
        body.year,
        body.month,
    )

    month_start = date(
        body.year,
        body.month,
        1,
    )

    month_end = date(
        body.year,
        body.month,
        last_dom,
    )

    tz = ZoneInfo(TZ)
    cutoff = _parse_office_start_time()

    with get_db() as conn:

        if body.employee_id:
            employees = conn.execute(
                """
                SELECT
                    e.id,
                    e.name,
                    s.basic_salary::FLOAT,
                    s.hra::FLOAT,
                    s.allowances::FLOAT,
                    s.deductions::FLOAT,
                    s.overtime_rate::FLOAT,
                    (s.employee_id IS NOT NULL) AS configured
                FROM cctv_employee e
                LEFT JOIN cctv_salary_structure s
                    ON s.employee_id = e.id
                WHERE e.id = %s
                """,
                (body.employee_id,),
            ).fetchall()

            if not employees:
                raise HTTPException(
                    404,
                    "Employee not found",
                )

        else:
            employees = conn.execute(
                """
                SELECT
                    e.id,
                    e.name,
                    s.basic_salary::FLOAT,
                    s.hra::FLOAT,
                    s.allowances::FLOAT,
                    s.deductions::FLOAT,
                    s.overtime_rate::FLOAT,
                    (s.employee_id IS NOT NULL) AS configured
                FROM cctv_employee e
                LEFT JOIN cctv_salary_structure s
                    ON s.employee_id = e.id
                WHERE e.status = 'Active'
                ORDER BY e.name, e.id
                """
            ).fetchall()

        target_ids = [
            employee["id"]
            for employee in employees
            if employee["configured"]
        ]

        skipped = [
            employee["id"]
            for employee in employees
            if not employee["configured"]
        ]

        if not target_ids:
            raise HTTPException(
                422,
                (
                    "No salary structures configured for the "
                    "selected employee(s). Configure salary "
                    "structures first."
                ),
            )

        events = conn.execute(
            """
            SELECT employee_id, day, direction, occurred_at
            FROM cctv_event
            WHERE employee_id = ANY(%s)
              AND day BETWEEN %s AND %s
            ORDER BY day, occurred_at
            """,
            (
                target_ids,
                month_start,
                month_end,
            ),
        ).fetchall()

        by_emp_day: dict[
            str,
            dict[date, dict[str, datetime]]
        ] = {}

        for event in events:
            emp_days = by_emp_day.setdefault(
                event["employee_id"],
                {},
            )

            day_pair = emp_days.setdefault(
                event["day"],
                {},
            )

            day_pair[event["direction"]] = (
                event["occurred_at"].astimezone(tz)
            )

        generated = 0

        for employee in employees:

            if not employee["configured"]:
                continue

            emp_days = by_emp_day.get(
                employee["id"],
                {},
            )

            present_days = 0
            late_days = 0
            worked_hours = 0.0
            overtime_hours = 0.0

            for day_pair in emp_days.values():

                cin = day_pair.get("in")
                cout = day_pair.get("out")

                if cin:
                    present_days += 1

                    if cin.time() > cutoff:
                        late_days += 1

                if cin and cout and cout >= cin:
                    day_hrs = (
                        cout - cin
                    ).total_seconds() / 3600.0

                    worked_hours += day_hrs

                    if day_hrs > body.standard_daily_hours:
                        overtime_hours += (
                            day_hrs - body.standard_daily_hours
                        )

            absent_days = max(
                0,
                working_days - present_days,
            )

            ratio = min(
                1.0,
                present_days / working_days,
            )

            earned_basic = round(
                employee["basic_salary"] * ratio,
                2,
            )

            earned_hra = round(
                employee["hra"] * ratio,
                2,
            )

            earned_allowances = round(
                employee["allowances"] * ratio,
                2,
            )

            ot_hrs_rounded = round(
                overtime_hours,
                2,
            )

            ot_amount = round(
                ot_hrs_rounded * employee["overtime_rate"],
                2,
            )

            gross = round(
                earned_basic
                + earned_hra
                + earned_allowances
                + ot_amount,
                2,
            )

            deductions = round(
                employee["deductions"],
                2,
            )

            net = round(
                max(0.0, gross - deductions),
                2,
            )

            conn.execute(
                """
                INSERT INTO cctv_payroll (
                    employee_id,
                    pay_month,
                    pay_year,
                    working_days,
                    present_days,
                    absent_days,
                    late_days,
                    worked_hours,
                    overtime_hours,
                    overtime_amount,
                    basic_salary,
                    hra,
                    allowances,
                    gross_salary,
                    deductions,
                    net_salary,
                    payment_status,
                    payment_date,
                    generated_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s,
                    'Pending', NULL, NOW()
                )
                ON CONFLICT (employee_id, pay_month, pay_year)
                DO UPDATE SET
                    working_days = EXCLUDED.working_days,
                    present_days = EXCLUDED.present_days,
                    absent_days = EXCLUDED.absent_days,
                    late_days = EXCLUDED.late_days,
                    worked_hours = EXCLUDED.worked_hours,
                    overtime_hours = EXCLUDED.overtime_hours,
                    overtime_amount = EXCLUDED.overtime_amount,
                    basic_salary = EXCLUDED.basic_salary,
                    hra = EXCLUDED.hra,
                    allowances = EXCLUDED.allowances,
                    gross_salary = EXCLUDED.gross_salary,
                    deductions = EXCLUDED.deductions,
                    net_salary = EXCLUDED.net_salary,
                    payment_status = CASE
                        WHEN cctv_payroll.payment_status = 'Paid'
                        THEN 'Paid'
                        ELSE 'Pending'
                    END,
                    generated_at = NOW()
                """,
                (
                    employee["id"],
                    body.month,
                    body.year,
                    working_days,
                    present_days,
                    absent_days,
                    late_days,
                    round(worked_hours, 2),
                    ot_hrs_rounded,
                    ot_amount,
                    earned_basic,
                    earned_hra,
                    earned_allowances,
                    gross,
                    deductions,
                    net,
                ),
            )

            generated += 1

        conn.execute(
            """
            INSERT INTO activity_log
                (uid, action, description)
            VALUES (%s, %s, %s)
            """,
            (
                user["uid"],
                "GENERATE_PAYROLL",
                (
                    f"Generated payroll for {generated} employee(s) "
                    f"for {body.year}-{body.month:02d}"
                ),
            ),
        )

    return {
        "ok": True,
        "generated": generated,
        "skipped_no_structure": skipped,
    }

@app.put("/api/payroll/{payroll_id}/payment")
def update_payroll_payment(
    payroll_id: int = PathParam(...),
    body: PayrollPaymentPayload = ...,
    user: dict = Depends(admin_user),
):
    pay_date = (
        datetime.now(ZoneInfo(TZ)).date()
        if body.payment_status == "Paid"
        else None
    )

    with get_db() as conn:

        row = conn.execute(
            """
            UPDATE cctv_payroll
            SET payment_status = %s,
                payment_date = %s
            WHERE id = %s
            RETURNING id, employee_id, payment_status, payment_date
            """,
            (
                body.payment_status,
                pay_date,
                payroll_id,
            ),
        ).fetchone()

        if not row:
            raise HTTPException(
                404,
                "Payroll record not found",
            )

        conn.execute(
            """
            INSERT INTO activity_log
                (uid, action, description)
            VALUES (%s, %s, %s)
            """,
            (
                user["uid"],
                "PAYROLL_PAYMENT",
                f"Payroll #{payroll_id} marked {body.payment_status}",
            ),
        )

    return {
        "ok": True,
        "record": row,
    }

@app.delete("/api/payroll/{payroll_id}")
def delete_payroll_record(
    payroll_id: int = PathParam(...),
    user: dict = Depends(admin_user),
):
    with get_db() as conn:

        cur = conn.execute(
            """
            DELETE FROM cctv_payroll
            WHERE id = %s
            """,
            (payroll_id,),
        )

        if cur.rowcount == 0:
            raise HTTPException(
                404,
                "Payroll record not found",
            )

        conn.execute(
            """
            INSERT INTO activity_log
                (uid, action, description)
            VALUES (%s, %s, %s)
            """,
            (
                user["uid"],
                "DELETE_PAYROLL",
                f"Deleted payroll #{payroll_id}",
            ),
        )

    return {"ok": True}

@app.get("/api/payroll/export")
def export_payroll_csv(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    _: dict = Depends(admin_user),
):
    now_local = datetime.now(
        ZoneInfo(TZ)
    ).date()

    m = month or now_local.month
    y = year or now_local.year

    _validate_month_year(m, y)

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                p.employee_id,
                e.name,
                e.department,
                p.pay_month,
                p.pay_year,
                p.working_days,
                p.present_days,
                p.absent_days,
                p.late_days,
                p.worked_hours::FLOAT,
                p.overtime_hours::FLOAT,
                p.basic_salary::FLOAT,
                p.hra::FLOAT,
                p.allowances::FLOAT,
                p.overtime_amount::FLOAT,
                p.gross_salary::FLOAT,
                p.deductions::FLOAT,
                p.net_salary::FLOAT,
                p.payment_status,
                p.payment_date
            FROM cctv_payroll p
            JOIN cctv_employee e
                ON e.id = p.employee_id
            WHERE p.pay_month = %s
              AND p.pay_year = %s
            ORDER BY e.name, p.employee_id
            """,
            (m, y),
        ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Employee ID",
        "Name",
        "Department",
        "Month",
        "Year",
        "Working Days",
        "Present Days",
        "Absent Days",
        "Late Days",
        "Worked Hours",
        "Overtime Hours",
        "Basic",
        "HRA",
        "Allowances",
        "Overtime Amount",
        "Gross Salary",
        "Deductions",
        "Net Salary",
        "Status",
        "Payment Date",
    ])

    for row in rows:
        writer.writerow([
            row["employee_id"],
            row["name"],
            row["department"],
            row["pay_month"],
            row["pay_year"],
            row["working_days"],
            row["present_days"],
            row["absent_days"],
            row["late_days"],
            row["worked_hours"],
            row["overtime_hours"],
            row["basic_salary"],
            row["hra"],
            row["allowances"],
            row["overtime_amount"],
            row["gross_salary"],
            row["deductions"],
            row["net_salary"],
            row["payment_status"],
            row["payment_date"] or "",
        ])

    filename = f"payroll_{y}_{m:02d}.csv"

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{filename}"'
            )
        },
    )

# ===========================================================================
# 16. TRAIN FACE MODEL
# ===========================================================================

@app.post("/api/admin/train")
def train_face_model(
    _: dict = Depends(admin_user),
):
    try:
        with get_db() as conn:
            employees = conn.execute(
                """
                SELECT id, samples
                FROM cctv_employee
                WHERE status = 'Active'
                ORDER BY id
                """
            ).fetchall()

        if not employees:
            raise HTTPException(
                422,
                "No active employees to train from",
            )

        images = []
        labels = []

        trained_employees = 0

        for index, employee in enumerate(employees):
            employee_has_samples = False

            for sample in employee["samples"] or []:

                image = cv2.imdecode(
                    np.frombuffer(bytes(sample), np.uint8),
                    cv2.IMREAD_GRAYSCALE,
                )

                if image is not None:
                    images.append(image)
                    labels.append(index)
                    employee_has_samples = True

            if employee_has_samples:
                trained_employees += 1

        if not images:
            raise HTTPException(
                422,
                "No valid face samples found",
            )

        if not hasattr(cv2, "face"):
            raise HTTPException(
                503,
                "OpenCV face module unavailable. Install opencv-contrib-python.",
            )

        model = cv2.face.LBPHFaceRecognizer_create()

        model.train(
            images,
            np.array(labels, dtype=np.int32),
        )

        return {
            "ok": True,
            "employees_trained": trained_employees,
            "total_samples": len(images),
        }

    except HTTPException:
        raise

    except Exception as exc:
        raise HTTPException(
            500,
            f"Training failed: {exc}",
        )

# ===========================================================================
# 17. WEBSOCKET — REAL-TIME ATTENDANCE UPDATES
# ===========================================================================

@app.websocket("/api/live")
async def live_ws(ws: WebSocket):
    """
    Sends refresh messages when attendance changes.
    Sends periodic ping messages as keepalives.
    """
    # Verify origin
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if not _is_allowed_origin(origin):
        await ws.close(code=1008)
        return

    try:
        claims = await run_in_threadpool(
            verify_session_cookie,
            ws.cookies.get("session"),
        )

    except HTTPException:
        await ws.close(code=1008)
        return

    await ws.accept()

    redis = None

    try:
        redis = await get_async_redis()

        async with redis.pubsub() as sub:

            await sub.subscribe(CHANNEL)

            while time.time() < claims["exp"]:

                try:
                    msg = await asyncio.wait_for(
                        sub.get_message(
                            ignore_subscribe_messages=True,
                        ),
                        timeout=15,
                    )

                    await ws.send_text(
                        "refresh" if msg else "ping"
                    )

                except asyncio.TimeoutError:
                    await ws.send_text("ping")

                except Exception:
                    break

    except Exception:
        # Keep WebSocket alive if Redis is unavailable.
        while time.time() < claims["exp"]:

            try:
                await asyncio.wait_for(
                    ws.receive_text(),
                    timeout=15,
                )

            except asyncio.TimeoutError:
                try:
                    await ws.send_text("ping")
                except Exception:
                    break

            except Exception:
                break

    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass

# ===========================================================================
# 18. SERVE REACT VITE FRONTEND IN PRODUCTION
# ===========================================================================

frontend_dist = (
    Path(__file__).resolve().parents[1]
    / "frontend"
    / "dist"
)

if frontend_dist.is_dir():
    assets_dir = frontend_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(404, "Not found")
        target = (frontend_dist / full_path).resolve()
        if full_path and target.is_file() and frontend_dist.resolve() in target.parents:
            return FileResponse(target)
        return FileResponse(frontend_dist / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8080")),
    )
