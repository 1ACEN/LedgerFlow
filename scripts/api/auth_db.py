"""
LedgerFlow Authentication, Server-Validated Sessions, RBAC & Audit Management

Provides secure password hashing (PBKDF2 HMAC SHA-256 with salt),
user registration with restricted default role assignment, server-validated
bearer/cookie sessions, and administrative audit logging in PostgreSQL.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

NON_PRIVILEGED_ROLES = frozenset({"ops", "credit"})
PRIVILEGED_ROLES = frozenset({"admin", "executive", "cfo"})
VALID_ROLES = NON_PRIVILEGED_ROLES | PRIVILEGED_ROLES


def is_demo_auth_enabled() -> bool:
    """Gate demo credentials and dev-only auth defaults behind explicit dev config."""
    env = os.getenv("LEDGERFLOW_ENV", "development").strip().lower()
    raw = os.getenv("ENABLE_DEMO_CREDENTIALS")
    if raw is not None:
        return raw.strip().lower() == "true"
    return env in {"development", "dev", "test"}


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    """Hash a password using PBKDF2-HMAC-SHA256 with 100,000 rounds and a random salt."""
    if not salt:
        salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        100_000,
    ).hex()
    return hashed, salt


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    """Verify password against salt and expected hash in constant time."""
    hashed, _ = hash_password(password, salt)
    return secrets.compare_digest(hashed, expected_hash)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


DEFAULT_USERS = [
    {
        "username": "admin",
        "password": "admin",
        "full_name": "Administrator",
        "role_id": "admin",
    },
    {
        "username": "executive",
        "password": "exec",
        "full_name": "Sarah Chen",
        "role_id": "executive",
    },
    {
        "username": "cfo",
        "password": "cfo",
        "full_name": "Marcus Vance",
        "role_id": "cfo",
    },
    {
        "username": "ops",
        "password": "ops",
        "full_name": "Elena Rostova",
        "role_id": "ops",
    },
    {
        "username": "credit",
        "password": "credit",
        "full_name": "David Sterling",
        "role_id": "credit",
    },
]


def init_users_table(conn: Any, *, seed_defaults: bool | None = None) -> None:
    """Ensure users, auth_sessions, and audit.admin_actions tables exist; seed defaults only if enabled."""
    conn.execute(
        """
        CREATE SCHEMA IF NOT EXISTS audit;

        CREATE TABLE IF NOT EXISTS users (
            user_id             VARCHAR PRIMARY KEY,
            username            VARCHAR UNIQUE NOT NULL,
            password_hash       VARCHAR NOT NULL,
            salt                VARCHAR NOT NULL,
            full_name           VARCHAR NOT NULL,
            role_id             VARCHAR NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS auth_sessions (
            session_id          VARCHAR PRIMARY KEY,
            token_hash          VARCHAR UNIQUE NOT NULL,
            user_id             VARCHAR NOT NULL,
            username            VARCHAR NOT NULL,
            role_id             VARCHAR NOT NULL,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            expires_at          TIMESTAMP WITH TIME ZONE NOT NULL,
            revoked_at          TIMESTAMP WITH TIME ZONE
        );

        CREATE TABLE IF NOT EXISTS audit.admin_actions (
            action_id           VARCHAR PRIMARY KEY,
            actor_username      VARCHAR NOT NULL,
            actor_role          VARCHAR NOT NULL,
            action_type         VARCHAR NOT NULL,
            target_resource     VARCHAR,
            details_json        JSONB,
            created_at          TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );
        """
    )

    should_seed = is_demo_auth_enabled() if seed_defaults is None else seed_defaults
    if should_seed:
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count == 0:
            for u in DEFAULT_USERS:
                pwd_hash, salt = hash_password(u["password"])
                user_id = f"usr_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, password_hash, salt, full_name, role_id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (username) DO NOTHING
                    """,
                    [user_id, u["username"].lower(), pwd_hash, salt, u["full_name"], u["role_id"]],
                )


def authenticate_user(conn: Any, username: str, password: str) -> dict[str, Any] | None:
    """Validate credentials against PostgreSQL users table."""
    clean_user = username.strip().lower()
    row = conn.execute(
        """
        SELECT user_id, username, password_hash, salt, full_name, role_id
        FROM users
        WHERE LOWER(username) = %s
        """,
        [clean_user],
    ).fetchone()

    if not row:
        return None

    user_id, db_user, expected_hash, salt, full_name, role_id = row
    if not verify_password(password, salt, expected_hash):
        return None

    return {
        "userId": user_id,
        "username": db_user,
        "displayName": full_name,
        "roleId": role_id,
    }


def register_user(
    conn: Any,
    username: str,
    password: str,
    full_name: str,
    role_id: str,
    *,
    allow_privileged: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Register a new user in PostgreSQL. Returns (user_dict, error_message).
    Privileged roles (admin, executive, cfo) are rejected unless allow_privileged=True.
    """
    clean_user = username.strip().lower()
    if not clean_user or len(clean_user) < 3:
        return None, "Username must be at least 3 characters long."

    if not password or len(password) < 4:
        return None, "Password must be at least 4 characters long."

    if not full_name.strip():
        return None, "Full name cannot be empty."

    if role_id not in VALID_ROLES:
        return None, f"Invalid role. Must be one of: {', '.join(sorted(VALID_ROLES))}"

    if role_id in PRIVILEGED_ROLES and not allow_privileged:
        return (
            None,
            f"Self-registration for privileged role '{role_id}' is forbidden. Request role elevation from an administrator.",
        )

    existing = conn.execute(
        "SELECT COUNT(*) FROM users WHERE LOWER(username) = %s",
        [clean_user],
    ).fetchone()[0]

    if existing > 0:
        return None, f"Username '{clean_user}' is already registered. Please sign in instead."

    pwd_hash, salt = hash_password(password)
    user_id = f"usr_{uuid.uuid4().hex[:12]}"

    conn.execute(
        """
        INSERT INTO users (user_id, username, password_hash, salt, full_name, role_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        [user_id, clean_user, pwd_hash, salt, full_name.strip(), role_id],
    )

    return (
        {
            "userId": user_id,
            "username": clean_user,
            "displayName": full_name.strip(),
            "roleId": role_id,
        },
        None,
    )


def create_session(
    conn: Any, user: dict[str, Any], ttl_hours: int = 24
) -> tuple[str, dict[str, Any]]:
    """Create a server-validated session token stored hashed in auth_sessions."""
    token = secrets.token_urlsafe(32)
    session_id = f"sess_{uuid.uuid4().hex[:16]}"
    now = datetime.now(UTC)
    expires_at = now + timedelta(hours=ttl_hours)

    conn.execute(
        """
        INSERT INTO auth_sessions (session_id, token_hash, user_id, username, role_id, created_at, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        [
            session_id,
            _hash_token(token),
            user["userId"],
            user["username"],
            user["roleId"],
            now,
            expires_at,
        ],
    )
    return token, {
        "sessionId": session_id,
        "expiresAt": expires_at.isoformat(),
    }


def validate_session(conn: Any, token: str | None) -> dict[str, Any] | None:
    """Validate a raw bearer/cookie session token against PostgreSQL auth_sessions."""
    if not token or not token.strip():
        return None

    row = conn.execute(
        """
        SELECT s.session_id, s.user_id, s.username, u.full_name, u.role_id, s.expires_at
        FROM auth_sessions s
        JOIN users u ON u.user_id = s.user_id
        WHERE s.token_hash = %s
          AND s.revoked_at IS NULL
          AND s.expires_at > NOW()
        """,
        [_hash_token(token.strip())],
    ).fetchone()

    if not row:
        return None

    return {
        "sessionId": row[0],
        "userId": row[1],
        "username": row[2],
        "displayName": row[3],
        "roleId": row[4],
        "expiresAt": row[5].isoformat() if hasattr(row[5], "isoformat") else str(row[5]),
    }


def revoke_session(conn: Any, token: str | None) -> bool:
    """Revoke an active session token."""
    if not token or not token.strip():
        return False
    res = conn.execute(
        """
        UPDATE auth_sessions
        SET revoked_at = NOW()
        WHERE token_hash = %s AND revoked_at IS NULL
        """,
        [_hash_token(token.strip())],
    )
    return bool(res.rowcount and res.rowcount > 0)


def record_admin_action(
    conn: Any,
    actor_username: str,
    actor_role: str,
    action_type: str,
    target_resource: str | None = None,
    details: dict[str, Any] | None = None,
) -> str:
    """Persist an administrative audit record into audit.admin_actions."""
    action_id = f"act_{uuid.uuid4().hex[:16]}"
    conn.execute(
        """
        INSERT INTO audit.admin_actions
            (action_id, actor_username, actor_role, action_type, target_resource, details_json)
        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        """,
        [
            action_id,
            actor_username,
            actor_role,
            action_type,
            target_resource,
            json.dumps(details or {}),
        ],
    )
    return action_id


def assign_user_role(
    conn: Any,
    target_username: str,
    new_role_id: str,
    actor: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Admin-only role assignment; revokes existing sessions of the modified user and audits."""
    if new_role_id not in VALID_ROLES:
        return None, f"Invalid role '{new_role_id}'."

    clean_target = target_username.strip().lower()
    row = conn.execute(
        "SELECT user_id, username, full_name, role_id FROM users WHERE LOWER(username) = %s",
        [clean_target],
    ).fetchone()
    if not row:
        return None, f"User '{clean_target}' not found."

    user_id, uname, full_name, old_role = row
    with conn.transaction():
        conn.execute("UPDATE users SET role_id = %s WHERE user_id = %s", [new_role_id, user_id])
        conn.execute(
            "UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL",
            [user_id],
        )
        record_admin_action(
            conn,
            actor_username=actor["username"],
            actor_role=actor["roleId"],
            action_type="role_assignment",
            target_resource=f"user:{uname}",
            details={"old_role": old_role, "new_role": new_role_id},
        )

    return {
        "userId": user_id,
        "username": uname,
        "displayName": full_name,
        "roleId": new_role_id,
    }, None
