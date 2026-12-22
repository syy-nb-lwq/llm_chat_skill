"""产物下载与文件上传/预览端点。"""
from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.infra.paths import MEMORY_DIR

logger = get_logger()

from llm_chat_skill.core.policy.workspace_paths import ERR_RESERVED, WorkspacePathError, guard_write, within

router = APIRouter()

_ARTIFACT_ROOT = MEMORY_DIR / "workspace"

_ARTIFACT_MEDIA_HINTS = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".html": "text/html; charset=utf-8",
}

def _resolve_artifact(name: str) -> Path:
    """把 URL 里的名字解析成 workspace 内的真实文件。

    **必须挡路径穿越**:`../../.env` 这类输入会让整个鉴权形同虚设。

    校验不在这里手写，而是和写路径共用 `core/workspace_paths`：
    下载口原来比写口严（它挡了 `resolve()` 出圈，写口只挡字符串 `..`），
    于是 `output/` 被换成软链时两边结论相反 —— 写得进去，却下不到，
    或者反过来：写口把外面东西搬进来，下载口照发。判据只能有一份。
    """
    raw = (name or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="文件名不能为空")
    # 统一分隔符，避免 Windows 反斜杠绕过
    raw = raw.replace("\\", "/")

    try:
        # `agents/`、`tools/` 里的东西是用户的资产，可以下载；
        # `_run/` 是执行器的中间产物区（草稿 + 临时脚本），不对外。
        target = guard_write(raw, _ARTIFACT_ROOT, allow_reserved=("agents", "tools"))
    except WorkspacePathError as exc:
        if exc.code == ERR_RESERVED:
            raise HTTPException(
                status_code=403,
                detail=(
                    "草稿目录不对外提供下载：`_run/` 是执行器的中间产物区。"
                    "交付物请让 agent 生成到 output/，或用 publish_artifact 登记。"
                ),
            )
        raise HTTPException(status_code=400, detail=f"非法路径：{exc}")

    if not target.is_file():
        # 历史消息里的产物链接会一直留在对话里，文件却可能已经被清理/删掉了。
        # 只说"文件不存在"用户不知道该怎么办，所以给出可执行的下一步。
        raise HTTPException(
            status_code=404,
            detail=(
                f"文件不存在: {raw}。可能原因：① 该文件已被清理"
                "（清理产物目录、或换机器后没同步）；"
                "② agent 生成文件时用的目录不在产物区。"
                "解决办法：让 agent 重新生成，或用 publish_artifact 工具"
                "把已有文件登记成可下载产物。"
            ),
        )
    return target

def _resolve_artifact_user(request: Request) -> str:
    """产物接口（本地单用户，无鉴权）。恒返回固定值。"""
    return "local"

@router.get("/api/artifacts")
async def list_artifacts(request: Request, limit: int = 200):
    """列出工作区里的产物(给前端做「生成的文件」区)。"""
    _resolve_artifact_user(request)
    root = _ARTIFACT_ROOT
    if not root.exists():
        return {"artifacts": [], "count": 0}

    # 先筛再排序：**每个条目都可能 stat 失败**（断链软链、并发删除、
    # 权限不足），放在排序的 key 里会让整个列表 500（2026-12-04 审阅）。
    candidates = []
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            # `_run` 是 python_exec 的**常驻执行目录**(相对路径要跨调用有效)，
            # 里面的文件会作为产物复制到根目录。列出来会跟根目录重复，所以跳过。
            if "_run" in path.relative_to(root).parts:
                continue
            # 软链指向工作区外的不列 —— 列出来点开就是 400，
            # 「列表里有、下载不了」比不列更让人困惑。
            if not within(path, root):
                continue
            stat = path.stat()
        except (OSError, ValueError) as exc:
            logger.warning("artifacts", f"跳过无法读取的条目 {path}: {exc}")
            continue
        candidates.append((stat.st_mtime, path, stat))

    items = []
    for _, path, stat in sorted(candidates, key=lambda t: t[0], reverse=True):
        rel = str(path.relative_to(root)).replace("\\", "/")
        items.append({
            "name": path.name,
            "path": rel,
            "size": stat.st_size,
            "modified": stat.st_mtime,
            "url": f"/api/artifacts/{rel}",
        })
        if len(items) >= max(1, min(limit, 500)):
            break
    return {"artifacts": items, "count": len(items)}

@router.get("/api/artifacts/{name:path}")
async def download_artifact(name: str, request: Request, download: bool = False):
    """下载/预览工作区里的一个产物。

    `download=true` 强制下载(Content-Disposition: attachment),
    否则浏览器能预览的直接预览(视频、图片、PDF)。
    """
    _resolve_artifact_user(request)
    target = _resolve_artifact(name)

    media_type = _ARTIFACT_MEDIA_HINTS.get(target.suffix.lower())
    return FileResponse(
        path=str(target),
        media_type=media_type,
        filename=target.name,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{target.name}"'
                if download
                else "inline"
            ),
            # 产物可能被同名覆盖,别让浏览器缓存旧内容
            "Cache-Control": "no-cache",
        },
    )

_UPLOAD_ROOT = MEMORY_DIR / "uploads"

MAX_UPLOAD_BYTES = 30 * 1024 * 1024

IMAGE_SUFFIXES: set[str] = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
}

IMAGE_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

MAX_IMAGE_BYTES = 8 * 1024 * 1024

def _safe_upload_name(raw: str) -> str:
    """把客户端给的文件名压成一个安全的 basename。

    只保留最后一段 —— 客户端完全可以发 `../../.env` 这种名字。
    中文必须保留：用户就是靠文件名认东西的。
    """
    name = Path((raw or "").replace("\\", "/")).name
    # 控制字符和各平台的非法字符统统换掉
    name = re.sub(r'[\x00-\x1f<>:"|?*]', "_", name).strip(" .")
    if not name:
        name = "upload"
    # 过长的名字会顶爆文件系统的路径上限（Windows 260）
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:110] + "." + ext) if dot else name[:110]
    return name

def _safe_upload_folder(session_id: str) -> str:
    """会话 id → 安全的目录名。认不出来的一律进 `default`。"""
    folder = re.sub(r"[^A-Za-z0-9_-]", "", (session_id or "").strip())[:64]
    return folder or "default"

def _purge_upload_dir(session_id: str) -> None:
    """删掉这条会话的上传文件（会话已删，这些路径再也不会被引用）。

    **不能走 `_safe_upload_folder` 的 `default` 兜底**：那个目录是"认不出
    会话 id"时的公共落点，删一个 id 异常的会话就把别人的文件一起清了。
    """
    folder = re.sub(r"[^A-Za-z0-9_-]", "", (session_id or "").strip())[:64]
    if not folder:
        return

    target = (_UPLOAD_ROOT / folder).resolve()
    try:
        target.relative_to(_UPLOAD_ROOT.resolve())
    except ValueError:
        return  # 归一化后仍越界，宁可不删
    if not target.is_dir():
        return

    try:
        shutil.rmtree(target)
    except OSError as exc:
        # 会话记录已经删了，这里失败只能留下孤儿文件，不能反过来让接口报错
        logger.warning("upload", f"清理上传目录失败: {exc}")

@router.post("/api/upload")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    session_id: str = Form(""),
):
    """接收一个文件（文档或图片），落到上传区，返回后端可读的绝对路径。

    两条通道，返回值里的 `kind` 区分：

    - `document` → `path` 会被前端拼进用户消息（`【已上传文件】` 段），
      Agent 的规划器看到路径就能直接调 `read_document`；
    - `image` → 前端把它单独放进消息的 `images` 字段，**直接以多模态
      content 传给模型**（用户粘图的诉求）。
    """
    _resolve_artifact_user(request)  # 与产物接口同一套（本地单用户，恒通过）

    from llm_chat_skill.tools.document import SUPPORTED_SUFFIXES, detect_format

    name = _safe_upload_name(file.filename or "")
    suffix = Path(name).suffix.lower()
    is_image = suffix in IMAGE_SUFFIXES

    # 白名单挡在落盘之前：不要让"读不了的东西"先占到磁盘
    if not is_image and suffix not in SUPPORTED_SUFFIXES:
        raise HTTPException(
            status_code=415,
            detail=(
                f"不支持的文件类型: {suffix or '(无扩展名)'}。"
                f"可读的格式: {', '.join(sorted(SUPPORTED_SUFFIXES))}；"
                f"图片: {', '.join(sorted(IMAGE_SUFFIXES))}。"
                "（音视频暂不支持）"
            ),
        )

    limit = MAX_IMAGE_BYTES if is_image else MAX_UPLOAD_BYTES
    # 多读 1 字节用来判断是否超限（比先 stat 再 read 更可靠：分块上传没有 Content-Length）
    data = await file.read(limit + 1)
    if not data:
        raise HTTPException(status_code=400, detail="文件是空的")
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过 {limit // 1024 // 1024} MB 上限",
        )

    folder = _UPLOAD_ROOT / _safe_upload_folder(session_id)
    target = folder / f"{uuid.uuid4().hex[:8]}_{name}"

    try:
        folder.mkdir(parents=True, exist_ok=True)
        # 先写 .part 再 rename: 半截文件绝不能被 read_document 看到
        tmp = target.with_name(target.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(target)
    except OSError as exc:
        logger.error("upload", f"写入上传文件失败: {exc}")
        raise HTTPException(status_code=500, detail=f"保存文件失败: {exc}")

    # 扩展名不可全信（`a.docx` 可能根本不是 OOXML）。这里只做**轻量探测**：
    # detect_format 只读文件头，不解析正文，几十毫秒的事 —— 但能在用户点下
    # "发送"之前就告诉他"这个文件其实读不了"，而不是等 agent 报错。
    fmt = detect_format(target) if not is_image else "image"
    readable = True if is_image else fmt != "unknown"
    hint = ""
    if not readable:
        hint = (
            f"扩展名是 {suffix}，但内容不像该格式（比如改了后缀的旧版 .doc / "
            "压缩包）。可以让 Agent 用 read_file 试试，或将另存为新格式后再传。"
        )

    logger.info(
        "upload",
        f"收到上传: {name} ({len(data)} B) → {target}",
    )
    return {
        "name": name,
        "path": str(target),
        "size": len(data),
        "suffix": suffix,
        "format": fmt,
        "readable": readable,
        "hint": hint,
        "kind": "image" if is_image else "document",
        "mime": IMAGE_MIME.get(suffix, "") if is_image else "",
        "session_id": folder.name,
        # 图片的预览地址（前端气泡里的缩略图）。文档不给 —— 预览口只放图片。
        "url": f"/api/uploads/{folder.name}/{target.name}" if is_image else "",
    }

@router.get("/api/uploads/{session_id}/{name}")
async def preview_upload(session_id: str, name: str, request: Request):
    """预览已上传的图片（前端气泡里的缩略图）。

    只放行**图片**，且必须落在上传区目录内：
    - `session_id` / `name` 都不允许带路径分隔符，挡掉 `../` 穿越；
    - 再用 resolve 后的父目录复核一次（软链也挡）；
    - 扩展名不在图片白名单里直接 415（文档不该被当成图片回显）。
    """
    _resolve_artifact_user(request)

    for part in (session_id, name):
        if not part or "/" in part or "\\" in part or ".." in part:
            raise HTTPException(status_code=400, detail="文件名不合法")

    suffix = Path(name).suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        raise HTTPException(status_code=415, detail="只支持预览图片")

    try:
        root = _UPLOAD_ROOT.resolve()
        target = (_UPLOAD_ROOT / session_id / name).resolve()
    except OSError as exc:
        raise HTTPException(status_code=404, detail=f"文件不存在: {exc}")

    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    return FileResponse(
        path=str(target),
        media_type=IMAGE_MIME.get(suffix, "image/png"),
        headers={"Cache-Control": "no-cache"},
    )
