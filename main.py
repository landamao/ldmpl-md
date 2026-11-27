"""把 Markdown 渲染成图片，通过已有的 t2i（Playwright 截图）服务出图。

公式用 KaTeX 在本地 Node 里服务端渲染，截图端不需要再拉 CDN。
截图服务返回的图片会先下载到插件自己的临时目录，再把本地文件发到聊天：
既不用把内网/本地服务地址暴露出去，也避免平台去拉一个它访问不到的 URL。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path

import aiohttp
from astrbot.api.all import AstrBotConfig, Context, Star, logger
from astrbot.api.event import AstrMessageEvent, filter

PLUGIN_DIR = Path(__file__).resolve().parent
RENDER_JS = PLUGIN_DIR / "render.js"
DEFAULT_ENDPOINT = "http://127.0.0.1:8999"
PLUGIN_NAME = "md转图"
MAX_MARKDOWN_CHARS = 20000

# 图片落地目录：插件自建在 data/plugin_data/<插件>/tmp，按内容哈希命名，
# 重复渲染只覆盖不堆积；随插件数据一起管理，不散落到系统 temp
TEMP_DIRNAME = "astrbot-md2img"
TEMP_TTL_SECONDS = 24 * 60 * 60
MAX_IMAGE_BYTES = 32 * 1024 * 1024

_IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"BM", "bmp"),
)


def _is_image_bytes(data: bytes) -> bool:
    if any(data.startswith(signature) for signature, _ in _IMAGE_SIGNATURES):
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _image_extension(data: bytes, content_type: str) -> str:
    for signature, ext in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    ctype = (content_type or "").split(";")[0].strip().lower()
    return {
        "image/jpeg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/bmp": "bmp",
    }.get(ctype, "png")


def _plugin_temp_dir() -> Path:
    """插件自己的临时目录，优先落在 data/plugin_data/<插件>/tmp。

    不指望系统 temp：容器和桌面端都可能不可写，也会留下一堆跟机器人无关的残留。
    只有在拿不到 AstrBot 数据目录时（比如别的发行版）才退回系统 temp。
    """
    try:
        from astrbot.core.star.star_tools import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME)) / "tmp"
    except Exception:
        pass
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path()) / "tmp" / "md2img"
    except Exception:
        return Path(tempfile.gettempdir()) / TEMP_DIRNAME


class Md转图(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config
        endpoint = DEFAULT_ENDPOINT
        width = 960
        max_chars = MAX_MARKDOWN_CHARS
        timeout = 40
        if config is not None:
            endpoint = str(config.get("t2i_endpoint") or endpoint).strip() or endpoint
            try:
                width = int(config.get("viewport_width") or width)
            except (TypeError, ValueError):
                width = 960
            try:
                max_chars = int(config.get("max_chars") or max_chars)
            except (TypeError, ValueError):
                max_chars = MAX_MARKDOWN_CHARS
            try:
                timeout = int(config.get("timeout") or timeout)
            except (TypeError, ValueError):
                timeout = 40
        self.endpoint = endpoint.rstrip("/")
        self.viewport_width = max(480, min(width, 1600))
        self.max_chars = max(500, min(max_chars, 80000))
        self.timeout = max(8, min(timeout, 120))
        self.temp_dir = _plugin_temp_dir()
        try:
            self.temp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            fallback = Path(tempfile.gettempdir()) / TEMP_DIRNAME
            logger.warning(
                f"[md转图] 无法创建临时目录 {self.temp_dir}: {exc}，改用 {fallback}"
            )
            self.temp_dir = fallback
        self._cleanup_temp_dir()
        logger.info(
            f"[md转图] 已加载 endpoint={self.endpoint} "
            f"width={self.viewport_width} temp_dir={self.temp_dir}"
        )

    async def _markdown_to_html(self, markdown: str, title: str) -> str:
        if not RENDER_JS.is_file():
            raise RuntimeError(f"找不到渲染脚本: {RENDER_JS}")
        proc = await asyncio.create_subprocess_exec(
            "node",
            str(RENDER_JS),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(PLUGIN_DIR),
        )
        payload = json.dumps(
            {"markdown": markdown, "title": title},
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(payload),
                timeout=20,
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("Markdown 渲染超时") from None
        if proc.returncode != 0:
            err = stderr.decode("utf-8", "replace").strip()[:800]
            raise RuntimeError(f"Markdown 渲染失败: {err or proc.returncode}")
        html = stdout.decode("utf-8")
        if not html.strip():
            raise RuntimeError("Markdown 渲染结果为空")
        return html

    async def _call_t2i(self, html: str) -> str:
        """调用截图服务，返回图片 id（或服务直接给出的图片地址）。"""
        body = {
            "html": html,
            "json": True,
            "options": {
                "type": "png",
                "full_page": True,
                "viewport_width": self.viewport_width,
                "device_scale_factor_level": "high",
                "timeout": self.timeout * 1000,
                "animations": "disabled",
            },
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout + 10)
        url = f"{self.endpoint}/text2img/generate"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=body) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(f"t2i 服务返回 HTTP {resp.status}: {text[:300]}")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"t2i 返回不是 JSON: {text[:200]}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"t2i 返回结构异常: {str(data)[:200]}")

        payload = data.get("data")
        ref = ""
        if isinstance(payload, dict):
            ref = payload.get("url") or payload.get("id") or ""
        elif isinstance(payload, str):
            ref = payload
        if not ref:
            ref = data.get("url") or data.get("id") or ""
        if data.get("code") not in (0, None) and not ref:
            raise RuntimeError(f"t2i 渲染失败: {data}")
        if not ref:
            raise RuntimeError(f"t2i 没有返回图片 id: {data}")
        return str(ref)

    async def _download_image(self, ref: str) -> tuple[bytes, str, str]:
        """把截图结果取回内存，返回 (图片字节, Content-Type, 命中地址)。"""
        ref = ref.strip()
        if ref.startswith(("http://", "https://")):
            urls = [ref]
        else:
            image_id = ref.lstrip("/")
            if image_id.startswith("data/"):
                image_id = image_id[len("data/") :]
            # 不同版本的 t2i 服务静态路径不一致，两种都试一次
            urls = [
                f"{self.endpoint}/text2img/data/{image_id}",
                f"{self.endpoint}/text2img/{image_id}",
            ]

        timeout = aiohttp.ClientTimeout(total=self.timeout + 10)
        last_error = "未知错误"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for url in urls:
                try:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            last_error = f"HTTP {resp.status} ({url})"
                            continue
                        content_type = resp.headers.get("Content-Type", "")
                        data = await resp.read()
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    continue
                if not data:
                    last_error = "返回内容为空"
                    continue
                if len(data) > MAX_IMAGE_BYTES:
                    raise RuntimeError(
                        f"图片过大（{len(data) / 1024 / 1024:.1f} MB，"
                        f"上限 {MAX_IMAGE_BYTES // 1024 // 1024} MB）"
                    )
                if not _is_image_bytes(data):
                    last_error = f"返回内容不是图片（{content_type or '未知类型'}）"
                    continue
                return data, content_type, url
        raise RuntimeError(f"取回渲染图片失败: {last_error}")

    def _cleanup_temp_dir(self) -> None:
        """顺手清掉过期的临时图片，失败不影响出图。"""
        try:
            now = time.time()
            for item in self.temp_dir.iterdir():
                if not item.is_file() or not item.name.startswith("md-"):
                    continue
                try:
                    if now - item.stat().st_mtime > TEMP_TTL_SECONDS:
                        item.unlink()
                except OSError:
                    continue
        except OSError:
            pass

    def _save_temp_image(self, data: bytes, content_type: str) -> Path:
        self._cleanup_temp_dir()
        ext = _image_extension(data, content_type)
        digest = hashlib.sha256(data).hexdigest()[:12]
        path = self.temp_dir / f"md-{digest}.{ext}"
        try:
            self.temp_dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as exc:
            raise RuntimeError(f"写入临时文件失败: {exc}") from exc
        return path

    async def render_and_send(
        self,
        event: AstrMessageEvent,
        markdown: str,
        title: str = "",
        *,
        with_url: bool = False,
    ) -> str:
        """渲染并发图。with_url=True 时额外回传截图服务的图片地址（给指令用）。"""
        markdown = (markdown or "").strip()
        if not markdown:
            return "没有收到要渲染的 Markdown 内容。"
        if len(markdown) > self.max_chars:
            return (
                f"Markdown 太长了（{len(markdown)} 字，上限 {self.max_chars}）。"
                "请拆成几段再渲染。"
            )
        html = await self._markdown_to_html(markdown, title.strip())
        image_ref = await self._call_t2i(html)
        data, content_type, image_url = await self._download_image(image_ref)
        path = self._save_temp_image(data, content_type)
        await event.send(event.image_result(str(path)))
        size_kb = max(1, len(data) // 1024)
        msg = f"已把 Markdown 渲染成图片并发送（{size_kb} KB）"
        if with_url:
            msg += f"。图片地址: {image_url}\n本地临时文件: {path}"
        else:
            msg += f"。本地临时文件: {path}"
        return msg

    @filter.llm_tool(name="render_markdown_image")
    async def render_markdown_image(
        self,
        event: AstrMessageEvent,
        markdown: str,
        title: str = "",
    ):
        """把 Markdown 文档渲染成一张排版好的图片，并发送到当前聊天。

        适合长回答、带公式、表格、代码块的内容。公式用 KaTeX（$行内$ 与 $$块级$$），
        代码块会高亮，表格会画边框。调用后图片会直接发到聊天里，不要再把同一段内容用纯文本重复发一遍。
        返回值里带图片的本地临时文件绝对路径，后续需要本地文件时可以直接用这个路径。

        Args:
            markdown(string): 要渲染的 Markdown 原文。支持标题、列表、表格、代码块、引用，以及 $...$ / $$...$$ 公式。
            title(string): 可选。图片顶部的标题，不填则不显示额外标题。
        """
        try:
            return await self.render_and_send(event, markdown, title)
        except Exception as exc:
            logger.error(f"[md转图] 渲染失败: {exc}", exc_info=True)
            return f"Markdown 转图片失败: {exc}"

    @filter.command("md转图", alias={"渲染md"})
    async def cmd_render(self, event: AstrMessageEvent):
        """手动把本条消息里的 Markdown 转成图片。用法：/md转图 后面接 markdown。"""
        raw = event.get_message_str() or ""
        text = raw.strip()
        for prefix in ("/md转图", "/渲染md", "md转图", "渲染md"):
            if text.startswith(prefix):
                text = text[len(prefix) :].strip()
                break
        if not text:
            yield event.plain_result("用法：/md转图 后面直接跟 Markdown 内容")
            return
        try:
            msg = await self.render_and_send(event, text, with_url=True)
        except Exception as exc:
            logger.error(f"[md转图] 指令渲染失败: {exc}", exc_info=True)
            yield event.plain_result(f"渲染失败: {exc}")
            return
        yield event.plain_result(msg)
