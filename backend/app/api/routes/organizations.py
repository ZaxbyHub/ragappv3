"""Organization CRUD and member management routes."""

import hashlib
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.api.deps import UserRole, get_db, require_role
from app.models.database import transaction_context
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import csrf_protect
from app.services.authz_policy import (
    direct_vault_admin_ids,
    group_derived_vault_admin_ids,
)
from app.utils.slug import generate_org_slug

router = APIRouter(prefix="/organizations", tags=["organizations"])


def _covered_vault_ids(conn: sqlite3.Connection, vault_ids) -> set:
    """Return the candidate vaults that still have an effective admin (#1028).

    Route-layer composition of the shared effective-admin inventory
    (``authz_policy.direct_vault_admin_ids`` /
    ``authz_policy.group_derived_vault_admin_ids``); the inventory functions
    themselves stay untouched per #1028's scope. Callers run this inside the
    same BEGIN IMMEDIATE transaction as the mutation (both the pre-state and
    the ACTUAL post-state read).
    """
    return {
        vault_id
        for vault_id in vault_ids
        if direct_vault_admin_ids(conn, vault_id)
        | group_derived_vault_admin_ids(conn, vault_id)
    }


def _user_derived_admin_vault_ids(conn: sqlite3.Connection, user_id: int) -> set:
    """Vaults where ``user_id`` currently holds GROUP-DERIVED admin (#1028).

    Conservative superset for the member-removal route: candidacy only decides
    which vaults get the pre/post inventory reads, so a superset is safe while
    remaining complete for every row the route can remove. Stale memberships
    (grant without the org premise) surface here but contribute no effective
    admin, so a pre-broken vault among them is never refused (AC7).
    """
    return {
        row[0]
        for row in conn.execute(
            """SELECT DISTINCT vga.vault_id FROM vault_group_access vga
               JOIN group_members gm ON vga.group_id = gm.group_id
               WHERE gm.user_id = ? AND vga.permission = 'admin'""",
            (user_id,),
        )
    }


def _org_group_admin_grant_vault_ids(conn: sqlite3.Connection, org_id: int) -> set:
    """Vaults whose group-derived admin coverage runs through this org's groups (#1028)."""
    return {
        row[0]
        for row in conn.execute(
            """SELECT DISTINCT vga.vault_id FROM vault_group_access vga
               JOIN groups g ON g.id = vga.group_id
               WHERE g.org_id = ? AND vga.permission = 'admin'""",
            (org_id,),
        )
    }


class OrganizationCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(default="", max_length=1000)


class OrganizationUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=1000)


VALID_ORG_ROLES = ("owner", "admin", "member")


class OrgMemberRequest(BaseModel):
    user_id: int = Field(..., gt=0)
    role: str

    @field_validator("role")
    @classmethod
    def validate_role(cls, v):
        if v not in VALID_ORG_ROLES:
            raise ValueError(f"Role must be one of: {', '.join(VALID_ORG_ROLES)}")
        return v


class OrgMemberUpdateRequest(BaseModel):
    role: str

    @field_validator("role")
    @classmethod
    def validate_role(cls, v):
        if v not in VALID_ORG_ROLES:
            raise ValueError(f"Role must be one of: {', '.join(VALID_ORG_ROLES)}")
        return v


# Invite roles — owner cannot be invited (only added via add_org_member)
VALID_INVITE_ROLES = ("admin", "member")


class OrgInviteCreateRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=255)
    role: str
    expires_in_days: Optional[int] = Field(default=7, ge=1, le=30)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v):
        # Accept identifier-shaped strings: a plain username (3+
        # non-whitespace chars) or a username containing '@' (usernames have
        # no format restriction, so email-shaped usernames are legal).
        # Redemption always matches the invitee's USERNAME (see
        # accept_org_invite), so the create route rejects email-form
        # identifiers that resolve to no existing user — those invites could
        # never be redeemed (issue #560 C24).
        if not re.match(r"^([^\s@]{3,}|[^@\s]+@[^@\s]+\.[^@\s]+)$", v):
            raise ValueError("Invalid identifier format")
        return v.lower()

    @field_validator("role")
    @classmethod
    def validate_role(cls, v):
        if v not in VALID_INVITE_ROLES:
            raise ValueError(f"Role must be one of: {', '.join(VALID_INVITE_ROLES)}")
        return v


class OrgInviteAcceptRequest(BaseModel):
    token: str


def _generate_invite_token() -> tuple[str, str]:
    """Generate a raw invite token and its sha256 hash.

    Returns (raw_token, token_hash). The raw token uses an 'inv_' prefix
    followed by 32 bytes of cryptographically secure random data.
    """
    raw_token = f"inv_{secrets.token_urlsafe(32)}"
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    return raw_token, token_hash


def _generate_slug(name: str) -> str:
    return generate_org_slug(name)


def _assert_invite_redeemable(conn: sqlite3.Connection, email: str) -> None:
    """Redeemability precondition shared by create_org_invite and resend_org_invite.

    Fails closed at mint time for identifiers that could never be redeemed:
    acceptance matches the stored identifier against the invitee's USERNAME
    (#300's delivered design) and requires a global role of member or above.
    Username-form identifiers may address not-yet-provisioned users and stay
    allowed; email-form identifiers that are nobody's username are rejected
    (issue #560 C24). Resend re-asserts the same checks so an invite whose
    invitee has since become unredeemable is not re-minted (issue #721 AC8).
    """
    invitee_row = conn.execute(
        "SELECT role FROM users WHERE username = ? COLLATE NOCASE",
        (email.lower(),),
    ).fetchone()
    if invitee_row is None and "@" in email:
        raise HTTPException(
            status_code=400,
            detail=f"No user found with username '{email.lower()}'; email-form invites must match an existing username",
        )
    if invitee_row:
        invitee_level = UserRole.level(invitee_row[0])
        if invitee_level < UserRole.MEMBER.value:
            raise HTTPException(
                status_code=400,
                detail="Cannot invite a user with a global role below member",
            )


def _is_org_admin_or_owner(conn: sqlite3.Connection, org_id: int, user_id: int) -> bool:
    """Check if user has admin or owner role in the organization."""
    cursor = conn.execute(
        "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
        (org_id, user_id),
    )
    row = cursor.fetchone()
    if not row:
        return False
    return row[0] in ("owner", "admin")


@router.get("", include_in_schema=False)
@router.get("/")
async def list_organizations(
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
):
    """List organizations. Superadmin/admin see all; others see their own."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        user_role = user.get("role", "")
        if user_role in ("superadmin", "admin"):
            cursor = await to_thread_on_connection(db,
                conn.execute,
                """SELECT o.id, o.name, o.description, o.created_at, o.updated_at,
                          COUNT(DISTINCT om.user_id) as member_count,
                          COUNT(DISTINCT v.id) as vault_count
                   FROM organizations o
                   LEFT JOIN org_members om ON o.id = om.org_id
                   LEFT JOIN vaults v ON v.org_id = o.id
                   GROUP BY o.id
                   ORDER BY o.name""",
            )
        else:
            cursor = await to_thread_on_connection(db,
                conn.execute,
                """SELECT o.id, o.name, o.description, o.created_at, o.updated_at,
                          COUNT(DISTINCT om2.user_id) as member_count,
                          COUNT(DISTINCT v.id) as vault_count
                   FROM organizations o
                   JOIN org_members om ON o.id = om.org_id
                   LEFT JOIN org_members om2 ON o.id = om2.org_id
                   LEFT JOIN vaults v ON v.org_id = o.id
                   WHERE om.user_id = ?
                   GROUP BY o.id
                   ORDER BY o.name""",
                (user["id"],),
            )
        rows = await to_thread_on_connection(db, cursor.fetchall)
        organizations = []
        for row in rows:
            organizations.append(
                {
                    "id": row[0],
                    "name": row[1],
                    "description": row[2] or "",
                    "created_at": row[3],
                    "updated_at": row[4],
                    "member_count": row[5] or 0,
                    "vault_count": row[6] or 0,
                }
            )
        return {"organizations": organizations, "total": len(organizations)}
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.post("", include_in_schema=False)
@router.post("/")
async def create_organization(
    req: OrganizationCreateRequest,
    user: dict = Depends(require_role("admin")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Create a new organization with the current user as owner."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        slug = _generate_slug(req.name)
        try:
            # Insert organization. A slug collision between two distinct
            # non-ASCII names (org-<hash> fallback, 48-bit coincidence) is
            # retried once with a suffix before surfacing as a conflict.
            for attempt in (0, 1):
                candidate_slug = slug if attempt == 0 else f"{slug}-2"
                try:
                    cursor = await to_thread_on_connection(db,
                        conn.execute,
                        """INSERT INTO organizations (name, description, slug, created_by)
                           VALUES (?, ?, ?, ?)""",
                        (req.name, req.description or "", candidate_slug, user["id"]),
                    )
                    org_id = cursor.lastrowid

                    # Add creator as owner (same transaction as the org row)
                    await to_thread_on_connection(db,
                        conn.execute,
                        "INSERT INTO org_members (org_id, user_id, role)"
                        " VALUES (?, ?, 'owner')",
                        (org_id, user["id"]),
                    )

                    await to_thread_on_connection(db, conn.commit)
                    slug = candidate_slug
                    break
                except sqlite3.IntegrityError:
                    await to_thread_on_connection(db, conn.rollback)
                    if attempt == 1:
                        raise
        except sqlite3.IntegrityError:
            raise HTTPException(
                status_code=409,
                detail="Conflict — could not create organization. Please choose a different name.",
            )

        # Fetch created organization
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT o.id, o.name, o.description, o.slug, o.created_at, o.updated_at,
                      COUNT(DISTINCT om.user_id) as member_count,
                      COUNT(DISTINCT v.id) as vault_count
               FROM organizations o
               LEFT JOIN org_members om ON o.id = om.org_id
               LEFT JOIN vaults v ON v.org_id = o.id
               WHERE o.id = ?
               GROUP BY o.id""",
            (org_id,),
        )
        row = await to_thread_on_connection(db, cursor.fetchone)
        return {
            "id": row[0],
            "name": row[1],
            "description": row[2] or "",
            "slug": row[3],
            "created_at": row[4],
            "updated_at": row[5],
            "member_count": row[6] or 0,
            "vault_count": row[7] or 0,
        }
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.get("/{org_id}")
async def get_organization(
    org_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
):
    """Get organization details with members list."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists first (before revealing membership info)
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check user is member
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
            (org_id, user["id"]),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(
                status_code=403,
                detail="Access denied: not a member of this organization",
            )

        # Fetch organization details
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT o.id, o.name, o.description, o.slug, o.created_at, o.updated_at,
                      COUNT(DISTINCT om.user_id) as member_count,
                      COUNT(DISTINCT v.id) as vault_count
               FROM organizations o
               LEFT JOIN org_members om ON o.id = om.org_id
               LEFT JOIN vaults v ON v.org_id = o.id
               WHERE o.id = ?
               GROUP BY o.id""",
            (org_id,),
        )
        row = await to_thread_on_connection(db, cursor.fetchone)

        org = {
            "id": row[0],
            "name": row[1],
            "description": row[2] or "",
            "slug": row[3],
            "created_at": row[4],
            "updated_at": row[5],
            "member_count": row[6] or 0,
            "vault_count": row[7] or 0,
        }

        # Fetch members
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT u.id, u.username, u.full_name, om.role, om.joined_at
               FROM org_members om JOIN users u ON om.user_id = u.id
               WHERE om.org_id = ? ORDER BY om.role DESC, u.username""",
            (org_id,),
        )
        members = []
        for member_row in await to_thread_on_connection(db, cursor.fetchall):
            members.append(
                {
                    "id": member_row[0],
                    "username": member_row[1],
                    "full_name": member_row[2] or "",
                    "role": member_row[3],
                    "joined_at": member_row[4],
                }
            )

        org["members"] = members
        return org
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.patch("/{org_id}")
@router.post("/{org_id}", include_in_schema=False)
async def update_organization(
    org_id: int,
    req: OrganizationUpdateRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Update organization details (admin or owner only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check user is admin or owner
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
            (org_id, user["id"]),
        )
        row = await to_thread_on_connection(db, cursor.fetchone)
        if not row or row[0] not in ("owner", "admin"):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Build partial update
        updates = []
        params = []
        slug_param_index = None
        if req.name is not None:
            updates.append("name = ?")
            params.append(req.name)
            # Update slug when name changes
            updates.append("slug = ?")
            slug_param_index = len(params)
            params.append(_generate_slug(req.name))
        if req.description is not None:
            updates.append("description = ?")
            params.append(req.description)

        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.append(org_id)

        # Review PRR-003 (the #1043 stale-caller family, seventh sibling):
        # the privilege read above ran on autocommit and the UPDATE committed
        # bare, so a caller demoted between the check and the write still
        # renamed/re-described the organization. One BEGIN IMMEDIATE now
        # re-reads caller privilege via the shared helper (first statement),
        # then performs the slug-retry UPDATE and reads the response row —
        # every refusal rolls back atomically (mirrors the six sibling
        # workers converted for #1043).
        def _update_organization() -> dict:
            with transaction_context(conn):
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                # One "-2" slug-suffix retry when the renamed org's slug
                # collides — the update-route mirror of the create route's
                # collision handling. A description-only update (no slug
                # rewrite) cannot collide on slug and gets no retry. Inside
                # the open transaction a constraint failure (ON CONFLICT
                # ABORT) undoes only the failed statement, so the retry
                # needs no rollback; exhausting the retries raises 409 and
                # transaction_context rolls the whole update back — the
                # same observable outcome as the base rollback+409.
                max_attempt = 1 if slug_param_index is not None else 0
                for attempt in range(max_attempt + 1):
                    attempt_params = params
                    if attempt == 1:
                        attempt_params = list(params)
                        attempt_params[slug_param_index] += "-2"
                    try:
                        conn.execute(
                            f"UPDATE organizations SET {', '.join(updates)} WHERE id = ?",
                            attempt_params,
                        )
                        break
                    except sqlite3.IntegrityError:
                        if attempt == max_attempt:
                            raise HTTPException(
                                status_code=409,
                                detail="Conflict — could not update organization. Please choose a different name.",
                            )
                cursor = conn.execute(
                    """SELECT o.id, o.name, o.description, o.slug, o.created_at, o.updated_at,
                              COUNT(DISTINCT om.user_id) as member_count,
                              COUNT(DISTINCT v.id) as vault_count
                       FROM organizations o
                       LEFT JOIN org_members om ON o.id = om.org_id
                       LEFT JOIN vaults v ON v.org_id = o.id
                       WHERE o.id = ?
                       GROUP BY o.id""",
                    (org_id,),
                )
                row = cursor.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Organization not found")
                return {
                    "id": row[0],
                    "name": row[1],
                    "description": row[2] or "",
                    "slug": row[3],
                    "created_at": row[4],
                    "updated_at": row[5],
                    "member_count": row[6] or 0,
                    "vault_count": row[7] or 0,
                }

        return await to_thread_on_connection(db, _update_organization)
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.get("/{org_id}/members")
async def list_org_members(
    org_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
):
    """List members of an organization."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check user is member (or superadmin/admin who can see all)
        user_role = user.get("role", "")
        if user_role not in ("superadmin", "admin"):
            cursor = await to_thread_on_connection(db,
                conn.execute,
                "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
                (org_id, user["id"]),
            )
            if not await to_thread_on_connection(db, cursor.fetchone):
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: not a member of this organization",
                )

        # Fetch members
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT u.id, u.username, u.full_name, om.role, om.joined_at
               FROM org_members om JOIN users u ON om.user_id = u.id
               WHERE om.org_id = ? ORDER BY om.role DESC, u.username""",
            (org_id,),
        )
        members = []
        for row in await to_thread_on_connection(db, cursor.fetchall):
            members.append(
                {
                    "user_id": row[0],
                    "username": row[1],
                    "full_name": row[2] or "",
                    "role": row[3],
                    "joined_at": row[4],
                }
            )
        return {"members": members}
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.post("/{org_id}/members")
async def add_org_member(
    org_id: int,
    req: OrgMemberRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Add a member to organization (admin or owner only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Check target user exists and is active
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id, username, full_name FROM users WHERE id = ? AND is_active = 1",
            (req.user_id,),
        )
        target_user = await to_thread_on_connection(db, cursor.fetchone)
        if not target_user:
            raise HTTPException(
                status_code=404,
                detail="User not found or inactive",
            )

        # Only org owners can add other owners
        if req.role == "owner":
            # Check if caller is actually an owner (not just admin)
            cursor = await to_thread_on_connection(db,
                conn.execute,
                "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
                (org_id, user["id"]),
            )
            caller_role_row = await to_thread_on_connection(db, cursor.fetchone)
            if not caller_role_row or caller_role_row[0] != "owner":
                raise HTTPException(
                    status_code=403,
                    detail="Only organization owners can assign the owner role",
                )

        # Check not already member
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
            (org_id, req.user_id),
        )
        if await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(
                status_code=409,
                detail="User is already a member of this organization",
            )

        # Issue #1043 residual 1: every precondition above (caller privilege,
        # owner-assignment right, target identity, duplicate membership) was
        # read on autocommit and the INSERT committed with no re-read — a
        # caller demoted between the outer check and the write still landed
        # their mutation. One BEGIN IMMEDIATE now re-reads caller privilege
        # (first statement), the owner-assignment right, target identity and
        # duplicate membership, then INSERTs and reads the response row —
        # every refusal rolls back atomically (mirrors the #1042 pattern on
        # update_org_member_role / remove_org_member / transfer_ownership).
        def _add_member() -> dict:
            with transaction_context(conn):
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                target = conn.execute(
                    "SELECT id FROM users WHERE id = ? AND is_active = 1",
                    (req.user_id,),
                ).fetchone()
                if not target:
                    raise HTTPException(
                        status_code=404,
                        detail="User not found or inactive",
                    )
                if req.role == "owner":
                    caller_role_row = conn.execute(
                        "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
                        (org_id, user["id"]),
                    ).fetchone()
                    if not caller_role_row or caller_role_row[0] != "owner":
                        raise HTTPException(
                            status_code=403,
                            detail="Only organization owners can assign the owner role",
                        )
                if conn.execute(
                    "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
                    (org_id, req.user_id),
                ).fetchone():
                    raise HTTPException(
                        status_code=409,
                        detail="User is already a member of this organization",
                    )
                conn.execute(
                    "INSERT INTO org_members (org_id, user_id, role) VALUES (?, ?, ?)",
                    (org_id, req.user_id, req.role),
                )
                row = conn.execute(
                    """SELECT u.id, u.username, u.full_name, om.role, om.joined_at
                       FROM org_members om JOIN users u ON om.user_id = u.id
                       WHERE om.org_id = ? AND om.user_id = ?""",
                    (org_id, req.user_id),
                ).fetchone()
                return {
                    "user_id": row[0],
                    "username": row[1],
                    "full_name": row[2] or "",
                    "role": row[3],
                    "joined_at": row[4],
                }

        return await to_thread_on_connection(db, _add_member)
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


# ---------------------------------------------------------------------------
# Organization invite management
# ---------------------------------------------------------------------------


ORG_INVITE_COLUMNS = (
    "id",
    "org_id",
    "email",
    "token_hash",
    "role",
    "expires_at",
    "created_at",
    "created_by_user_id",
    "accepted_at",
    "accepted_by_user_id",
    "revoked_at",
)


def _org_invite_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Convert a selected org_invites row to named fields without mutating row_factory."""
    return dict(zip(ORG_INVITE_COLUMNS, row))


def _invite_status(invite_row: dict[str, Any]) -> str:
    """Determine invite status from a org_invites row."""
    if invite_row["accepted_at"]:
        return "accepted"
    if invite_row["revoked_at"]:
        return "revoked"
    expires_at = datetime.fromisoformat(invite_row["expires_at"])
    if expires_at < datetime.now(timezone.utc):
        return "expired"
    return "pending"


@router.post("/{org_id}/invites", status_code=201)
async def create_org_invite(
    org_id: int,
    req: OrgInviteCreateRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Create an invite for a user to join an organization (admin/owner only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Fail closed at creation time for identifiers that could never be
        # redeemed (issue #560 C24, #721 AC8): the shared helper applies the
        # exact checks resend re-asserts.
        await to_thread_on_connection(db, _assert_invite_redeemable, conn, req.email)

        # Issue #1043 residual 1: the invite INSERT above committed on
        # autocommit reads — a caller demoted between the outer privilege
        # check and the write still minted the invite. One BEGIN IMMEDIATE
        # now re-reads caller privilege and invitee redeemability, then
        # INSERTs (mirrors the #1042 pattern).
        def _create_invite() -> dict:
            with transaction_context(conn):
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                _assert_invite_redeemable(conn, req.email)
                raw_token, token_hash = _generate_invite_token()
                now = datetime.now(timezone.utc)
                expires_at = now + timedelta(days=req.expires_in_days)
                cursor = conn.execute(
                    """INSERT INTO org_invites
                       (org_id, email, token_hash, role, expires_at, created_at, created_by_user_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        org_id,
                        req.email.lower(),
                        token_hash,
                        req.role,
                        expires_at.isoformat(),
                        now.isoformat(),
                        user["id"],
                    ),
                )
                invite_id = cursor.lastrowid
                return {
                    "invite_id": invite_id,
                    "email": req.email.lower(),
                    "role": req.role,
                    "expires_at": expires_at.isoformat(),
                    "token": raw_token,
                }

        return await to_thread_on_connection(db, _create_invite)
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.post("/{org_id}/invites/{invite_id}/resend", status_code=201)
async def resend_org_invite(
    org_id: int,
    invite_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Resend an invite with a new token (admin/owner only). Invalidates old token."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Fetch existing invite
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT id, email, role, revoked_at, accepted_at
               FROM org_invites WHERE id = ? AND org_id = ?""",
            (invite_id, org_id),
        )
        invite = await to_thread_on_connection(db, cursor.fetchone)
        if not invite:
            raise HTTPException(status_code=404, detail="Invite not found")

        # Cannot resend accepted or revoked invites
        if invite[3]:  # revoked_at
            raise HTTPException(status_code=400, detail="Invite has been revoked")
        if invite[4]:  # accepted_at
            raise HTTPException(status_code=400, detail="Invite has already been accepted")

        # Re-assert the same redeemability checks creation applies (issue #721
        # AC8): an invite whose invitee has since become unable to redeem it
        # (e.g. global role dropped below member) must not be re-minted.
        await to_thread_on_connection(db, _assert_invite_redeemable, conn, invite[1])

        # Issue #1043 residual 1: the token re-mint UPDATE committed on
        # autocommit reads — a caller demoted after the outer check still
        # re-minted. One BEGIN IMMEDIATE re-reads caller privilege, the
        # invite's state and redeemability, then UPDATEs (mirrors #1042).
        def _resend_invite() -> dict:
            with transaction_context(conn):
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                current = conn.execute(
                    """SELECT id, email, role, revoked_at, accepted_at
                       FROM org_invites WHERE id = ? AND org_id = ?""",
                    (invite_id, org_id),
                ).fetchone()
                if not current:
                    raise HTTPException(status_code=404, detail="Invite not found")
                if current[3]:  # revoked_at
                    raise HTTPException(
                        status_code=400, detail="Invite has been revoked"
                    )
                if current[4]:  # accepted_at
                    raise HTTPException(
                        status_code=400, detail="Invite has already been accepted"
                    )
                _assert_invite_redeemable(conn, current[1])
                raw_token, token_hash = _generate_invite_token()
                now = datetime.now(timezone.utc)
                expires_at = now + timedelta(days=7)
                conn.execute(
                    """UPDATE org_invites
                       SET token_hash = ?, expires_at = ?, created_at = ?, created_by_user_id = ?
                       WHERE id = ?""",
                    (token_hash, expires_at.isoformat(), now.isoformat(), user["id"], invite_id),
                )
                return {
                    "invite_id": invite_id,
                    "email": current[1],
                    "role": current[2],
                    "expires_at": expires_at.isoformat(),
                    "token": raw_token,
                }

        return await to_thread_on_connection(db, _resend_invite)
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.post("/{org_id}/invites/{invite_id}/revoke")
async def revoke_org_invite(
    org_id: int,
    invite_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Revoke an invite (admin/owner only). Idempotent-ish."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Fetch existing invite
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id, revoked_at FROM org_invites WHERE id = ? AND org_id = ?",
            (invite_id, org_id),
        )
        invite = await to_thread_on_connection(db, cursor.fetchone)
        if not invite:
            raise HTTPException(status_code=404, detail="Invite not found")

        if invite[1]:  # already revoked
            raise HTTPException(status_code=400, detail="Invite has already been revoked")

        # Issue #1043 residual 1: the revoke UPDATE committed on autocommit
        # reads — a caller demoted after the outer check still revoked. One
        # BEGIN IMMEDIATE re-reads caller privilege and the invite's state,
        # then UPDATEs (mirrors #1042).
        def _revoke_invite() -> dict:
            with transaction_context(conn):
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                current = conn.execute(
                    "SELECT id, revoked_at FROM org_invites WHERE id = ? AND org_id = ?",
                    (invite_id, org_id),
                ).fetchone()
                if not current:
                    raise HTTPException(status_code=404, detail="Invite not found")
                if current[1]:  # already revoked
                    raise HTTPException(
                        status_code=400, detail="Invite has already been revoked"
                    )
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE org_invites SET revoked_at = ? WHERE id = ?",
                    (now, invite_id),
                )
                return {"message": "Invite revoked", "invite_id": invite_id}

        return await to_thread_on_connection(db, _revoke_invite)
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.get("/{org_id}/invites")
async def list_org_invites(
    org_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
):
    """List invites for an organization (admin/owner only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT id, org_id, email, token_hash, role, expires_at, created_at,
                      created_by_user_id, accepted_at, accepted_by_user_id, revoked_at
               FROM org_invites WHERE org_id = ?
               ORDER BY created_at DESC""",
            (org_id,),
        )
        invites = []
        for row in await to_thread_on_connection(db, cursor.fetchall):
            invite = _org_invite_row(row)
            invites.append(
                {
                    "id": invite["id"],
                    "email": invite["email"],
                    "role": invite["role"],
                    "status": _invite_status(invite),
                    "expires_at": invite["expires_at"],
                    "created_at": invite["created_at"],
                }
            )
        return {"invites": invites}
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.post("/invites/accept")
async def accept_org_invite(
    req: OrgInviteAcceptRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Accept an organization invite using a token.

    The authenticated user must match the invite email (prevents token theft).
    On success, creates org_members row and marks invite as accepted.
    """
    token_hash = hashlib.sha256(req.token.encode()).hexdigest()

    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Look up invite by token hash
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT id, org_id, email, role, expires_at, revoked_at,
                      accepted_at, accepted_by_user_id
               FROM org_invites WHERE token_hash = ?""",
            (token_hash,),
        )
        invite = await to_thread_on_connection(db, cursor.fetchone)
        if not invite:
            raise HTTPException(status_code=400, detail="Invalid or expired invite")

        invite_id, org_id, invite_email, role, expires_at_str, revoked_at, accepted_at, accepted_by = invite

        # Check expiry, revoked, and already-accepted — all return the same
        # generic message to prevent token-state enumeration.
        expires_at = datetime.fromisoformat(expires_at_str)
        if expires_at < datetime.now(timezone.utc) or revoked_at or accepted_at:
            raise HTTPException(status_code=400, detail="Invalid or expired invite")

        # SECURITY: invite email must match authenticated user's username
        # (users table has no email column, so we match against username;
        # usernames are unique and case-insensitive, providing equivalent security)
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT username FROM users WHERE id = ?",
            (user["id"],),
        )
        user_row = await to_thread_on_connection(db, cursor.fetchone)
        if not user_row or user_row[0].lower() != invite_email.lower():
            raise HTTPException(
                status_code=403,
                detail="Invite is not addressed to your account",
            )

        now = datetime.now(timezone.utc).isoformat()

        # Check if already a member (fast-path to avoid the atomic block for the
        # common case; the authoritative guard is the transactional INSERT below).
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
            (org_id, user["id"]),
        )
        if await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(
                status_code=409,
                detail="You are already a member of this organization",
            )

        # Atomic: membership INSERT + invite accepted_at UPDATE must be committed
        # together so a concurrent double-accept cannot leave the invite unmarked.
        # BEGIN IMMEDIATE takes the write lock; the invite's token/revoked/
        # accepted state is then re-read under it (issue #1219) before the INSERT.
        try:
            await to_thread_on_connection(db, conn.execute, "BEGIN IMMEDIATE")
            try:
                # Issue #1219: revoked_at/accepted_at were last read on an
                # autocommit connection BEFORE this transaction opened, so a
                # revoke (or accept) committing inside that window was
                # invisible here. Re-read the invite's state under this write
                # lock and refuse BEFORE minting the membership row. Same
                # generic message as the pre-transaction checks, so invite
                # state cannot be enumerated. Matching token_hash also makes a
                # resend that re-minted the token in the window invalidate
                # this (old) token.
                current = await to_thread_on_connection(db,
                    conn.execute,
                    "SELECT revoked_at, accepted_at FROM org_invites "
                    "WHERE id = ? AND token_hash = ?",
                    (invite_id, token_hash),
                )
                row = await to_thread_on_connection(db, current.fetchone)
                if not row or row[0] or row[1]:
                    # Roll back BEFORE raising so the transaction is closed
                    # before HTTPException propagates (mirrors the
                    # IntegrityError branch below).
                    await to_thread_on_connection(db, conn.rollback)
                    raise HTTPException(
                        status_code=400, detail="Invalid or expired invite"
                    )

                await to_thread_on_connection(db,
                    conn.execute,
                    "INSERT INTO org_members (org_id, user_id, role) VALUES (?, ?, ?)",
                    (org_id, user["id"], role),
                )
            except sqlite3.IntegrityError as e:
                if "UNIQUE constraint failed" in str(e):
                    # Roll back BEFORE raising so the transaction is closed before
                    # HTTPException propagates past the outer sqlite3.Error handler.
                    await to_thread_on_connection(db, conn.rollback)
                    raise HTTPException(
                        status_code=409,
                        detail="You are already a member of this organization",
                    )
                raise

            await to_thread_on_connection(db,
                conn.execute,
                """UPDATE org_invites
                   SET accepted_at = ?, accepted_by_user_id = ?
                   WHERE id = ?""",
                (now, user["id"], invite_id),
            )
            await to_thread_on_connection(db, conn.commit)
        except sqlite3.Error:
            await to_thread_on_connection(db, conn.rollback)
            raise

        # Fetch membership details
        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT u.id, u.username, u.full_name, om.role, om.joined_at
               FROM org_members om JOIN users u ON om.user_id = u.id
               WHERE om.org_id = ? AND om.user_id = ?""",
            (org_id, user["id"]),
        )
        row = await to_thread_on_connection(db, cursor.fetchone)
        return {
            "user_id": row[0],
            "username": row[1],
            "full_name": row[2] or "",
            "role": row[3],
            "joined_at": row[4],
        }
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.patch("/{org_id}/members/{member_user_id}")
@router.post("/{org_id}/members/{member_user_id}", include_in_schema=False)
async def update_org_member_role(
    org_id: int,
    member_user_id: int,
    req: OrgMemberUpdateRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Update a member's role (admin or owner only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Fetch target member's current role
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
            (org_id, member_user_id),
        )
        target_row = await to_thread_on_connection(db, cursor.fetchone)
        if not target_row:
            raise HTTPException(status_code=404, detail="Member not found")
        if target_row[0] == "owner":
            raise HTTPException(
                status_code=403,
                detail="Cannot change the role of the organization owner",
            )
        if req.role == "owner":
            raise HTTPException(
                status_code=403,
                detail="Use the ownership transfer endpoint to assign the owner role",
            )

        # Issue #1037 item 2 (plus #1036 AC3's caller family): the target-role
        # read above ran OUTSIDE any transaction and the UPDATE below was
        # un-predicated, so a transfer_ownership committing in that gap made
        # the target owner and this UPDATE silently demoted them — leaving
        # the organization with zero owners. One BEGIN IMMEDIATE now covers
        # caller-privilege and target-role re-reads, a predicated UPDATE with
        # a rowcount check, and the response read; every refusal rolls back
        # atomically (mirrors #1033's fix). This route has no superadmin
        # bypass, so the caller re-read is unconditional like its outer check.
        def _update_member_role() -> tuple:
            with transaction_context(conn):
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                role_cursor = conn.execute(
                    "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
                    (org_id, member_user_id),
                )
                target_role_now = role_cursor.fetchone()
                if target_role_now is None:
                    raise HTTPException(
                        status_code=404,
                        detail="Member not found",
                    )
                if target_role_now[0] == "owner":
                    raise HTTPException(
                        status_code=403,
                        detail="Cannot change the role of the organization owner",
                    )
                update_cursor = conn.execute(
                    "UPDATE org_members SET role = ? WHERE org_id = ? AND user_id = ? AND role != 'owner'",
                    (req.role, org_id, member_user_id),
                )
                if update_cursor.rowcount == 0:
                    raise HTTPException(
                        status_code=409,
                        detail="Could not update member role. Please try again.",
                    )
                # Response read inside the transaction: a concurrent removal
                # cannot make this row vanish mid-flight, and a vanished
                # member answers 404 instead of an unhandled error.
                resp_cursor = conn.execute(
                    """SELECT u.id, u.username, u.full_name, om.role, om.joined_at
                       FROM org_members om JOIN users u ON om.user_id = u.id
                       WHERE om.org_id = ? AND om.user_id = ?""",
                    (org_id, member_user_id),
                )
                row = resp_cursor.fetchone()
                if row is None:
                    raise HTTPException(
                        status_code=404,
                        detail="Member not found",
                    )
                return row

        row = await to_thread_on_connection(db, _update_member_role)

        return {
            "user_id": row[0],
            "username": row[1],
            "full_name": row[2] or "",
            "role": row[3],
            "joined_at": row[4],
        }
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.delete("/{org_id}/members/{member_user_id}")
async def remove_org_member(
    org_id: int,
    member_user_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Remove a member from organization (admin or owner only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check caller is admin or owner
        if not await to_thread_on_connection(db, _is_org_admin_or_owner, conn, org_id, user["id"]):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        # Check target member exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
            (org_id, member_user_id),
        )
        target_row = await to_thread_on_connection(db, cursor.fetchone)
        if not target_row:
            raise HTTPException(
                status_code=404,
                detail="Member not found in organization",
            )
        if target_row[0] == "owner":
            raise HTTPException(
                status_code=403,
                detail="Cannot remove the organization owner. Transfer ownership first.",
            )

        # Check not removing self
        if member_user_id == user.get("id"):
            raise HTTPException(
                status_code=400, detail="Cannot remove yourself from an organization"
            )

        # Delete member. Issue #1028: one BEGIN IMMEDIATE over candidate
        # discovery, the pre-state read, both DELETEs, and the ACTUAL
        # post-state re-read — removing the org row (or the group rows its
        # cleanup removes) can strip the member's only group-derived admin
        # coverage. Refusal fires only for vaults that HAD effective admins
        # (AC7), and rolls both DELETEs back.
        def _remove_member():
            with transaction_context(conn):
                # Issue #1036 item 3 (same family as the transfer windows):
                # the caller-privilege check above ran OUTSIDE this
                # transaction, so a concurrent role change demoting the
                # caller between check and BEGIN still executed their
                # removal. This route has no superadmin bypass — its outer
                # check applies to every caller — so the re-read does too.
                if not _is_org_admin_or_owner(conn, org_id, user["id"]):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                # Issue #1033: the owner refusal above read the target's
                # role BEFORE this write transaction opened, so a
                # transfer_ownership committing in that window promoted the
                # target to owner and the un-predicated DELETE below would
                # remove them — leaving the organization with zero owners.
                # BEGIN IMMEDIATE holds the write lock for the transaction's
                # duration, so this in-transaction re-read is definitive.
                role_cursor = conn.execute(
                    "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
                    (org_id, member_user_id),
                )
                target_role_now = role_cursor.fetchone()
                if target_role_now is None:
                    raise HTTPException(
                        status_code=404,
                        detail="Member not found in organization",
                    )
                if target_role_now[0] == "owner":
                    raise HTTPException(
                        status_code=403,
                        detail="Cannot remove the organization owner. Transfer ownership first.",
                    )
                candidate_vault_ids = _user_derived_admin_vault_ids(
                    conn, member_user_id
                )
                covered_before = _covered_vault_ids(conn, candidate_vault_ids)
                conn.execute(
                    "DELETE FROM org_members WHERE org_id = ? AND user_id = ?",
                    (org_id, member_user_id),
                )
                # Group membership implies organization membership: also drop the
                # member's group_members rows for this org's groups in the same
                # transaction, so the removal revokes their derived vault grants
                # (issue #721 AC2).
                conn.execute(
                    """DELETE FROM group_members
                        WHERE user_id = ?
                          AND group_id IN (SELECT id FROM groups WHERE org_id = ?)""",
                    (member_user_id, org_id),
                )
                refused_vault_ids = sorted(
                    covered_before
                    - _covered_vault_ids(conn, candidate_vault_ids)
                )
                if refused_vault_ids:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Removing this organization member would leave"
                            f" vault(s) {refused_vault_ids} without an"
                            " effective admin: each vault must keep at least"
                            " one effective admin"
                        ),
                    )

        await to_thread_on_connection(db, _remove_member)

        return {
            "message": "Member removed",
            "org_id": org_id,
            "user_id": member_user_id,
        }
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


class TransferOwnershipRequest(BaseModel):
    new_owner_user_id: int = Field(..., gt=0)


@router.post("/{org_id}/transfer-ownership")
async def transfer_ownership(
    org_id: int,
    req: TransferOwnershipRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Transfer organization ownership to another member (current owner or superadmin only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        if user.get("role") != "superadmin":
            cursor = await to_thread_on_connection(db,
                conn.execute,
                "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
                (org_id, user["id"]),
            )
            row = await to_thread_on_connection(db, cursor.fetchone)
            if not row or row[0] != "owner":
                raise HTTPException(
                    status_code=403,
                    detail="Only the organization owner or a superadmin can transfer ownership",
                )

        if req.new_owner_user_id == user.get("id"):
            raise HTTPException(status_code=400, detail="Cannot transfer ownership to yourself")

        cursor = await to_thread_on_connection(db,
            conn.execute,
            """SELECT u.id FROM users u
               JOIN org_members om ON u.id = om.user_id
               WHERE u.id = ? AND om.org_id = ? AND u.is_active = 1""",
            (req.new_owner_user_id, org_id),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(
                status_code=400,
                detail="New owner must be an active member of the organization",
            )

        # Issue #1036 AC3: the authorization reads above ran OUTSIDE the
        # write transaction, so a concurrent transfer could demote the caller
        # (authorization window) or a concurrent remove_org_member could
        # delete the new owner's member row — the unconditional demote plus
        # the un-predicated promote (matching zero rows) then left the
        # organization with ZERO owners while returning 200. Everything is
        # re-validated under BEGIN IMMEDIATE, where the write lock makes the
        # reads definitive (mirrors #1033's fix), and the promote rowcount is
        # checked so a zero-row transfer refuses and transaction_context
        # rolls the demote back.
        def _transfer_ownership() -> None:
            with transaction_context(conn):
                if user.get("role") != "superadmin":
                    caller_cursor = conn.execute(
                        "SELECT role FROM org_members WHERE org_id = ? AND user_id = ?",
                        (org_id, user["id"]),
                    )
                    caller_row = caller_cursor.fetchone()
                    if not caller_row or caller_row[0] != "owner":
                        raise HTTPException(
                            status_code=403,
                            detail="Only the organization owner or a superadmin can transfer ownership",
                        )
                member_cursor = conn.execute(
                    """SELECT u.id FROM users u
                       JOIN org_members om ON u.id = om.user_id
                       WHERE u.id = ? AND om.org_id = ? AND u.is_active = 1""",
                    (req.new_owner_user_id, org_id),
                )
                if not member_cursor.fetchone():
                    raise HTTPException(
                        status_code=400,
                        detail="New owner must be an active member of the organization",
                    )
                conn.execute(
                    "UPDATE org_members SET role = 'admin' WHERE org_id = ? AND role = 'owner'",
                    (org_id,),
                )
                promote_cursor = conn.execute(
                    "UPDATE org_members SET role = 'owner' WHERE org_id = ? AND user_id = ?",
                    (org_id, req.new_owner_user_id),
                )
                if promote_cursor.rowcount == 0:
                    raise HTTPException(
                        status_code=409,
                        detail="Could not transfer ownership. Please try again.",
                    )

        try:
            await to_thread_on_connection(db, _transfer_ownership)
        except sqlite3.Error:
            raise HTTPException(status_code=500, detail="Failed to transfer ownership")

        return {
            "message": "Ownership transferred successfully",
            "org_id": org_id,
            "new_owner_user_id": req.new_owner_user_id,
        }
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.delete("/{org_id}")
async def delete_organization(
    org_id: int,
    user: dict = Depends(require_role("superadmin")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Delete organization and all associated data (superadmin only)."""
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check organization exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT 1 FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Delete organization (FK cascades handle org_members, groups, group_members,
        # and vault_group_access). Issue #1028: one BEGIN IMMEDIATE over candidate
        # discovery, the pre-state read, the cascade DELETE, and the ACTUAL
        # post-state re-read — the cascade can strip every org group's admin
        # grants at once, orphaning vaults whose only coverage ran through them
        # (vaults.org_id carries no FK, so vault rows survive with a dangling
        # org_id). Refusal fires only for vaults that HAD effective admins (AC7).
        def _delete_organization():
            with transaction_context(conn):
                candidate_vault_ids = _org_group_admin_grant_vault_ids(conn, org_id)
                covered_before = _covered_vault_ids(conn, candidate_vault_ids)
                conn.execute(
                    "DELETE FROM organizations WHERE id = ?",
                    (org_id,),
                )
                refused_vault_ids = sorted(
                    covered_before
                    - _covered_vault_ids(conn, candidate_vault_ids)
                )
                if refused_vault_ids:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Deleting this organization would leave vault(s)"
                            f" {refused_vault_ids} without an effective admin:"
                            " each vault must keep at least one effective admin"
                        ),
                    )

        await to_thread_on_connection(db, _delete_organization)

        return {
            "message": "Organization deleted",
            "org_id": org_id,
        }
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


# ---------------------------------------------------------------------------
# Prompt override management (FR-007 part 2)
# ---------------------------------------------------------------------------


class PromptOverrideSetRequest(BaseModel):
    """Request body for setting an org's prompt version override."""

    version: str = Field(..., min_length=1, description="Prompt version to use for this org")


class PromptOverrideResponse(BaseModel):
    """Response containing the effective prompt version for an org."""

    version: str
    content: str
    is_override: bool  # True if org has an override; False if using global active
    org_id: int
    # #1394: contract warning for the org's OVERRIDE content (PUT/GET); None
    # when the content is complete or no override is set (DELETE, global).
    warning: str | None = None


@router.put("/{org_id}/prompt-override")
async def set_prompt_override(
    org_id: int,
    req: PromptOverrideSetRequest,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Set (or update) an organization's prompt version override.

    Only org admins and owners may set the override. The specified version
    must exist (404 if not). Returns the effective version (which may be
    the global active if no override is set).
    """
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check org exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Authz: caller must be org admin or owner (superadmin bypasses this check)
        if user.get("role") != "superadmin" and not await to_thread_on_connection(db,
            _is_org_admin_or_owner, conn, org_id, user["id"]
        ):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        from app.services.prompt_builder import prompt_contract_warning
        from app.services.prompt_store import PromptVersionStore

        # Issue #1043 residual 1: the override upsert used to run on
        # autocommit reads — a caller demoted after the outer check still
        # landed their override. One BEGIN IMMEDIATE re-reads caller
        # privilege (superadmin bypass preserved, as the outer check) and
        # upserts with the store's caller-owned-transaction mode (commit=
        # False: the route's transaction owns durability) — mirrors #1042.
        def _set_override() -> None:
            with transaction_context(conn):
                if user.get("role") != "superadmin" and not _is_org_admin_or_owner(
                    conn, org_id, user["id"]
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                store = PromptVersionStore(conn)
                try:
                    store.set_org_override(
                        org_id, req.version, str(user["id"]), commit=False
                    )
                except ValueError as e:
                    raise HTTPException(status_code=404, detail=str(e))

        await to_thread_on_connection(db, _set_override)

        store = PromptVersionStore(conn)
        # Return the effective version
        effective = await to_thread_on_connection(db, store.resolve_for_org, org_id)
        is_override = (await to_thread_on_connection(db, store.get_for_org, org_id)) is not None

        return PromptOverrideResponse(
            version=effective.version,
            content=effective.content,
            is_override=is_override,
            org_id=org_id,
            warning=prompt_contract_warning(effective.content) if is_override else None,
        )
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.delete("/{org_id}/prompt-override")
async def clear_prompt_override(
    org_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Clear an organization's prompt version override.

    Only org admins and owners may clear the override. After clearing,
    the org uses the global active version. Returns the global active version.
    """
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check org exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Authz: caller must be org admin or owner (superadmin bypasses this check)
        if user.get("role") != "superadmin" and not await to_thread_on_connection(db,
            _is_org_admin_or_owner, conn, org_id, user["id"]
        ):
            raise HTTPException(
                status_code=403,
                detail="Insufficient privileges. Organization admin or owner required",
            )

        from app.services.prompt_store import PromptVersionStore

        # Issue #1043 residual 1: same in-transaction re-validation as
        # set_prompt_override — the DELETE used to run on autocommit reads.
        def _clear_override() -> None:
            with transaction_context(conn):
                if user.get("role") != "superadmin" and not _is_org_admin_or_owner(
                    conn, org_id, user["id"]
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient privileges. Organization admin or owner required",
                    )
                PromptVersionStore(conn).clear_org_override(org_id, commit=False)

        await to_thread_on_connection(db, _clear_override)

        store = PromptVersionStore(conn)
        # Return the effective version (now the global active)
        effective = await to_thread_on_connection(db, store.resolve_for_org, org_id)
        if effective is None:
            raise HTTPException(
                status_code=404,
                detail="No prompt version is currently active globally",
            )
        return PromptOverrideResponse(
            version=effective.version,
            content=effective.content,
            is_override=False,
            org_id=org_id,
        )
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)


@router.get("/{org_id}/prompt-override")
async def get_prompt_override(
    org_id: int,
    user: dict = Depends(require_role("member")),
    db: sqlite3.Connection = Depends(get_db),
):
    """Get the effective prompt version for an org (override or global active).

    Does not require org admin/owner — any org member can read the effective version.
    """
    conn = db  # request-scoped Depends(get_db) connection (#798 AC4)
    try:
        # Check org exists
        cursor = await to_thread_on_connection(db,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (org_id,),
        )
        if not await to_thread_on_connection(db, cursor.fetchone):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Check user is member of org (or superadmin/admin who can see all)
        user_role = user.get("role", "")
        if user_role not in ("superadmin", "admin"):
            cursor = await to_thread_on_connection(db,
                conn.execute,
                "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
                (org_id, user["id"]),
            )
            if not await to_thread_on_connection(db, cursor.fetchone):
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: not a member of this organization",
                )

        from app.services.prompt_builder import prompt_contract_warning
        from app.services.prompt_store import PromptVersionStore

        store = PromptVersionStore(conn)
        is_override = (await to_thread_on_connection(db, store.get_for_org, org_id)) is not None
        effective = await to_thread_on_connection(db, store.resolve_for_org, org_id)
        if effective is None:
            raise HTTPException(
                status_code=404,
                detail="No prompt version is currently active globally",
            )
        return PromptOverrideResponse(
            version=effective.version,
            content=effective.content,
            is_override=is_override,
            org_id=org_id,
            warning=prompt_contract_warning(effective.content) if is_override else None,
        )
    finally:
        pass  # conn is the request-scoped Depends(get_db) connection;
        # the dependency releases it (#798 AC4)
