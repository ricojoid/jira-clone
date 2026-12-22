import bcrypt
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import unquote
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import get_db

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"), hashed_password.encode("utf-8")
        )
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def get_current_user(
    token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)
):
    from app.models.user import User

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        user_id = int(payload.get("sub"))
    except (JWTError, ValueError, TypeError):
        raise credentials_exception

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise credentials_exception
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account is inactive")
    return user


ISTD_ROLE = "istd"


def is_istd(user) -> bool:
    """ISTD users: Board + MoM only, assigned projects only, own-items-only edits."""
    return (getattr(user, "role", "") or "").lower() == ISTD_ROLE


def require_not_istd(user, detail: str = "Role ISTD tidak memiliki akses ke fitur ini"):
    if is_istd(user):
        raise HTTPException(status_code=403, detail=detail)


def is_global_admin(user) -> bool:
    role = (getattr(user, "role", "") or "").lower()
    return role in ("super_admin", "super admin", "superadmin", "admin")


def _get_membership(user, project, db: Session):
    from app.models.project import ProjectMember

    return (
        db.query(ProjectMember)
        .filter(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == user.id,
        )
        .first()
    )


def has_project_access(user, project, db: Session) -> bool:
    """Global admin, project owner, or any project member."""
    if not project:
        return False
    if is_global_admin(user) or project.owner_id == user.id:
        return True
    return _get_membership(user, project, db) is not None


def can_manage_project(user, project, db: Session) -> bool:
    """Global admin, project owner, or project member with admin/pm role (never ISTD)."""
    if not project or is_istd(user):
        return False
    if is_global_admin(user) or project.owner_id == user.id:
        return True
    member = _get_membership(user, project, db)
    return member is not None and (member.role or "").lower() in ("admin", "pm")


def require_project_access(user, project, db: Session):
    if not has_project_access(user, project, db):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki akses ke project ini")


def require_project_manager(user, project, db: Session):
    if not can_manage_project(user, project, db):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki izin untuk mengelola project ini")


def validate_upload_url(url: Optional[str], field_name: str = "attachment_url"):
    """Only allow empty values or local /uploads/... paths."""
    if not url:
        return
    decoded = unquote(url)
    if not decoded.startswith("/uploads/") or ".." in decoded or "\\" in decoded:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")
