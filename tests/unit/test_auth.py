#!/usr/bin/env python3
"""
Unit tests for LedgerFlow authentication endpoints and PostgreSQL user database.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from scripts.api.auth_db import (
    authenticate_user,
    hash_password,
    init_users_table,
    register_user,
    verify_password,
)
from scripts.api.webhooks import app


class TestAuthDB:
    """Test PostgreSQL user management and PBKDF2 hashing."""

    def test_password_hashing_and_verification(self):
        pwd = "secure_password_123"
        pwd_hash, salt = hash_password(pwd)
        assert pwd_hash is not None
        assert salt is not None
        assert len(salt) == 32  # 16 bytes hex

        assert verify_password(pwd, salt, pwd_hash) is True
        assert verify_password("wrong_password", salt, pwd_hash) is False

    def test_init_users_table_and_defaults(self, pg_conn):
        init_users_table(pg_conn)

        count = pg_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        assert count == 5  # admin, executive, cfo, ops, credit

        admin = authenticate_user(pg_conn, "admin", "admin")
        assert admin is not None
        assert admin["username"] == "admin"
        assert admin["roleId"] == "admin"

        cfo = authenticate_user(pg_conn, "cfo", "cfo")
        assert cfo is not None
        assert cfo["username"] == "cfo"
        assert cfo["roleId"] == "cfo"

        wrong = authenticate_user(pg_conn, "admin", "wrongpassword")
        assert wrong is None

    def test_register_new_user(self, pg_conn):
        init_users_table(pg_conn)

        user, err = register_user(
            pg_conn,
            username="alex_analyst",
            password="mypassword123",
            full_name="Alex River",
            role_id="credit",
        )
        assert err is None
        assert user is not None
        assert user["username"] == "alex_analyst"
        assert user["roleId"] == "credit"
        assert user["displayName"] == "Alex River"

        # Verify authentication works for the newly registered user
        auth_res = authenticate_user(pg_conn, "alex_analyst", "mypassword123")
        assert auth_res is not None
        assert auth_res["username"] == "alex_analyst"

        # Duplicate username should fail
        dup_user, dup_err = register_user(
            pg_conn,
            username="alex_analyst",
            password="anotherpassword",
            full_name="Alex Duplicate",
            role_id="ops",
        )
        assert dup_user is None
        assert "already registered" in dup_err.lower()


class TestAuthAPIEndpoints:
    """Test FastAPI authentication endpoints."""

    @pytest.fixture(autouse=True)
    def setup_client(self, pg_test_url, monkeypatch):
        monkeypatch.setattr("scripts.api.webhooks.DATABASE_URL", pg_test_url)
        self.client = TestClient(app)

    def test_api_roles_endpoint(self):
        res = self.client.get("/api/auth/roles")
        assert res.status_code == 200
        roles = res.json()["roles"]
        assert len(roles) == 5
        role_ids = [r["id"] for r in roles]
        assert "admin" in role_ids
        assert "executive" in role_ids
        assert "cfo" in role_ids

    def test_api_login_success(self):
        res = self.client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "success"
        assert data["user"]["username"] == "admin"
        assert data["user"]["roleId"] == "admin"

    def test_api_login_invalid_password(self):
        res = self.client.post("/api/auth/login", json={"username": "admin", "password": "invalid"})
        assert res.status_code == 401

    def test_api_login_unknown_user(self):
        res = self.client.post(
            "/api/auth/login", json={"username": "nonexistent_user", "password": "any"}
        )
        assert res.status_code == 401

    def test_api_signup_flow(self):
        unique_name = f"user_{uuid.uuid4().hex[:6]}"
        res = self.client.post(
            "/api/auth/signup",
            json={
                "username": unique_name,
                "password": "valid_password",
                "full_name": "Test User",
                "role_id": "ops",
            },
        )
        assert res.status_code == 201
        data = res.json()
        assert data["status"] == "success"
        assert data["user"]["username"] == unique_name

        # Now login with the newly signed up user
        login_res = self.client.post(
            "/api/auth/login",
            json={"username": unique_name, "password": "valid_password"},
        )
        assert login_res.status_code == 200
        assert login_res.json()["user"]["username"] == unique_name
        assert "token" in login_res.json()

    def test_unauthenticated_protected_endpoints_rejected(self):
        """Protected reports, manual write, model admin, and replay endpoints require valid session."""
        for method, path in [
            ("GET", "/api/auth/me"),
            ("GET", "/reports/executive"),
            ("GET", "/reports/ops"),
            ("GET", "/reports/ar-aging"),
            ("GET", "/transactions/recent"),
            ("GET", "/stats/live"),
            ("POST", "/transactions/manual"),
            ("POST", "/api/admin/models/action"),
            ("POST", "/api/admin/replay/trigger"),
            ("GET", "/api/admin/audit"),
        ]:
            res = self.client.request(method, path)
            assert res.status_code == 401, (
                f"Expected 401 for {method} {path}, got {res.status_code}"
            )

    def test_server_session_me_and_logout(self):
        """Server-issued session token validates on /api/auth/me and fails after /api/auth/logout."""
        login_res = self.client.post("/api/auth/login", json={"username": "ops", "password": "ops"})
        assert login_res.status_code == 200
        token = login_res.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        me_res = self.client.get("/api/auth/me", headers=headers)
        assert me_res.status_code == 200
        assert me_res.json()["user"]["username"] == "ops"

        logout_res = self.client.post("/api/auth/logout", headers=headers)
        assert logout_res.status_code == 200

        me_after = self.client.get("/api/auth/me", headers=headers)
        assert me_after.status_code == 401

    def test_role_authorization_enforcement(self):
        """Non-privileged roles cannot call unauthorized reports, writes, or admin endpoints."""
        login_res = self.client.post(
            "/api/auth/login", json={"username": "credit", "password": "credit"}
        )
        assert login_res.status_code == 200
        credit_headers = {"Authorization": f"Bearer {login_res.json()['token']}"}

        assert self.client.get("/reports/ar-aging", headers=credit_headers).status_code == 200
        assert self.client.get("/reports/ops", headers=credit_headers).status_code == 403
        assert (
            self.client.post(
                "/transactions/manual",
                headers=credit_headers,
                json={"amount_usd": 10.0, "type": "charge"},
            ).status_code
            == 403
        )
        assert (
            self.client.post(
                "/api/admin/replay/trigger",
                headers=credit_headers,
                json={"reason": "unauthorized"},
            ).status_code
            == 403
        )

    def test_privileged_role_signup_forbidden_and_admin_assignment_audited(self):
        """Public signup cannot self-assign admin/cfo/executive; admin role assignment is audited."""
        for priv_role in ("admin", "cfo", "executive"):
            res = self.client.post(
                "/api/auth/signup",
                json={
                    "username": f"priv_{uuid.uuid4().hex[:6]}",
                    "password": "valid_password",
                    "full_name": "Unauthorized Escalation",
                    "role_id": priv_role,
                },
            )
            assert res.status_code == 403

        # Sign up standard user, then have admin promote them and verify audit log + session revocation
        uname = f"prom_{uuid.uuid4().hex[:6]}"
        su = self.client.post(
            "/api/auth/signup",
            json={
                "username": uname,
                "password": "valid_password",
                "full_name": "Promoted Analyst",
                "role_id": "credit",
            },
        )
        assert su.status_code == 201
        old_token = su.json()["token"]

        admin_login = self.client.post(
            "/api/auth/login", json={"username": "admin", "password": "admin"}
        )
        admin_headers = {"Authorization": f"Bearer {admin_login.json()['token']}"}

        assign_res = self.client.post(
            "/api/admin/users/role",
            headers=admin_headers,
            json={"username": uname, "role_id": "cfo"},
        )
        assert assign_res.status_code == 200
        assert assign_res.json()["user"]["roleId"] == "cfo"

        # Old token must be revoked on role change
        assert (
            self.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {old_token}"}
            ).status_code
            == 401
        )

        # Admin audit log records role assignment
        audit_res = self.client.get("/api/admin/audit", headers=admin_headers)
        assert audit_res.status_code == 200
        actions = audit_res.json()["actions"]
        assert any(
            a["action_type"] == "role_assignment" and a["target_resource"] == f"user:{uname}"
            for a in actions
        )

    def test_demo_credentials_gated_in_production(self, pg_conn, monkeypatch):
        """Production config disables default demo credential seeding and hides demo flag."""
        monkeypatch.setenv("LEDGERFLOW_ENV", "production")
        monkeypatch.delenv("ENABLE_DEMO_CREDENTIALS", raising=False)
        from scripts.api.auth_db import init_users_table as init_fn

        pg_conn.execute("DELETE FROM users")
        init_fn(pg_conn)
        assert pg_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0

        roles_res = self.client.get("/api/auth/roles")
        assert roles_res.status_code == 200
        assert roles_res.json()["demo_credentials_enabled"] is False
