"""
app/auth/principal.py

The authenticated and authorized caller identity.

Authentik verifies *who* the user is via the stable identity key (issuer, subject).
The PostgreSQL User and Role Store provides the application-level authorization data:
internal user_id, current role, account status, authz_version, and the four resource
scope lists.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

CURRENT_PRINCIPAL: contextvars.ContextVar[Principal | None] = contextvars.ContextVar(
    "current_principal", default=None
)


def get_current_principal() -> Principal | None:
    """Return the principal bound to the current context/request, if any."""
    return CURRENT_PRINCIPAL.get()


def set_current_principal(principal: Principal | None) -> contextvars.Token:
    """Bind a principal to the current context/request."""
    return CURRENT_PRINCIPAL.set(principal)


@contextlib.contextmanager
def principal_scope(principal: Principal | None) -> Iterator[Principal | None]:
    """Bind a principal for the duration of a block, then restore the previous one.

    This is the invocation-scoped binding the agent and the tool wrappers
    use. The principal is bound to the *current context* only -- it is never
    written to a module-level variable -- so two concurrent requests cannot
    see each other's identity, and the previous binding is restored when the
    block ends (including when it ends with an exception).
    """
    token = CURRENT_PRINCIPAL.set(principal)
    try:
        yield principal
    finally:
        try:
            CURRENT_PRINCIPAL.reset(token)
        except ValueError:  # pragma: no cover - the context was replaced meanwhile
            CURRENT_PRINCIPAL.set(principal)


@dataclass(frozen=True)
class RoleGrant:
    """A scoped role assignment tying a role to specific folders and dashboards."""

    role: str
    allowed_folder_uids: frozenset[str] = field(default_factory=frozenset)
    allowed_dashboard_uids: frozenset[str] = field(default_factory=frozenset)
    allowed_environments: frozenset[str] = field(default_factory=frozenset)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "allowed_folder_uids": sorted(list(self.allowed_folder_uids)),
            "allowed_dashboard_uids": sorted(list(self.allowed_dashboard_uids)),
            "allowed_environments": sorted(list(self.allowed_environments)),
        }


@dataclass(frozen=True)
class Principal:
    """A verified identity resolved against the application User and Role Store."""

    issuer: str
    subject: str
    user_id: str = ""
    authenticated: bool = True
    status: str = "pending"          # pending, active, deactivated
    role: str | None = None          # observer, maintainer, operator, admin
    authz_version: int = 1

    # The four resource scope lists (Section 6.3 & Section 8.2)
    allowed_folder_uids: frozenset[str] = field(default_factory=frozenset)
    allowed_dashboard_uids: frozenset[str] = field(default_factory=frozenset)
    denied_dashboard_uids: frozenset[str] = field(default_factory=frozenset)
    allowed_environments: frozenset[str] = field(default_factory=frozenset)
    role_grants: tuple[RoleGrant, ...] = field(default_factory=tuple)

    username: str | None = None
    email: str | None = None
    name: str | None = None
    app: str | None = None
    development_mode: bool = False
    claims: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    #: True when this principal was resolved from the User and Role Store
    #: and can therefore be re-resolved from it. It is set by
    #: :meth:`from_user_model` -- the only constructor the application uses
    #: for an authenticated caller -- and it is what makes the principal
    #: refreshable against the store (see :mod:`app.auth.refresh`).
    store_backed: bool = False

    @property
    def identity_key(self) -> tuple[str, str]:
        """The stable (issuer, subject) identity key."""
        return (self.issuer, self.subject)

    @property
    def session_owner(self) -> str:
        """Opaque namespace shared by chat, agent memory and clarification state."""
        identity = json.dumps([self.issuer, self.subject, self.user_id])
        return hashlib.sha256(identity.encode()).hexdigest()

    @property
    def is_active(self) -> bool:
        return self.status == "active" and (self.authenticated or self.development_mode)

    @property
    def display_name(self) -> str | None:
        return self.name

    def get_role_for_folder(self, folder_uid: str | None) -> str | None:
        """Return the effective role for a specific folder UID."""
        base_role = (self.role or "").lower()
        if base_role == "admin":
            return "admin"

        if not self.role_grants:
            if "*" in self.allowed_folder_uids or (folder_uid is not None and folder_uid in self.allowed_folder_uids):
                return base_role
            return None

        role_prio = {"admin": 4, "maintainer": 3, "operator": 2, "observer": 1}
        matched_roles = []
        for grant in self.role_grants:
            g_role = (grant.role or "").lower()
            if "*" in grant.allowed_folder_uids or (folder_uid is not None and folder_uid in grant.allowed_folder_uids):
                matched_roles.append(g_role)

        if matched_roles:
            matched_roles.sort(key=lambda r: role_prio.get(r, 0), reverse=True)
            return matched_roles[0]

        # If no role_grant specifically matched this folder, but the folder is in allowed_folder_uids
        if "*" in self.allowed_folder_uids or (folder_uid is not None and folder_uid in self.allowed_folder_uids):
            return base_role

        return None

    def get_role_for_dashboard(self, dashboard_uid: str | None, folder_uid: str | None = None) -> str | None:
        """Return the effective role for a dashboard."""
        base_role = (self.role or "").lower()
        if base_role == "admin":
            return "admin"

        if not self.role_grants:
            from app.auth.policy import is_dashboard_in_scope
            if is_dashboard_in_scope(self, dashboard_uid, folder_uid):
                return base_role
            return None

        role_prio = {"admin": 4, "maintainer": 3, "operator": 2, "observer": 1}
        matched_roles = []
        for grant in self.role_grants:
            g_role = (grant.role or "").lower()
            folder_match = (
                folder_uid is None
                or "*" in grant.allowed_folder_uids
                or folder_uid in grant.allowed_folder_uids
            )
            if not folder_match:
                continue

            if dashboard_uid and dashboard_uid in grant.allowed_dashboard_uids:
                matched_roles.append(g_role)
            elif not grant.allowed_dashboard_uids:
                if "*" in grant.allowed_folder_uids or (folder_uid is not None and folder_uid in grant.allowed_folder_uids):
                    matched_roles.append(g_role)

        if matched_roles:
            matched_roles.sort(key=lambda r: role_prio.get(r, 0), reverse=True)
            return matched_roles[0]

        return None

    @classmethod
    def development_anonymous(cls) -> "Principal":
        """Principal used when authentication is explicitly disabled (local dev only)."""
        return cls(
            user_id="usr_dev_anonymous",
            issuer="",
            subject="anonymous",
            authenticated=False,
            status="active",  # Unrestricted in development-only mode
            role="admin",  # Unrestricted in development-only mode
            allowed_folder_uids=frozenset({"*"}),
            allowed_environments=frozenset({"staging", "production"}),
            username="developer",
            name="Local Developer",
            development_mode=True,
        )

    @classmethod
    def from_oidc_claims(
        cls,
        claims: Mapping[str, Any],
        *,
        issuer: str,
        app: str | None = None,
    ) -> "Principal":
        """Build a principal from the claims of a validated ID token.

        Only the identity and profile fields are read.
        Group, role and entitlement claims are ignored on purpose.
        """

        def _text(name: str) -> str | None:
            value = claims.get(name)
            if value is None:
                return None
            value = str(value).strip()
            return value or None

        return cls(
            issuer=issuer,
            subject=_text("sub") or "",
            authenticated=True,
            username=_text("preferred_username") or _text("nickname"),
            email=_text("email"),
            name=_text("name") or _text("given_name"),
            app=app,
            claims={},
        )

    @classmethod
    def from_session_payload(cls, payload: Mapping[str, Any]) -> "Principal":
        """Rebuild a principal from the application session."""
        app = payload.get("app")
        return cls(
            issuer=str(payload.get("iss") or ""),
            subject=str(payload.get("sub") or ""),
            user_id=str(payload.get("uid") or ""),
            authenticated=True,
            username=payload.get("username"),
            email=payload.get("email"),
            name=payload.get("name"),
            app=app if isinstance(app, str) else None,
            claims={},
        )

    @classmethod
    def from_user_model(
        cls,
        user: Any,
        *,
        app: str | None = None,
        claims: Mapping[str, Any] | None = None,
    ) -> "Principal":
        """Construct a Principal directly from a verified database UserModel record."""
        scopes = getattr(user, "scopes", None)
        raw_grants = getattr(scopes, "role_grants", []) or []
        grants: list[RoleGrant] = []
        for rg in raw_grants:
            if isinstance(rg, dict):
                grants.append(
                    RoleGrant(
                        role=str(rg.get("role", "")).lower(),
                        allowed_folder_uids=frozenset(rg.get("allowed_folder_uids") or rg.get("folders") or []),
                        allowed_dashboard_uids=frozenset(rg.get("allowed_dashboard_uids") or rg.get("dashboards") or []),
                        allowed_environments=frozenset(rg.get("allowed_environments") or rg.get("environments") or []),
                    )
                )

        return cls(
            user_id=str(getattr(user, "user_id", "")),
            issuer=str(getattr(user, "issuer", "")),
            subject=str(getattr(user, "subject", "")),
            authenticated=True,
            status=str(getattr(user, "status", "pending")),
            role=getattr(user, "role", None),
            authz_version=int(getattr(user, "authz_version", 1)),
            allowed_folder_uids=frozenset(getattr(scopes, "allowed_folder_uids", []) or []),
            allowed_dashboard_uids=frozenset(getattr(scopes, "allowed_dashboard_uids", []) or []),
            denied_dashboard_uids=frozenset(getattr(scopes, "denied_dashboard_uids", []) or []),
            allowed_environments=frozenset(getattr(scopes, "allowed_environments", []) or []),
            role_grants=tuple(grants),
            email=getattr(user, "email", None),
            username=getattr(user, "username", None),
            name=getattr(user, "display_name", None),
            app=app,
            claims=claims or {},
            # A principal that came from the store can be re-resolved from it,
            # so its status, role and scopes can be refreshed after an
            # administrator changes them.
            store_backed=True,
        )

    def to_public_dict(self) -> dict[str, Any]:
        """A JSON-safe view for the UI and whoami endpoint."""
        return {
            "userId": self.user_id,
            "issuer": self.issuer,
            "subject": self.subject,
            "authenticated": self.authenticated,
            "status": self.status,
            "role": self.role,
            "authzVersion": self.authz_version,
            "scopes": {
                "allowedFolderUids": sorted(list(self.allowed_folder_uids)),
                "allowedDashboardUids": sorted(list(self.allowed_dashboard_uids)),
                "deniedDashboardUids": sorted(list(self.denied_dashboard_uids)),
                "allowedEnvironments": sorted(list(self.allowed_environments)),
                "roleGrants": [g.to_dict() for g in self.role_grants],
            },
            "username": self.username,
            "email": self.email,
            "name": self.name,
            "app": self.app,
        }

    def to_session_payload(self) -> dict[str, Any]:
        """Minimum identity information serialized into the signed session cookie."""
        return {
            "iss": self.issuer,
            "sub": self.subject,
            "uid": self.user_id,
            "email": self.email,
            "name": self.name,
            "username": self.username,
            "app": self.app,
        }


__all__ = [
    "CURRENT_PRINCIPAL",
    "Principal",
    "get_current_principal",
    "principal_scope",
    "set_current_principal",
]
