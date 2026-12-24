"""图片进 LLM 消息 —— 组装 OpenAI 兼容的多模态 content。

## 为什么单独一个模块

图片要进模型，有三件事必须集中在一处决定：

1. **读文件 → data URL**（base64 + mime）；
2. **大小与数量上限**（一张 8MB 图 base64 后 10.7MB，而且要算 token）；
3. **只给当前轮看**（历史里的图换成文字占位，否则上下文预算会被图片撑爆）。

散在各个调用点改，早晚会出现"某个调用点忘了加图片"或者"历史里混进了
base64"这类事故。

## 格式

OpenAI 兼容的 content 数组：

```json
[{"type": "text", "text": "这张图里是什么？"},
 {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]
```

已实测当前主模型（deepseek-flash，走 OpenAI 兼容端点）接受这个格式，
并能正确描述图片内容。
"""
import base64
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from llm_chat_skill.infra.paths import MEMORY_DIR

#: 单轮最多带几张图。再多基本是"我在发图集"，不是"我在问一件事"
MAX_IMAGES_PER_TURN = 4

#: 单张图进模型前的字节上限（读文件时拦）
MAX_IMAGE_BYTES = 8 * 1024 * 1024

#: 用户只发图片、没写文字时替代的默认提问。
#: 不能留空串 —— L0 结构守卫对「空输入」直接定案 clarify，
#: 结果 agent 拿着一张图被问「你想怎么把图给我」（2026-12-24 实机）。
IMAGE_ONLY_PROMPT = "我发来了一张图片，请查看图片内容并回应（图片里有文字请识别出来）。"


def usable_images(images: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """过滤出真正能读进模型的图片（路径存在、非空、未超上限）。"""
    out: List[Dict[str, Any]] = []
    for image in list(images or [])[:MAX_IMAGES_PER_TURN]:
        path = str((image or {}).get("path") or "")
        if not path:
            continue
        try:
            p = Path(path)
            if not p.is_file():
                continue
            size = p.stat().st_size
        except OSError:
            continue
        if size <= 0 or size > MAX_IMAGE_BYTES:
            continue
        out.append(image)
    return out

#: 扩展名 → mime
MIME_BY_SUFFIX: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def mime_for(path: str) -> str:
    """按扩展名猜 mime；猜不到就按 png 处理（浏览器嗅探多半也是 png）。"""
    return MIME_BY_SUFFIX.get(Path(path).suffix.lower(), "image/png")


def load_image_data_url(path: str, *, max_bytes: int = MAX_IMAGE_BYTES) -> Optional[str]:
    """读本地图片 → `data:<mime>;base64,...`。

    读不到 / 太大 / 不是图片 → 返回 None（**不抛异常**：一张坏图不该
    让整轮对话失败，调用方会退化成"没有图"）。
    """
    if not path:
        return None
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if not data or len(data) > max_bytes:
        return None
    return f"data:{mime_for(path)};base64,{base64.b64encode(data).decode('ascii')}"


def resolve_input_text(
    user_input: str, images: Optional[Sequence[Dict[str, Any]]]
) -> str:
    """空文字 + 有可用图片 → 补默认提问；其余情况原样返回。

    只发图不写字时，空串会被 L0 结构守卫判成「空输入 → 澄清」，
    模型反而回「没收到图片」。所以「有没有可用图片」要在这里先判掉。
    """
    if (user_input or "").strip():
        return user_input
    if usable_images(images):
        return IMAGE_ONLY_PROMPT
    return user_input or ""


def build_content_parts(
    text: str,
    images: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    max_images: int = MAX_IMAGES_PER_TURN,
) -> List[Dict[str, Any]]:
    """把「正文 + 图片」组装成 OpenAI 兼容的 content 数组。

    没有图片时也返回数组（只有一个 text 段）—— 统一格式比"有时 str
    有时 list"好维护：provider 那边不用做类型分支。
    """
    parts: List[Dict[str, Any]] = []
    body = (text or "").strip()
    if body:
        parts.append({"type": "text", "text": body})
    for image in list(images or [])[:max_images]:
        path = str((image or {}).get("path") or "")
        if not path:
            continue
        url = load_image_data_url(path)
        if not url:
            continue
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def normalize_image_meta(
    images: Optional[Sequence[Dict[str, Any]]],
) -> List[Dict[str, str]]:
    """附图元数据 → 可落库、可还原缩略图的最小字段集。

    前端发来的图片只有 path 时，按上传区位置反推预览地址 `/api/uploads/...`，
    否则刷新会话后 `<img src>` 是空的。
    """
    out: List[Dict[str, str]] = []
    for image in images or []:
        if not isinstance(image, dict):
            continue
        path = str(image.get("path") or "")
        url = str(image.get("url") or "")
        if not url and path:
            try:
                rel = Path(path).resolve().relative_to((MEMORY_DIR / "uploads").resolve())
            except (OSError, ValueError):
                rel = None
            if rel is not None and len(rel.parts) == 2:
                url = f"/api/uploads/{rel.parts[0]}/{rel.parts[1]}"
        name = str(image.get("name") or (Path(path).name if path else ""))
        mime = str(image.get("mime") or (mime_for(path) if path else ""))
        if name or path or url:
            out.append({"name": name, "path": path, "mime": mime, "url": url})
    return out


def images_placeholder(images: Optional[Sequence[Dict[str, Any]]]) -> str:
    """历史轮次里的图片用文字占位（不重复带图，省 token）。"""
    names = []
    for image in images or []:
        name = str((image or {}).get("name") or Path(str((image or {}).get("path") or "")).name)
        if name:
            names.append(name)
    if not names:
        return ""
    return "[附图：" + "、".join(names) + "（仅当轮可见）]"
