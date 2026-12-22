import os
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import or_, func
from sqlalchemy.orm import Session, joinedload
from typing import List, Optional
from app.core.database import get_db
from app.core.security import (
    get_current_user,
    has_project_access as _has_project_access,
    is_istd,
    require_not_istd,
    require_project_access,
    require_project_manager,
    validate_upload_url,
)
from app.models.user import User
from app.models.project import Project
from app.models.issue import Issue, Label, Comment
from app.models.sprint import Sprint
from app.schemas.issue import (
    IssueCreate,
    IssueResponse,
    IssueUpdate,
    IssueBrief,
    IssueMoveRequest,
    LabelCreate,
    LabelResponse,
    CommentCreate,
    CommentResponse,
)

router = APIRouter(prefix="/issues", tags=["Issues"])


def _generate_issue_key(db: Session, project_id: int) -> str:
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    prefix = f"{project.key}-"
    issues = db.query(Issue.issue_key).filter(Issue.project_id == project_id).all()
    max_num = 0
    for (key,) in issues:
        if key.startswith(prefix):
            try:
                num = int(key[len(prefix):])
                if num > max_num:
                    max_num = num
            except ValueError:
                pass
    return f"{project.key}-{max_num + 1}"


def _is_pm_or_admin_or_owner(user: User, project: Optional[Project] = None) -> bool:
    user_role = (getattr(user, "role", "") or "").lower()
    if user_role in ["super_admin", "super admin", "superadmin", "admin", "pm", "project_manager"]:
        return True
    if project and project.owner_id == user.id:
        return True
    return False


def _validate_sprint_and_parent(
    db: Session,
    project_id: int,
    sprint_id: Optional[int],
    parent_id: Optional[int],
    issue_id: Optional[int] = None,
):
    if sprint_id is not None:
        sprint = db.query(Sprint).filter(Sprint.id == sprint_id).first()
        if not sprint or sprint.project_id != project_id:
            raise HTTPException(status_code=400, detail="Sprint tidak valid untuk project ini")

    if parent_id is not None:
        parent = db.query(Issue).filter(Issue.id == parent_id).first()
        if not parent or parent.project_id != project_id:
            raise HTTPException(status_code=400, detail="Parent issue tidak valid")
        # Walk up the ancestors: the issue itself must not be among them
        seen = set()
        while parent and parent.id not in seen:
            if parent.id == issue_id:
                raise HTTPException(status_code=400, detail="Parent issue membentuk siklus")
            seen.add(parent.id)
            parent = parent.parent


def _ensure_istd_owns_issue(user: User, issue: Issue, action: str = "mengubah"):
    """ISTD can only modify/move/delete issues they created (reporter)."""
    if is_istd(user) and issue.reporter_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role ISTD hanya dapat {action} task yang dibuat sendiri",
        )


@router.get("/project/{project_id}", response_model=List[IssueBrief])
def list_issues(
    project_id: int,
    status: Optional[str] = Query(None),
    issue_type: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    assignee_id: Optional[int] = Query(None),
    reporter_id: Optional[int] = Query(None),
    raised_by_id: Optional[int] = Query(None),
    raised_by_name: Optional[str] = Query(None),
    sprint_id: Optional[int] = Query(None),
    title: Optional[str] = Query(None),
    raised_date_from: Optional[str] = Query(None),
    raised_date_to: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not _has_project_access(current_user, project, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Anda tidak memiliki akses ke project ini",
        )

    query = (
        db.query(Issue)
        .options(joinedload(Issue.assignee), joinedload(Issue.reporter), joinedload(Issue.raised_by), joinedload(Issue.labels))
        .filter(Issue.project_id == project_id)
    )

    if status:
        query = query.filter(Issue.status == status)
    if issue_type:
        query = query.filter(Issue.issue_type == issue_type)
    if priority:
        query = query.filter(Issue.priority == priority)
    if assignee_id:
        query = query.filter(Issue.assignee_id == assignee_id)
    target_raised_id = raised_by_id or reporter_id
    if target_raised_id:
        query = query.filter((Issue.raised_by_id == target_raised_id) | (Issue.reporter_id == target_raised_id))
    if raised_by_name:
        query = query.filter(
            or_(
                Issue.raised_by_name.ilike(f"%{raised_by_name}%"),
                Issue.raised_by.has(User.full_name.ilike(f"%{raised_by_name}%")),
                Issue.reporter.has(User.full_name.ilike(f"%{raised_by_name}%")),
            )
        )
    if sprint_id:
        query = query.filter(Issue.sprint_id == sprint_id)
    if title:
        query = query.filter(Issue.title.ilike(f"%{title}%"))

    if raised_date_from:
        try:
            dt_from = datetime.fromisoformat(raised_date_from.replace('Z', '+00:00'))
            query = query.filter(func.coalesce(Issue.raised_date, Issue.created_at) >= dt_from)
        except Exception:
            pass
    if raised_date_to:
        try:
            val = raised_date_to.strip()
            if len(val) == 10:
                dt_to = datetime.fromisoformat(f"{val}T23:59:59")
            else:
                dt_to = datetime.fromisoformat(val.replace('Z', '+00:00'))
            query = query.filter(func.coalesce(Issue.raised_date, Issue.created_at) <= dt_to)
        except Exception:
            pass

    return query.order_by(Issue.position).all()


@router.get("/backlog/{project_id}", response_model=List[IssueBrief])
def get_backlog(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get issues not assigned to any sprint (backlog)"""
    require_not_istd(current_user)
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not _has_project_access(current_user, project, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Anda tidak memiliki akses ke project ini",
        )

    query = db.query(Issue).filter(Issue.project_id == project_id, Issue.sprint_id.is_(None))

    return (
        query.order_by(Issue.position)
        .all()
    )


@router.get("/{issue_id}", response_model=IssueResponse)
def get_issue(
    issue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    issue = (
        db.query(Issue)
        .options(
            joinedload(Issue.assignee),
            joinedload(Issue.reporter),
            joinedload(Issue.raised_by),
            joinedload(Issue.labels),
            joinedload(Issue.comments).joinedload(Comment.author),
            joinedload(Issue.children),
            joinedload(Issue.parent),
        )
        .filter(Issue.id == issue_id)
        .first()
    )
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")

    if not _has_project_access(current_user, issue.project, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Anda tidak memiliki akses ke project ini",
        )

    return issue


import re
from app.models.notification import Notification
from app.core.websocket import dispatch_notification_sync

def _notify_task_assigned(db: Session, issue: Issue, sender: User):
    if issue.assignee_id and issue.assignee_id != sender.id:
        sender_name = sender.full_name or sender.username
        notif = Notification(
            user_id=issue.assignee_id,
            sender_id=sender.id,
            issue_id=issue.id,
            type="task_assigned",
            title="Task Assigned to You",
            message=f"{sender_name} assigned task '{issue.issue_key}: {issue.title}' to you",
        )
        db.add(notif)
        db.flush()
        dispatch_notification_sync(
            issue.assignee_id,
            {
                "id": notif.id,
                "user_id": notif.user_id,
                "sender_id": notif.sender_id,
                "issue_id": notif.issue_id,
                "type": notif.type,
                "title": notif.title,
                "message": notif.message,
                "is_read": False,
                "created_at": notif.created_at.isoformat() if notif.created_at else None,
                "sender": {
                    "id": sender.id,
                    "username": sender.username,
                    "full_name": sender.full_name,
                    "avatar_url": getattr(sender, "avatar_url", None),
                },
            },
        )


def _notify_comment_mentions(db: Session, comment_content: str, issue: Issue, author: User):
    matches = re.findall(r'@\[([^\]]+)\]|@"([^"]+)"|@([a-zA-Z0-9_\.\-]+)', comment_content)
    mentioned_names = set()
    for m in matches:
        name = m[0] or m[1] or m[2]
        if name:
            mentioned_names.add(name.strip().lower())

    if not mentioned_names:
        return

    from app.models.project import ProjectMember
    member_user_ids = {
        pm.user_id for pm in db.query(ProjectMember).filter(ProjectMember.project_id == issue.project_id).all()
    }
    if issue.project and issue.project.owner_id:
        member_user_ids.add(issue.project.owner_id)

    project_users = db.query(User).filter(User.id.in_(member_user_ids), User.is_active == True).all() if member_user_ids else []

    target_users = set()
    for u in project_users:
        if u.id == author.id:
            continue
        uname = (u.username or '').lower()
        fname = (u.full_name or '').lower()
        email = (u.email or '').lower()

        for m_name in mentioned_names:
            if m_name == uname or m_name == fname or m_name == email or m_name in fname:
                target_users.add(u)
                break

    author_name = author.full_name or author.username
    snippet = comment_content[:60] + ('...' if len(comment_content) > 60 else '')

    for t_user in target_users:
        notif = Notification(
            user_id=t_user.id,
            sender_id=author.id,
            issue_id=issue.id,
            type="comment_mention",
            title="You were mentioned in a comment",
            message=f'{author_name} mentioned you in "{issue.issue_key}": "{snippet}"',
        )
        db.add(notif)
        db.flush()
        dispatch_notification_sync(
            t_user.id,
            {
                "id": notif.id,
                "user_id": notif.user_id,
                "sender_id": notif.sender_id,
                "issue_id": notif.issue_id,
                "type": notif.type,
                "title": notif.title,
                "message": notif.message,
                "is_read": False,
                "created_at": notif.created_at.isoformat() if notif.created_at else None,
                "sender": {
                    "id": author.id,
                    "username": author.username,
                    "full_name": author.full_name,
                    "avatar_url": getattr(author, "avatar_url", None),
                },
            },
        )


@router.post("", response_model=IssueResponse, status_code=status.HTTP_201_CREATED)
def create_issue(
    issue_data: IssueCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = db.query(Project).filter(Project.id == issue_data.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_access(current_user, project, db)
    _validate_sprint_and_parent(db, project.id, issue_data.sprint_id, issue_data.parent_id)
    if is_istd(current_user) and issue_data.parent_id:
        parent = db.query(Issue).filter(Issue.id == issue_data.parent_id).first()
        _ensure_istd_owns_issue(current_user, parent, "menambah subtask ke")

    issue_key = _generate_issue_key(db, issue_data.project_id)
    target_status = issue_data.status or "todo"

    # Get max position in target status
    max_pos = (
        db.query(Issue.position)
        .filter(Issue.project_id == issue_data.project_id, Issue.status == target_status)
        .order_by(Issue.position.desc())
        .first()
    )
    position = (max_pos[0] + 1) if max_pos else 0

    label_ids = issue_data.label_ids or []
    issue_dict = issue_data.model_dump(exclude={"label_ids"})
    issue_dict["status"] = target_status
    if not issue_dict.get("raised_by_id"):
        issue_dict["raised_by_id"] = current_user.id
    if not issue_dict.get("raised_by_name"):
        issue_dict["raised_by_name"] = current_user.full_name or current_user.username
    if not issue_dict.get("raised_date"):
        issue_dict["raised_date"] = datetime.now(timezone.utc)

    issue = Issue(
        **issue_dict,
        issue_key=issue_key,
        reporter_id=current_user.id,
        position=position,
    )

    if label_ids:
        labels = db.query(Label).filter(Label.id.in_(label_ids), Label.project_id == project.id).all()
        issue.labels = labels

    db.add(issue)
    db.commit()
    db.refresh(issue)

    _notify_task_assigned(db, issue, current_user)
    db.commit()

    return get_issue(issue.id, current_user, db)


@router.put("/{issue_id}", response_model=IssueResponse)
def update_issue(
    issue_id: int,
    issue_data: IssueUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    issue = db.query(Issue).filter(Issue.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")

    require_project_access(current_user, issue.project, db)
    _ensure_istd_owns_issue(current_user, issue, "mengubah")

    update_data = issue_data.model_dump(exclude_unset=True)

    if (
        "reporter_id" in update_data
        and update_data["reporter_id"] != issue.reporter_id
        and not _is_pm_or_admin_or_owner(current_user, issue.project)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Hanya PM, owner, atau Admin yang dapat mengubah reporter",
        )

    _validate_sprint_and_parent(
        db, issue.project_id, update_data.get("sprint_id"), update_data.get("parent_id"), issue.id
    )

    # Permission check for moving/changing card status
    if "status" in update_data and update_data["status"] != issue.status:
        user_role = (getattr(current_user, 'role', '') or '').lower()
        is_admin_or_pm = user_role in ["super_admin", "admin", "pm", "project_manager"]
        is_owner = current_user.id == issue.project.owner_id
        is_assignee = current_user.id == issue.assignee_id
        is_reporter = current_user.id == issue.reporter_id
        if not (is_admin_or_pm or is_owner or is_assignee or is_reporter):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the assignee, reporter, PM, or Admin can move this card",
            )

    # Handle labels separately
    label_ids = update_data.pop("label_ids", None)
    if label_ids is not None:
        labels = db.query(Label).filter(Label.id.in_(label_ids), Label.project_id == issue.project_id).all()
        issue.labels = labels

    old_assignee_id = issue.assignee_id

    for field, value in update_data.items():
        setattr(issue, field, value)

    db.commit()
    db.refresh(issue)

    if issue.assignee_id and issue.assignee_id != old_assignee_id:
        _notify_task_assigned(db, issue, current_user)
        db.commit()

    return issue


@router.put("/{issue_id}/move", response_model=IssueBrief)
def move_issue(
    issue_id: int,
    move_data: IssueMoveRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Move issue to a different status/column and reorder"""
    issue = db.query(Issue).filter(Issue.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")

    require_project_access(current_user, issue.project, db)
    _ensure_istd_owns_issue(current_user, issue, "memindahkan")

    user_role = (getattr(current_user, 'role', '') or '').lower()
    is_admin_or_pm = user_role in ["super_admin", "admin", "pm", "project_manager"]
    is_owner = current_user.id == issue.project.owner_id
    is_assignee = current_user.id == issue.assignee_id
    is_reporter = current_user.id == issue.reporter_id

    # Permission check for moving/changing card status
    if move_data.status != issue.status:
        if not (is_admin_or_pm or is_owner or is_assignee or is_reporter):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the assignee, reporter, PM, or Admin can move this card",
            )

    target_status = move_data.status
    target_pos = max(0, move_data.position if move_data.position is not None else 0)

    # Get all other issues in target status for this project, ordered by position
    other_issues = (
        db.query(Issue)
        .filter(
            Issue.project_id == issue.project_id,
            Issue.status == target_status,
            Issue.id != issue.id,
        )
        .order_by(Issue.position.asc(), Issue.id.asc())
        .all()
    )

    # Insert issue at target_pos
    target_pos = min(target_pos, len(other_issues))
    other_issues.insert(target_pos, issue)

    # Re-assign sequential positions
    for idx, iss in enumerate(other_issues):
        iss.status = target_status
        iss.position = idx

    db.commit()
    db.refresh(issue)
    return issue


def _remove_attachment_file(attachment_url: Optional[str]):
    if not attachment_url:
        return
    try:
        if "/uploads/" in attachment_url:
            filename = attachment_url.split("/uploads/")[-1]
        else:
            filename = os.path.basename(attachment_url)

        if filename:
            safe_filename = os.path.basename(filename)
            file_path = os.path.join(os.getcwd(), "uploads", safe_filename)
            if os.path.isfile(file_path):
                os.remove(file_path)
                print(f"Deleted physical attachment file: {file_path}")
    except Exception as e:
        print("Error removing attachment file:", e)


def _delete_single_issue_and_resources(db: Session, target_issue: Issue):
    # 1. Clean up comments and their physical attachment files
    comments = db.query(Comment).filter(Comment.issue_id == target_issue.id).all()
    for comment in comments:
        _remove_attachment_file(comment.attachment_url)
        db.delete(comment)

    # 2. Clean up notifications referencing target_issue
    db.query(Notification).filter(Notification.issue_id == target_issue.id).delete(synchronize_session=False)

    # 3. Clear labels
    target_issue.labels.clear()

    # 4. Recursively delete subtasks / child issues and their resources
    child_issues = db.query(Issue).filter(Issue.parent_id == target_issue.id).all()
    for child in child_issues:
        _delete_single_issue_and_resources(db, child)

    # 5. Delete issue itself
    db.delete(target_issue)


@router.delete("/{issue_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_issue(
    issue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    issue = db.query(Issue).filter(Issue.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")

    require_project_access(current_user, issue.project, db)
    _ensure_istd_owns_issue(current_user, issue, "menghapus")

    user_role = (getattr(current_user, "role", "") or "").lower()
    is_super_admin = user_role in ["super_admin", "super admin", "superadmin", "admin"]
    is_pm = is_super_admin or user_role in ["pm", "project_manager"]
    is_owner = bool(issue.project and current_user.id == issue.project.owner_id)
    is_reporter = bool(issue.reporter_id and current_user.id == issue.reporter_id)

    if not (is_super_admin or is_pm or is_owner or is_reporter):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Hanya pembuat issue, Project Manager, atau Super Admin yang dapat menghapus issue",
        )

    _delete_single_issue_and_resources(db, issue)
    db.commit()


# --- Comments ---
@router.get("/{issue_id}/comments", response_model=List[CommentResponse])
def list_comments(
    issue_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    issue = db.query(Issue).filter(Issue.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")
    require_project_access(current_user, issue.project, db)

    return (
        db.query(Comment)
        .filter(Comment.issue_id == issue_id)
        .order_by(Comment.created_at)
        .all()
    )


@router.post("/{issue_id}/comments", response_model=CommentResponse, status_code=status.HTTP_201_CREATED)
def add_comment(
    issue_id: int,
    comment_data: CommentCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    issue = db.query(Issue).filter(Issue.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")

    require_project_access(current_user, issue.project, db)
    validate_upload_url(comment_data.attachment_url)

    comment = Comment(
        content=comment_data.content,
        attachment_url=comment_data.attachment_url,
        issue_id=issue_id,
        author_id=current_user.id,
    )
    db.add(comment)
    db.commit()
    db.refresh(comment)

    _notify_comment_mentions(db, comment_data.content, issue, current_user)
    db.commit()

    return comment


@router.delete("/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_comment(
    comment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    comment = db.query(Comment).filter(Comment.id == comment_id).first()
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")
    require_project_access(current_user, comment.issue.project, db)

    user_role = (getattr(current_user, "role", "") or "").lower()
    is_admin_or_pm = user_role in ["super_admin", "super admin", "superadmin", "admin", "pm", "project_manager"]
    is_author = comment.author_id == current_user.id
    if not (is_author or is_admin_or_pm):
        raise HTTPException(status_code=403, detail="Not authorized to delete this comment")

    _remove_attachment_file(comment.attachment_url)
    db.delete(comment)
    db.commit()


# --- Labels ---
@router.get("/labels/project/{project_id}", response_model=List[LabelResponse])
def list_labels(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_access(current_user, project, db)
    return db.query(Label).filter(Label.project_id == project_id).all()


@router.post("/labels", response_model=LabelResponse, status_code=status.HTTP_201_CREATED)
def create_label(
    label_data: LabelCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_not_istd(current_user)
    project = db.query(Project).filter(Project.id == label_data.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_access(current_user, project, db)
    label = Label(**label_data.model_dump())
    db.add(label)
    db.commit()
    db.refresh(label)
    return label


@router.delete("/labels/{label_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_label(
    label_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_not_istd(current_user)
    label = db.query(Label).filter(Label.id == label_id).first()
    if not label:
        raise HTTPException(status_code=404, detail="Label not found")
    require_project_manager(current_user, label.project, db)
    db.delete(label)
    db.commit()
