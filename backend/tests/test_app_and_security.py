"""Comprehensive application & security test suite for Jira Clone.

Uses an isolated temporary SQLite database with PRAGMA foreign_keys=ON so that
SQL Server / relational FK constraints are faithfully enforced during tests.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from starlette.websockets import WebSocketDisconnect

# ---------------------------------------------------------------------------
# Configure isolated environment BEFORE importing app modules
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

_TMP_DIR = Path(tempfile.mkdtemp(prefix="jira_clone_test_"))
_DB_PATH = _TMP_DIR / "test.db"
os.environ["CUSTOM_DATABASE_URL"] = f"sqlite:///{_DB_PATH.as_posix()}"
os.environ["SECRET_KEY"] = "test-secret-key-for-automated-tests-only"

# Switch cwd into temp dir so StaticFiles("uploads") and os.getcwd()/uploads
# never pollute the repository working tree.
_ORIGINAL_CWD = Path.cwd()
os.chdir(_TMP_DIR)

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, get_password_hash  # noqa: E402
from app.main import _auto_migrate_and_seed, app  # noqa: E402
from app.models.agenda import Agenda  # noqa: E402
from app.models.board import Board, BoardColumn  # noqa: E402
from app.models.issue import Comment, Issue, Label  # noqa: E402
from app.models.mom import Mom  # noqa: E402
from app.models.notification import Notification  # noqa: E402
from app.models.project import Project, ProjectMember  # noqa: E402
from app.models.sprint import Sprint  # noqa: E402
from app.models.todo import Todo  # noqa: E402
from app.models.user import User  # noqa: E402


@event.listens_for(engine, "connect")
def _enable_sqlite_fks(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def _cleanup_tmp():
    os.chdir(_ORIGINAL_CWD)
    try:
        engine.dispose()
    except Exception:
        pass
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_tmp)

# Minimal valid 1x1 PNG bytes
VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _auth_header(user: User) -> Dict[str, str]:
    token = create_access_token(data={"sub": str(user.id)})
    return {"Authorization": f"Bearer {token}"}


def _create_user(
    db,
    username: str,
    email: str,
    role: str = "member",
    password: str = "secret123",
    is_active: bool = True,
) -> User:
    user = User(
        username=username,
        email=email,
        full_name=f"User {username}",
        role=role,
        hashed_password=get_password_hash(password),
        is_active=is_active,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _create_project_with_board(db, owner: User, key: str, name: str = "Project") -> tuple[Project, Board]:
    project = Project(name=name, key=key, owner_id=owner.id, sdlc_type="scrum")
    db.add(project)
    db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=owner.id, role="admin"))
    board = Board(name=f"{name} Board", project_id=project.id)
    db.add(board)
    db.flush()
    db.add(BoardColumn(board_id=board.id, name="To Do", position=0, color="#64748b"))
    db.add(BoardColumn(board_id=board.id, name="Done", position=1, color="#16a34a"))
    db.commit()
    db.refresh(project)
    db.refresh(board)
    return project, board


@pytest.fixture(autouse=True)
def reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    # Clean uploads dir inside tmpdir between tests
    uploads_dir = _TMP_DIR / "uploads"
    if uploads_dir.exists():
        shutil.rmtree(uploads_dir, ignore_errors=True)
    (uploads_dir / "avatars").mkdir(parents=True, exist_ok=True)
    yield


@pytest.fixture
def db() -> Generator:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


# ===========================================================================
# 1. Auth & Privilege Escalation
# ===========================================================================
def test_register_cannot_escalate_role(client: TestClient):
    r1 = client.post(
        "/api/auth/register",
        json={
            "email": "evil_admin@example.com",
            "username": "evil_admin",
            "full_name": "Evil Admin",
            "password": "password123",
            "role": "super_admin",
        },
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["role"] == "member"

    r2 = client.post(
        "/api/auth/register",
        json={
            "email": "evil_pm@example.com",
            "username": "evil_pm",
            "full_name": "Evil PM",
            "password": "password123",
            "role": "pm",
        },
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["role"] == "member"


def test_register_rejects_short_password(client: TestClient):
    r = client.post(
        "/api/auth/register",
        json={
            "email": "short@example.com",
            "username": "shortpw",
            "full_name": "Short PW",
            "password": "123",
        },
    )
    assert r.status_code in (400, 422), r.text


def test_change_password_rejects_short_password(client: TestClient, db):
    user = _create_user(db, "alice", "alice@example.com")
    r = client.put(
        "/api/auth/me/password",
        headers=_auth_header(user),
        json={"current_password": "secret123", "new_password": "12"},
    )
    assert r.status_code in (400, 422), r.text


def test_inactive_user_blocked_login_api_and_ws(client: TestClient, db):
    user = _create_user(db, "banned", "banned@example.com", is_active=False)

    r_login = client.post(
        "/api/auth/login",
        json={"identifier": "banned", "password": "secret123"},
    )
    assert r_login.status_code == 403, f"Expected 403 for inactive login, got {r_login.status_code}: {r_login.text}"

    token = create_access_token(data={"sub": str(user.id)})
    r_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r_me.status_code in (401, 403), f"Expected 401/403 for inactive token, got {r_me.status_code}"

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/api/ws/notifications?token={token}") as ws:
            ws.receive_text()
    assert exc_info.value.code == 4001


def test_malformed_jwt_sub_returns_401(client: TestClient):
    bad_token = create_access_token(data={"sub": "not-an-integer"})
    r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad_token}"})
    assert r.status_code == 401, f"Expected 401, got {r.status_code}: {r.text}"


def test_update_me_rejects_malicious_avatar_url(client: TestClient, db):
    user = _create_user(db, "alice", "alice@example.com")
    for bad_url in ("javascript:alert(1)", "/uploads/other_file.txt", "https://evil.example/x.png"):
        r = client.put(
            "/api/auth/me",
            headers=_auth_header(user),
            json={"avatar_url": bad_url},
        )
        assert r.status_code == 400, f"Expected 400 for avatar_url={bad_url}, got {r.status_code}"


# ===========================================================================
# 2. CORS & Security Headers
# ===========================================================================
def test_cors_blocks_arbitrary_origin(client: TestClient):
    r = client.get("/api/health", headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") != "https://evil.example.com"


def test_cors_allows_localhost_5173(client: TestClient):
    r = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_security_headers_present(client: TestClient, db):
    r = client.get("/api/health")
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"

    user = _create_user(db, "uploader", "uploader@example.com")
    up = client.post(
        "/api/upload",
        headers=_auth_header(user),
        files={"file": ("sample.png", VALID_PNG_BYTES, "image/png")},
    )
    assert up.status_code == 201, up.text
    file_url = up.json()["url"]
    dl = client.get(file_url)
    assert dl.status_code == 200
    assert dl.headers.get("x-content-type-options") == "nosniff"
    csp = dl.headers.get("content-security-policy", "")
    assert "sandbox" in csp.lower(), f"Expected CSP sandbox header on /uploads, got: {csp!r}"


# ===========================================================================
# 3. File Upload & Avatar Security
# ===========================================================================
@pytest.mark.parametrize(
    "filename,content,content_type",
    [
        ("xss.html", b"<script>alert(1)</script>", "text/html"),
        ("xss.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml"),
        ("evil.js", b"alert(1)", "application/javascript"),
        ("dropper.exe", b"MZ\x90\x00", "application/octet-stream"),
    ],
)
def test_upload_blocks_dangerous_extensions(client: TestClient, db, filename, content, content_type):
    user = _create_user(db, "u1", "u1@example.com")
    r = client.post(
        "/api/upload",
        headers=_auth_header(user),
        files={"file": (filename, content, content_type)},
    )
    assert r.status_code == 400, f"Expected 400 for {filename}, got {r.status_code}: {r.text}"


def test_upload_allows_valid_png_and_pdf(client: TestClient, db):
    user = _create_user(db, "u1", "u1@example.com")
    for filename, content, ctype in [
        ("ok.png", VALID_PNG_BYTES, "image/png"),
        ("doc.pdf", VALID_PDF_BYTES, "application/pdf"),
    ]:
        r = client.post(
            "/api/upload",
            headers=_auth_header(user),
            files={"file": (filename, content, ctype)},
        )
        assert r.status_code == 201, r.text
        assert r.json()["url"].startswith("/uploads/")


@pytest.mark.parametrize(
    "filename,content",
    [
        ("fake.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"),
        ("fake.html", b"<html><script>alert(1)</script></html>"),
    ],
)
def test_avatar_upload_blocks_spoofed_images(client: TestClient, db, filename, content):
    user = _create_user(db, "u1", "u1@example.com")
    r = client.post(
        "/api/users/me/avatar",
        headers=_auth_header(user),
        files={"file": (filename, content, "image/png")},
    )
    assert r.status_code == 400, f"Expected 400 for spoofed {filename}, got {r.status_code}"


def test_avatar_upload_valid_and_does_not_delete_other_files(client: TestClient, db):
    user = _create_user(db, "u1", "u1@example.com")
    # Place a victim file in uploads/
    victim_file = _TMP_DIR / "uploads" / "victim_doc.txt"
    victim_file.write_text("do not delete")

    # Simulate legacy/tainted avatar_url pointing at victim file
    user.avatar_url = "/uploads/victim_doc.txt"
    db.commit()

    r = client.post(
        "/api/users/me/avatar",
        headers=_auth_header(user),
        files={"file": ("me.png", VALID_PNG_BYTES, "image/png")},
    )
    assert r.status_code == 200, r.text
    url = r.json()["avatar_url"]
    assert url.startswith(f"/uploads/avatars/avatar_{user.id}_") and url.endswith(".png")
    assert victim_file.exists(), "Avatar upload deleted an unrelated file in uploads/!"


# ===========================================================================
# 4. BOLA / IDOR — Projects, Boards, Sprints
# ===========================================================================
def test_projects_boards_sprints_access_control(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    member = _create_user(db, "member", "member@example.com", role="member")
    outsider = _create_user(db, "outsider", "outsider@example.com", role="member")

    project, board = _create_project_with_board(db, owner, "PRJ")
    col = db.query(BoardColumn).filter(BoardColumn.board_id == board.id).first()
    db.add(ProjectMember(project_id=project.id, user_id=member.id, role="member"))
    sprint = Sprint(project_id=project.id, name="Sprint 1", status="planned")
    db.add(sprint)
    db.commit()
    db.refresh(sprint)

    # Outsider blocked from project & members
    assert client.get(f"/api/projects/{project.id}", headers=_auth_header(outsider)).status_code == 403
    assert client.get(f"/api/projects/{project.id}/members", headers=_auth_header(outsider)).status_code == 403
    assert client.post(
        f"/api/projects/{project.id}/members",
        headers=_auth_header(outsider),
        json={"user_id": outsider.id, "role": "admin"},
    ).status_code == 403
    assert client.delete(
        f"/api/projects/{project.id}/members/{member.id}",
        headers=_auth_header(outsider),
    ).status_code == 403

    # Outsider blocked from boards
    assert client.get(f"/api/boards/project/{project.id}", headers=_auth_header(outsider)).status_code == 403
    assert client.get(f"/api/boards/{board.id}", headers=_auth_header(outsider)).status_code == 403
    assert client.post(
        f"/api/boards/{board.id}/columns",
        headers=_auth_header(outsider),
        json={"name": "Hacked"},
    ).status_code == 403
    assert client.delete(f"/api/boards/columns/{col.id}", headers=_auth_header(outsider)).status_code == 403

    # Regular member blocked from mutating board columns
    assert client.post(
        f"/api/boards/{board.id}/columns",
        headers=_auth_header(member),
        json={"name": "MemberCol"},
    ).status_code == 403
    assert client.delete(f"/api/boards/columns/{col.id}", headers=_auth_header(member)).status_code == 403

    # Outsider & regular member blocked from mutating sprints; outsider blocked from listing
    assert client.get(f"/api/sprints/project/{project.id}", headers=_auth_header(outsider)).status_code == 403
    for u in (outsider, member):
        assert client.post(
            "/api/sprints",
            headers=_auth_header(u),
            json={"name": "S2", "project_id": project.id},
        ).status_code == 403
        assert client.put(
            f"/api/sprints/{sprint.id}",
            headers=_auth_header(u),
            json={"name": "Hijacked"},
        ).status_code == 403
        assert client.delete(f"/api/sprints/{sprint.id}", headers=_auth_header(u)).status_code == 403

    # Owner CAN still access and manage
    assert client.get(f"/api/projects/{project.id}", headers=_auth_header(owner)).status_code == 200
    assert client.get(f"/api/boards/{board.id}", headers=_auth_header(owner)).status_code == 200
    assert client.get(f"/api/sprints/project/{project.id}", headers=_auth_header(owner)).status_code == 200


# ===========================================================================
# 5. BOLA / IDOR — Issues, Comments, Labels
# ===========================================================================
def test_issues_comments_labels_access_control_and_validation(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    member = _create_user(db, "member", "member@example.com", role="member")
    outsider = _create_user(db, "outsider", "outsider@example.com", role="member")

    p1, _ = _create_project_with_board(db, owner, "P1")
    p2, _ = _create_project_with_board(db, owner, "P2")
    db.add(ProjectMember(project_id=p1.id, user_id=member.id, role="member"))
    p2_sprint = Sprint(project_id=p2.id, name="Other Sprint", status="planned")
    db.add(p2_sprint)
    issue = Issue(
        title="Task 1",
        issue_key="P1-1",
        project_id=p1.id,
        reporter_id=owner.id,
        status="todo",
    )
    label = Label(name="bug", color="#ef4444", project_id=p1.id)
    db.add_all([issue, label])
    db.flush()
    comment = Comment(content="hello", issue_id=issue.id, author_id=owner.id)
    db.add(comment)
    db.commit()
    db.refresh(issue)
    db.refresh(comment)
    db.refresh(label)
    db.refresh(p2_sprint)

    # Outsider blocked across issues, comments, labels
    assert client.post(
        "/api/issues",
        headers=_auth_header(outsider),
        json={"title": "X", "project_id": p1.id},
    ).status_code == 403
    assert client.put(
        f"/api/issues/{issue.id}",
        headers=_auth_header(outsider),
        json={"title": "X"},
    ).status_code == 403
    assert client.put(
        f"/api/issues/{issue.id}/move",
        headers=_auth_header(outsider),
        json={"status": "todo", "position": 0},
    ).status_code == 403
    assert client.delete(f"/api/issues/{issue.id}", headers=_auth_header(outsider)).status_code == 403
    assert client.get(f"/api/issues/{issue.id}/comments", headers=_auth_header(outsider)).status_code == 403
    assert client.post(
        f"/api/issues/{issue.id}/comments",
        headers=_auth_header(outsider),
        json={"content": "spam"},
    ).status_code == 403
    assert client.delete(f"/api/issues/comments/{comment.id}", headers=_auth_header(outsider)).status_code == 403
    assert client.get(f"/api/issues/labels/project/{p1.id}", headers=_auth_header(outsider)).status_code == 403
    assert client.post(
        "/api/issues/labels",
        headers=_auth_header(outsider),
        json={"name": "hack", "project_id": p1.id},
    ).status_code == 403
    assert client.delete(f"/api/issues/labels/{label.id}", headers=_auth_header(outsider)).status_code == 403

    # Regular member cannot hijack reporter_id
    r_hijack = client.put(
        f"/api/issues/{issue.id}",
        headers=_auth_header(member),
        json={"reporter_id": member.id},
    )
    db.refresh(issue)
    assert issue.reporter_id == owner.id or r_hijack.status_code == 403

    # Self-parent cycle rejected
    r_cycle = client.put(
        f"/api/issues/{issue.id}",
        headers=_auth_header(owner),
        json={"parent_id": issue.id},
    )
    assert r_cycle.status_code == 400, r_cycle.text

    # Cross-project sprint_id rejected
    r_cross_create = client.post(
        "/api/issues",
        headers=_auth_header(owner),
        json={"title": "Bad Sprint", "project_id": p1.id, "sprint_id": p2_sprint.id},
    )
    assert r_cross_create.status_code == 400, r_cross_create.text
    r_cross_update = client.put(
        f"/api/issues/{issue.id}",
        headers=_auth_header(owner),
        json={"sprint_id": p2_sprint.id},
    )
    assert r_cross_update.status_code == 400, r_cross_update.text

    # Dangerous comment attachment_url rejected
    r_bad_att = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=_auth_header(owner),
        json={"content": "check", "attachment_url": "javascript:alert(1)"},
    )
    assert r_bad_att.status_code == 400, r_bad_att.text


# ===========================================================================
# 6. Cross-Project PM Bypass & ISTD Restrictions
# ===========================================================================
def test_cross_project_pm_cannot_edit_other_projects_mom_or_agenda(client: TestClient, db):
    pm_a = _create_user(db, "pm_a", "pma@example.com", role="pm")
    pm_b = _create_user(db, "pm_b", "pmb@example.com", role="pm")
    p_a, _ = _create_project_with_board(db, pm_a, "PA")
    p_b, _ = _create_project_with_board(db, pm_b, "PB")

    mom_b = Mom(project_id=p_b.id, created_by_id=pm_b.id, title="MoM B", meeting_date=date.today())
    agenda_b = Agenda(
        project_id=p_b.id,
        created_by_id=pm_b.id,
        title="Agenda B",
        event_date=date.today() + timedelta(days=1),
    )
    db.add_all([mom_b, agenda_b])
    db.commit()
    db.refresh(mom_b)
    db.refresh(agenda_b)

    assert client.put(f"/api/moms/{mom_b.id}", headers=_auth_header(pm_a), json={"title": "Hacked"}).status_code == 403
    assert client.delete(f"/api/moms/{mom_b.id}", headers=_auth_header(pm_a)).status_code == 403
    assert client.put(
        f"/api/agendas/{agenda_b.id}", headers=_auth_header(pm_a), json={"title": "Hacked"}
    ).status_code == 403
    assert client.delete(f"/api/agendas/{agenda_b.id}", headers=_auth_header(pm_a)).status_code == 403

    # Moving own MoM into project user is not a member of must fail
    mom_a = Mom(project_id=p_a.id, created_by_id=pm_a.id, title="MoM A", meeting_date=date.today())
    db.add(mom_a)
    db.commit()
    db.refresh(mom_a)
    assert client.put(
        f"/api/moms/{mom_a.id}", headers=_auth_header(pm_a), json={"project_id": p_b.id}
    ).status_code == 403


def test_istd_role_restrictions_and_allowed_flows(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    istd = _create_user(db, "istd", "istd@example.com", role="istd")
    project, _ = _create_project_with_board(db, owner, "ISTD")
    db.add(ProjectMember(project_id=project.id, user_id=istd.id, role="member"))
    db.commit()

    # Forbidden areas for ISTD
    assert client.get("/api/agendas", headers=_auth_header(istd)).status_code == 403
    assert client.get("/api/todos", headers=_auth_header(istd)).status_code == 403
    assert client.get(f"/api/sprints/project/{project.id}", headers=_auth_header(istd)).status_code == 403
    assert client.get(f"/api/issues/backlog/{project.id}", headers=_auth_header(istd)).status_code == 403

    # Allowed areas: assigned project board/issues & own MoMs
    assert client.get(f"/api/issues/project/{project.id}", headers=_auth_header(istd)).status_code == 200
    r_issue = client.post(
        "/api/issues",
        headers=_auth_header(istd),
        json={"title": "ISTD Task", "project_id": project.id},
    )
    assert r_issue.status_code == 201, r_issue.text
    r_mom = client.post(
        "/api/moms",
        headers=_auth_header(istd),
        json={"project_id": project.id, "title": "ISTD MoM", "meeting_date": str(date.today())},
    )
    assert r_mom.status_code == 201, r_mom.text


# ===========================================================================
# 7. Admin Controls & Notification Limits
# ===========================================================================
def test_admin_cannot_self_deactivate_or_demote(client: TestClient, db):
    admin = _create_user(db, "sa", "sa@example.com", role="super_admin")
    assert client.put(
        f"/api/admin/users/{admin.id}/status",
        headers=_auth_header(admin),
        json={"is_active": False},
    ).status_code == 400
    assert client.put(
        f"/api/admin/users/{admin.id}/role",
        headers=_auth_header(admin),
        json={"role": "member"},
    ).status_code == 400


def test_notifications_limit_clamped(client: TestClient, db):
    user = _create_user(db, "u1", "u1@example.com")
    r = client.get("/api/notifications?limit=10000", headers=_auth_header(user))
    assert r.status_code == 422, f"Expected 422 for limit=10000, got {r.status_code}"


# ===========================================================================
# 8. Application Functional Bugs
# ===========================================================================
def test_auto_migrate_and_seed_adds_cancelled_column_cleanly(db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    _, board = _create_project_with_board(db, owner, "MIG")

    _auto_migrate_and_seed()

    db.expire_all()
    cols = db.query(BoardColumn).filter(BoardColumn.board_id == board.id).all()
    col_names = {c.name for c in cols}
    assert "Cancelled" in col_names, f"Expected 'Cancelled' column to be auto-added, got {col_names}"


def test_delete_project_with_related_records(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    member = _create_user(db, "member", "member@example.com", role="member")
    project, _ = _create_project_with_board(db, owner, "DEL")
    db.add(ProjectMember(project_id=project.id, user_id=member.id, role="member"))

    parent_issue = Issue(title="Parent", issue_key="DEL-1", project_id=project.id, reporter_id=owner.id)
    db.add(parent_issue)
    db.flush()
    child_issue = Issue(
        title="Child",
        issue_key="DEL-2",
        project_id=project.id,
        reporter_id=member.id,
        parent_id=parent_issue.id,
    )
    db.add(child_issue)
    db.flush()
    db.add(Comment(content="c", issue_id=child_issue.id, author_id=member.id))
    db.add(
        Notification(
            user_id=member.id,
            sender_id=owner.id,
            issue_id=parent_issue.id,
            type="task_assigned",
            title="t",
            message="m",
        )
    )
    db.add(Mom(project_id=project.id, created_by_id=owner.id, title="m", meeting_date=date.today()))
    agenda = Agenda(
        project_id=project.id,
        created_by_id=owner.id,
        pic_id=member.id,
        title="a",
        event_date=date.today() + timedelta(days=1),
    )
    agenda.pics = [member]
    db.add(agenda)
    db.commit()

    r = client.delete(f"/api/projects/{project.id}", headers=_auth_header(owner))
    assert r.status_code == 204, f"Expected 204 deleting project with children, got {r.status_code}: {r.text}"


def test_delete_sprint_detaches_issues(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    project, _ = _create_project_with_board(db, owner, "SPR")
    sprint = Sprint(project_id=project.id, name="Sprint 1", status="planned")
    db.add(sprint)
    db.flush()
    issue = Issue(title="Task", issue_key="SPR-1", project_id=project.id, sprint_id=sprint.id, reporter_id=owner.id)
    db.add(issue)
    db.commit()
    db.refresh(sprint)
    db.refresh(issue)

    r = client.delete(f"/api/sprints/{sprint.id}", headers=_auth_header(owner))
    assert r.status_code == 204, f"Expected 204 deleting sprint, got {r.status_code}: {r.text}"
    db.refresh(issue)
    assert issue.sprint_id is None


def test_activate_sprint_does_not_reset_completed_sprint(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    project, _ = _create_project_with_board(db, owner, "ACT")
    s1 = Sprint(project_id=project.id, name="Sprint 1", status="completed", is_active=False)
    s2 = Sprint(project_id=project.id, name="Sprint 2", status="planned", is_active=False)
    db.add_all([s1, s2])
    db.commit()
    db.refresh(s1)
    db.refresh(s2)

    r = client.put(f"/api/sprints/{s2.id}", headers=_auth_header(owner), json={"status": "active"})
    assert r.status_code == 200, r.text
    db.refresh(s1)
    db.refresh(s2)
    assert s2.status == "active" and s2.is_active is True
    assert s1.status == "completed", f"Completed sprint was overwritten to {s1.status!r}!"


def test_admin_delete_user_handles_relations_and_owned_projects(client: TestClient, db):
    admin = _create_user(db, "sa", "sa@example.com", role="super_admin")
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    target = _create_user(db, "target", "target@example.com", role="member")

    project, _ = _create_project_with_board(db, owner, "USR")
    db.add(ProjectMember(project_id=project.id, user_id=target.id, role="member"))
    issue = Issue(
        title="Task",
        issue_key="USR-1",
        project_id=project.id,
        reporter_id=owner.id,
        raised_by_id=target.id,
    )
    db.add(issue)
    db.flush()
    db.add(Comment(content="hi", issue_id=issue.id, author_id=target.id))
    db.add(Todo(user_id=target.id, title="my todo"))
    db.add(
        Notification(
            user_id=target.id,
            sender_id=owner.id,
            issue_id=issue.id,
            type="task_assigned",
            title="t",
            message="m",
        )
    )
    db.add(
        Notification(
            user_id=owner.id,
            sender_id=target.id,
            issue_id=issue.id,
            type="comment_mention",
            title="t",
            message="m",
        )
    )
    db.add(Mom(project_id=project.id, created_by_id=target.id, title="m", meeting_date=date.today()))
    agenda = Agenda(
        project_id=project.id,
        created_by_id=target.id,
        pic_id=target.id,
        title="a",
        event_date=date.today() + timedelta(days=1),
    )
    agenda.pics = [target]
    db.add(agenda)
    db.commit()

    # Deleting a user who owns a project should return 400 (not 500)
    r_owner = client.delete(f"/api/admin/users/{owner.id}", headers=_auth_header(admin))
    assert r_owner.status_code == 400, f"Expected 400 deleting project owner, got {r_owner.status_code}"

    # Deleting a regular user with related notifications/moms/agendas/raised issues must succeed
    r_target = client.delete(f"/api/admin/users/{target.id}", headers=_auth_header(admin))
    assert r_target.status_code == 200, f"Expected 200 deleting target user, got {r_target.status_code}: {r_target.text}"


def test_update_agenda_preserves_pic_id_when_pic_ids_provided(client: TestClient, db):
    owner = _create_user(db, "owner", "owner@example.com", role="pm")
    member = _create_user(db, "member", "member@example.com", role="member")
    project, _ = _create_project_with_board(db, owner, "AGD")
    db.add(ProjectMember(project_id=project.id, user_id=member.id, role="member"))
    agenda = Agenda(
        project_id=project.id,
        created_by_id=owner.id,
        title="Kickoff",
        event_date=date.today() + timedelta(days=1),
    )
    db.add(agenda)
    db.commit()
    db.refresh(agenda)

    r = client.put(
        f"/api/agendas/{agenda.id}",
        headers=_auth_header(owner),
        json={"pic_ids": [member.id], "pic_id": None},
    )
    assert r.status_code == 200, r.text
    assert r.json()["pic_id"] == member.id, f"Expected pic_id={member.id}, got {r.json()['pic_id']}"


# ===========================================================================
# 9. Static / Config / Frontend Checks
# ===========================================================================
def test_docker_compose_has_no_hardcoded_secrets():
    content = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "PasswordKamu123!" not in content
    assert "your-super-secret-key-change-in-production" not in content
    assert "43.157.212.14" not in content


def test_nginx_conf_has_security_headers_and_body_limit():
    content = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert "X-Content-Type-Options" in content
    assert "X-Frame-Options" in content
    assert "client_max_body_size" in content


def test_excel_export_sanitizes_formula_injection():
    content = (REPO_ROOT / "frontend" / "src" / "utils" / "excelExport.js").read_text(encoding="utf-8")
    # Look for explicit neutralization of spreadsheet formula prefixes (=, +, -, @)
    has_sanitizer = any(token in content for token in ("^[=+\\-@]", "/^[=+\\-@", "sanitizeExcel", "escapeFormula", "neutralize"))
    assert has_sanitizer, "excelExport.js does not sanitize formula injection prefixes (=, +, -, @)"


def test_api_index_avoids_login_redirect_loop():
    content = (REPO_ROOT / "frontend" / "src" / "api" / "index.js").read_text(encoding="utf-8")
    assert "/auth/login" in content and "pathname" in content, (
        "api/index.js should guard 401 redirect when already on /login or calling /auth/login"
    )


def test_register_page_no_pm_option_and_uses_detail():
    content = (REPO_ROOT / "frontend" / "src" / "pages" / "RegisterPage.jsx").read_text(encoding="utf-8")
    assert 'value="pm"' not in content, "RegisterPage.jsx should not allow self-selecting PM role"
    assert "err?.response?.data?.detail" in content, "RegisterPage.jsx should read FastAPI 'detail' error field"
