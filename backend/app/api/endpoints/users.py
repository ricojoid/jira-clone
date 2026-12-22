import os
import uuid
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session
from typing import List, Optional
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.schemas.user import UserResponse, UserBrief

router = APIRouter(prefix="/users", tags=["Users"])

UPLOAD_DIR = os.path.join(os.getcwd(), "uploads")
AVATAR_DIR = os.path.join(UPLOAD_DIR, "avatars")
os.makedirs(AVATAR_DIR, exist_ok=True)

MAX_AVATAR_SIZE = 5 * 1024 * 1024
ALLOWED_AVATAR_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _detect_image_extension(content: bytes) -> Optional[str]:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if content.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp"
    return None


@router.get("", response_model=List[UserBrief])
def list_users(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return db.query(User).filter(User.is_active == True).all()


@router.post("/me/avatar", response_model=UserResponse)
def upload_avatar(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    original_ext = os.path.splitext(file.filename or "")[1].lower()
    if not (file.content_type or "").startswith("image/") or original_ext not in ALLOWED_AVATAR_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Only image files are allowed.")

    content = file.file.read(MAX_AVATAR_SIZE + 1)
    if len(content) > MAX_AVATAR_SIZE:
        raise HTTPException(status_code=400, detail="Avatar size exceeds maximum limit of 5MB")
    ext = _detect_image_extension(content)
    if not ext:
        raise HTTPException(status_code=400, detail="Only image files are allowed.")

    # 1. Delete old avatar file if it exists on disk (only this user's own files in AVATAR_DIR)
    if current_user.avatar_url:
        clean_url = current_user.avatar_url.replace("\\", "/")
        filename = clean_url.split("/")[-1]
        p = os.path.join(AVATAR_DIR, filename)
        if filename.startswith(f"avatar_{current_user.id}_") and os.path.isfile(p):
            try:
                os.remove(p)
            except Exception as e:
                print(f"Failed to delete old avatar file {p}: {e}")

    # 2. Save new avatar file
    new_filename = f"avatar_{current_user.id}_{uuid.uuid4().hex[:8]}{ext}"
    new_file_path = os.path.join(AVATAR_DIR, new_filename)

    with open(new_file_path, "wb") as buffer:
        buffer.write(content)

    # 3. Update database
    relative_url = f"/uploads/avatars/{new_filename}"
    current_user.avatar_url = relative_url
    db.commit()
    db.refresh(current_user)

    return current_user
