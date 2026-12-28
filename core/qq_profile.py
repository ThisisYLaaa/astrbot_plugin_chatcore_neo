# -*- coding: utf-8 -*-
"""QQ 账号资料（昵称 + 头像）同步与人格头像管理。

职责
----
1. 在 `AVATARS_DIR`（`plugin_data/chatcore_neo/avatars/`）按 `<persona_id>.<ext>`
   查找人格头像，支持 `.png / .jpg / .jpeg / .webp / .bmp`。
2. 对头像做容错检查与按需转码：若原图分辨率不在 512~1024、非 1:1 正方形、
   非 JPG/PNG 格式或体积超过 2 MB，自动在临时目录生成 640×640 高质量 JPG
   用于上传，**绝不修改用户在 `avatars/` 里的原文件**。
3. 统一按「机器人实例 (`inst`)」维度异步同步 QQ 昵称（`set_qq_profile`）与
   QQ 头像（`set_qq_avatar`）：
   - 0.4s 短防抖合并（`/persona group` 等批量切会话只发 1 次）
   - 实例级 `asyncio.Lock` 串行化
   - `state/_qq_profile_sync.json` 幂等去重（昵称/头像指纹未变不重复调用）
   - 头像接口出错冷却退避（60s），失败只打日志、不阻塞切换与回复。
4. 提供「清空已有群名片」与「从在线实例抓取当前默认人格头像」能力。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import struct
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

# 用 stdlib logger 而不是 `astrbot.api.logger`（同 core/proactive.py）：
# core/ 下的模块要能在没有框架的环境里被独立导入测试。
logger = logging.getLogger("astrbot")

from . import paths
from .sessionmap import JsonMap


def _inst_of_umo(umo: str) -> str:
    s = str(umo or "").strip()
    return s.split(":", 1)[0].strip() if ":" in s else ""

AVATAR_EXTS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
RECOMMENDED_SIZE: int = 640
MIN_PASS_SIZE: int = 512
MAX_PASS_SIZE: int = 1024
MAX_AVATAR_BYTES: int = 2 * 1024 * 1024
DEFAULT_COOLDOWN_S: float = 60.0

_FFMPEG_FALLBACK = Path(r"I:\Tool\Program Files\ffmpeg-8.0-full_build\bin\ffmpeg.exe")


# ---------------------------------------------------------------------- 图片查找与头部解析

def find_avatar(persona_id: str, avatars_dir: Path | None = None) -> Path | None:
    """在 `avatars/` 目录按 `<persona_id>.<ext>` 查找头像文件。"""
    pid = str(persona_id or "").strip()
    if not pid:
        return None
    root = Path(avatars_dir) if avatars_dir else paths.AVATARS_DIR
    if not root.is_dir():
        return None
    for ext in AVATAR_EXTS:
        cand = root / f"{pid}{ext}"
        if cand.is_file():
            return cand
    # 兼容大小写扩展名（如 .PNG / .JPG）
    low_pid = pid.lower()
    prio = {ext: idx for idx, ext in enumerate(AVATAR_EXTS)}
    best: tuple[int, Path] | None = None
    try:
        for p in root.iterdir():
            if not p.is_file():
                continue
            if p.stem.lower() != low_pid:
                continue
            rank = prio.get(p.suffix.lower())
            if rank is None:
                continue
            if best is None or rank < best[0]:
                best = (rank, p)
    except OSError:
        return None
    return best[1] if best is not None else None


def list_avatars(avatars_dir: Path | None = None) -> dict[str, Path]:
    """扫描 `avatars/` 下所有人格头像，返回 `{persona_id_lower: Path}`。"""
    root = Path(avatars_dir) if avatars_dir else paths.AVATARS_DIR
    if not root.is_dir():
        return {}
    prio = {ext: idx for idx, ext in enumerate(AVATAR_EXTS)}
    picked: dict[str, tuple[int, Path]] = {}
    try:
        for p in root.iterdir():
            if not p.is_file():
                continue
            rank = prio.get(p.suffix.lower())
            if rank is None:
                continue
            key = p.stem.lower()
            cur = picked.get(key)
            if cur is None or rank < cur[0]:
                picked[key] = (rank, p)
    except OSError:
        return {}
    return {k: v[1] for k, v in picked.items()}


def inspect_image_bytes(data: bytes) -> dict[str, Any]:
    """零依赖解析常见图片魔数与宽高（PNG / JPEG / WebP / BMP / GIF）。"""
    size = len(data)
    if size < 12:
        return {"ok": False, "fmt": "", "width": 0, "height": 0,
                "size": size, "error": "文件过小"}

    # PNG
    if data[:8] == b"\x89PNG\r\n\x1a\n" and size >= 24 and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return {"ok": w > 0 and h > 0, "fmt": "png",
                "width": int(w), "height": int(h), "size": size, "error": ""}

    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a") and size >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        return {"ok": w > 0 and h > 0, "fmt": "gif",
                "width": int(w), "height": int(h), "size": size, "error": ""}

    # BMP
    if data[:2] == b"BM" and size >= 26:
        dib_size = struct.unpack("<I", data[14:18])[0]
        if dib_size == 12:
            w, h = struct.unpack("<HH", data[18:22])
        else:
            w, h = struct.unpack("<ii", data[18:26])
        return {"ok": w > 0 and abs(h) > 0, "fmt": "bmp",
                "width": int(w), "height": abs(int(h)), "size": size, "error": ""}

    # WebP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and size >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and size >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return {"ok": True, "fmt": "webp", "width": w, "height": h,
                    "size": size, "error": ""}
        if chunk == b"VP8L" and size >= 25:
            b0, b1, b2, b3 = data[21:25]
            w = 1 + (b0 | ((b1 & 0x3F) << 8))
            h = 1 + (((b1 & 0xC0) >> 6) | (b2 << 2) | ((b3 & 0x0F) << 10))
            return {"ok": True, "fmt": "webp", "width": w, "height": h,
                    "size": size, "error": ""}
        if chunk == b"VP8 " and size >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            return {"ok": True, "fmt": "webp",
                    "width": int(w & 0x3FFF), "height": int(h & 0x3FFF),
                    "size": size, "error": ""}
        return {"ok": True, "fmt": "webp", "width": 0, "height": 0,
                "size": size, "error": ""}

    # JPEG
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 4 <= size:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < size and data[i] == 0xFF:
                i += 1
            if i >= size:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > size:
                break
            seg_len = struct.unpack(">H", data[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > size:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= size:
                    h, w = struct.unpack(">HH", data[i + 3:i + 7])
                    return {"ok": w > 0 and h > 0, "fmt": "jpg",
                            "width": int(w), "height": int(h),
                            "size": size, "error": ""}
            i += seg_len
        return {"ok": True, "fmt": "jpg", "width": 0, "height": 0,
                "size": size, "error": ""}

    return {"ok": False, "fmt": "", "width": 0, "height": 0,
            "size": size, "error": "不支持的图片格式"}


def inspect_image(path: Path) -> dict[str, Any]:
    """读取图片头部并返回规格字典。"""
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as e:
        return {"ok": False, "fmt": "", "width": 0, "height": 0,
                "size": 0, "error": repr(e)}
    return inspect_image_bytes(data)


def needs_normalization(info: dict[str, Any]) -> tuple[bool, str]:
    """判断图片是否需要转码/缩放，返回 `(是否需要, 原因)`。"""
    if not info.get("ok"):
        return True, str(info.get("error") or "无法解析头部")
    fmt = str(info.get("fmt") or "").lower()
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    size = int(info.get("size") or 0)
    if fmt not in ("jpg", "jpeg", "png"):
        return True, f"格式为 {fmt or '未知'}，需转为 jpg"
    if w <= 0 or h <= 0:
        return True, "未识别到尺寸，需重编码"
    if w != h:
        return True, f"非 1:1（{w}x{h}），需居中裁切"
    if w < MIN_PASS_SIZE or w > MAX_PASS_SIZE:
        return True, f"分辨率 {w}x{h} 不在 {MIN_PASS_SIZE}~{MAX_PASS_SIZE} 范围"
    if size > MAX_AVATAR_BYTES:
        return True, f"体积 {size // 1024} KB 超出上限"
    return False, f"原生符合规范（{w}x{h} {fmt}）"


def _find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    if _FFMPEG_FALLBACK.is_file():
        return str(_FFMPEG_FALLBACK)
    return ""


def _convert_via_pil(src: Path, dst: Path, size: int = RECOMMENDED_SIZE) -> bool:
    try:
        from PIL import Image, ImageOps  # type: ignore
    except Exception:
        return False
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w <= 0 or h <= 0:
                return False
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            if w != h:
                im = im.crop((left, top, left + side, top + side))
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            if im.size != (size, size):
                resampling = getattr(Image, "Resampling", Image).LANCZOS
                im = im.resize((size, size), resampling)
            dst.parent.mkdir(parents=True, exist_ok=True)
            im.save(dst, format="JPEG", quality=92, optimize=True)
        return dst.is_file() and dst.stat().st_size > 0
    except Exception:
        return False


def _convert_via_ffmpeg(src: Path, dst: Path, size: int = RECOMMENDED_SIZE) -> bool:
    exe = _find_ffmpeg()
    if not exe:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 先取最大居中正方形，再 Lanczos 缩放到 640x640，白底合成透明通道后输出高质量 JPG
    vf = (
        f"color=white:s={size}x{size}[bg];"
        f"[0:v]crop='min(iw,ih)':'min(iw,ih)',"
        f"scale={size}:{size}:flags=lanczos[fg];"
        f"[bg][fg]overlay=shortest=1:format=auto,format=yuvj420p"
    )
    cmd = [
        exe, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src), "-filter_complex", vf,
        "-frames:v", "1", "-q:v", "2", str(dst),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=25)
        return res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0
    except Exception:
        return False


def _convert_via_powershell(src: Path, dst: Path, size: int = RECOMMENDED_SIZE) -> bool:
    """Windows .NET System.Drawing 兜底（当 PIL/ffmpeg 不可用时）。"""
    if os.name != "nt":
        return False
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    s_esc = str(src).replace("'", "''")
    d_esc = str(dst).replace("'", "''")
    script = (
        "Add-Type -AssemblyName System.Drawing; "
        f"$img = [System.Drawing.Image]::FromFile('{s_esc}'); "
        "try { "
        "$w = $img.Width; $h = $img.Height; $side = [Math]::Min($w, $h); "
        "$lx = [int](($w - $side) / 2); $ty = [int](($h - $side) / 2); "
        f"$bmp = New-Object System.Drawing.Bitmap({size}, {size}); "
        "try { "
        "$g = [System.Drawing.Graphics]::FromImage($bmp); "
        "try { "
        "$g.Clear([System.Drawing.Color]::White); "
        "$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
        "$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality; "
        "$g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality; "
        f"$destRect = New-Object System.Drawing.Rectangle(0, 0, {size}, {size}); "
        "$srcRect = New-Object System.Drawing.Rectangle($lx, $ty, $side, $side); "
        "$g.DrawImage($img, $destRect, $srcRect, [System.Drawing.GraphicsUnit]::Pixel); "
        "} finally { $g.Dispose() }; "
        "$enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | "
        "Where-Object { $_.MimeType -eq 'image/jpeg' } | Select-Object -First 1; "
        "$ep = New-Object System.Drawing.Imaging.EncoderParameters(1); "
        "$ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, 92L); "
        f"$bmp.Save('{d_esc}', $enc, $ep); "
        "} finally { $bmp.Dispose() } "
        "} finally { $img.Dispose() }"
    )
    try:
        res = subprocess.run([ps, "-NoProfile", "-Command", script],
                             capture_output=True, timeout=25)
        return res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0
    except Exception:
        return False


def prepare_avatar_upload(src: Path, *,
                          temp_dir: Path | None = None,
                          target_size: int = RECOMMENDED_SIZE) -> tuple[Path, bool, str]:
    """准备用于上传的头像路径。

    返回 `(upload_path, is_temp, note)`：
    - 若原图已满足 1:1、512~1024、JPG/PNG 且 ≤2MB，直接返回 `(src, False, ...)`；
    - 否则在临时目录生成 `target_size x target_size` 的 JPG 文件返回 `(tmp, True, ...)`，
      **绝不修改 `src`**；调用方负责在上传完成后清理 `tmp`。
    """
    p = Path(src)
    info = inspect_image(p)
    need, reason = needs_normalization(info)
    if not need:
        return p, False, reason

    tdir = Path(temp_dir) if temp_dir else (paths.ROOT / "temp" / "avatar_upload")
    tdir.mkdir(parents=True, exist_ok=True)
    tmp = tdir / f"av_{p.stem}_{uuid.uuid4().hex[:8]}.jpg"

    for label, fn in (("PIL", _convert_via_pil),
                      ("ffmpeg", _convert_via_ffmpeg),
                      ("System.Drawing", _convert_via_powershell)):
        if fn(p, tmp, size=target_size):
            return tmp, True, f"{reason} → 已按 {target_size}x{target_size} jpg 临时规整（{label}）"

    tmp.unlink(missing_ok=True)
    return p, False, f"{reason}（转码器不可用，回退原图上传）"


# ---------------------------------------------------------------------- QQ 资料同步器

class QQProfileSyncer:
    """按实例维度防抖合并、幂等去重地同步 QQ 昵称与头像。"""

    def __init__(self, plugin: Any, *,
                 cache_path: Path | None = None,
                 avatars_dir: Path | None = None,
                 temp_dir: Path | None = None) -> None:
        self.plugin = plugin
        self.avatars_dir = Path(avatars_dir) if avatars_dir else paths.AVATARS_DIR
        self.temp_dir = Path(temp_dir) if temp_dir else (paths.ROOT / "temp" / "avatar_upload")
        self.cache = JsonMap(cache_path or (paths.STATE_DIR / "_qq_profile_sync.json"))
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending: dict[str, Any] = {}
        self._timers: dict[str, asyncio.Task] = {}
        self._avatar_cooldown_until: dict[str, float] = {}

    def _lock_of(self, inst: str) -> asyncio.Lock:
        lk = self._locks.get(inst)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[inst] = lk
        return lk

    def _cfg(self, key: str, default: Any, inst: str) -> Any:
        fn = getattr(self.plugin, "_cfg", None)
        if callable(fn):
            try:
                return fn(key, default, inst=inst)
            except TypeError:
                return fn(key, default)
            except Exception:
                pass
        return default

    def _all_inst_ids(self, inst: str = "") -> list[str]:
        if inst:
            return [str(inst).strip()]
        store = getattr(self.plugin, "_inst_store", None)
        if store is not None:
            ids = [d["id"] for d in store.discover() if d.get("enabled", True)]
            if ids:
                return ids
            loaded = store.loaded_ids()
            if loaded:
                return loaded
        cfgs = getattr(self.plugin, "_inst_cfgs", None) or {}
        if cfgs:
            return list(cfgs.keys())
        di = str(getattr(self.plugin, "_default_inst", "") or "").strip()
        return [di] if di else []

    def _default_doc_for(self, inst: str):
        pid = str(self._cfg("persona_current", "", inst=inst) or "").strip()
        personas = getattr(self.plugin, "personas", None)
        if personas is None:
            return None
        doc = personas.resolve(pid) if pid else None
        if doc is not None:
            return doc
        pool = getattr(self.plugin, "_persona_pool", None)
        if pool is not None:
            picked = pool.resolve_default(inst, personas.all(), "")
            if picked is not None:
                return picked
        all_docs = personas.all()
        return all_docs[0] if all_docs else None

    @staticmethod
    async def resolve_bot_uid(bot: Any) -> str:
        """动态获取机器人自身 QQ 号。"""
        if bot is None:
            return ""
        if hasattr(bot, "call_action"):
            try:
                info = await bot.call_action("get_login_info")
                uid = str((info or {}).get("user_id") or "").strip()
                if uid:
                    return uid
            except Exception:
                pass
        sid = getattr(bot, "self_id", "")
        return str(sid).strip() if isinstance(sid, (int, str)) and str(sid).strip() else ""

    @staticmethod
    async def _call(bot: Any, action: str, **params: Any) -> Any:
        fn = getattr(bot, action, None)
        if callable(fn):
            return await fn(**params)
        return await bot.call_action(action, **params)

    def _resolve_avatar_path(self, inst: str, doc: Any) -> tuple[Path | None, str]:
        p = find_avatar(getattr(doc, "id", ""), self.avatars_dir)
        if p is not None:
            return p, "direct"
        policy = str(self._cfg("qq_avatar_missing_policy", "keep", inst=inst) or "keep").strip()
        if policy == "fallback_default":
            def_pid = str(self._cfg("persona_current", "", inst=inst) or "").strip()
            if def_pid and def_pid != getattr(doc, "id", ""):
                fp = find_avatar(def_pid, self.avatars_dir)
                if fp is not None:
                    return fp, f"fallback:{def_pid}"
        return None, "missing"

    @staticmethod
    def _file_sig(path: Path) -> str:
        st = path.stat()
        return f"{path.resolve()}|{st.st_mtime_ns}|{st.st_size}"

    # ------------------------------------------------------------ 同步调度

    def schedule_for_umo(self, umo: str, doc: Any = None, *, delay_s: float = 0.4) -> None:
        inst = _inst_of_umo(umo) if umo else ""
        if not inst:
            inst = str(getattr(self.plugin, "_default_inst", "") or "").strip()
        if inst:
            self.schedule(inst, doc, delay_s=delay_s)

    def schedule(self, inst: str, doc: Any = None, *, delay_s: float = 0.4) -> None:
        """按实例短防抖合并同步任务（连续/整组切人格仅执行最后一次）。"""
        iid = str(inst or "").strip()
        if not iid or doc is None:
            return
        if not bool(self._cfg("sync_qq_profile_on_switch", True, inst=iid)):
            return
        self._pending[iid] = doc
        old = self._timers.get(iid)
        if old is not None and not old.done():
            old.cancel()

        async def _debounced() -> None:
            try:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                target = self._pending.pop(iid, None)
                if target is not None:
                    await self.sync_instance(iid, target)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"[chatcore_neo] QQ 资料同步调度异常（{iid}）: {e!r}")

        spawn = getattr(self.plugin, "_spawn", None)
        if callable(spawn):
            task = spawn(_debounced())
            if isinstance(task, asyncio.Task):
                self._timers[iid] = task
        else:
            try:
                loop = asyncio.get_running_loop()
                self._timers[iid] = loop.create_task(_debounced())
            except RuntimeError:
                pass

    async def sync_instance(self, inst: str, doc: Any = None, *,
                            bot: Any = None, force: bool = False) -> dict[str, Any]:
        """对指定实例执行一次 QQ 昵称 + 头像同步。"""
        iid = str(inst or "").strip()
        if not iid:
            return {"inst": "", "status": "skip:实例为空"}
        if not bool(self._cfg("sync_qq_profile_on_switch", True, inst=iid)):
            return {"inst": iid, "status": "skip:未开启同步"}
        target_doc = doc or self._default_doc_for(iid)
        if target_doc is None:
            return {"inst": iid, "status": "skip:无人格"}

        async with self._lock_of(iid):
            if bot is None:
                get_cli = getattr(self.plugin, "_platform_client", None)
                bot = get_cli(iid) if callable(get_cli) else None
            if bot is None:
                return {"inst": iid, "status": f"fail:找不到实例 {iid} 的平台客户端"}
            if not (hasattr(bot, "call_action") or hasattr(bot, "set_qq_profile")):
                return {"inst": iid, "status": f"fail:客户端 {type(bot).__name__} 不支持调用 OneBot 接口"}

            cached = dict(self.cache.get(iid) or {})
            nick_tpl = str(self._cfg("qq_nickname_template", "{name}", inst=iid) or "").strip()
            target_nick = nick_tpl.replace("{name}", target_doc.display_name).strip() if nick_tpl else ""
            nick_res = "skip:未配置模板"

            if target_nick:
                if not force and cached.get("nickname") == target_nick:
                    nick_res = "skip:昵称未变化"
                else:
                    try:
                        await self._call(bot, "set_qq_profile", nickname=target_nick)
                        cached["nickname"] = target_nick
                        cached["persona_id"] = target_doc.id
                        cached["updated_ts"] = time.time()
                        self.cache.set(iid, cached)
                        nick_res = "ok"
                        logger.info(f"[chatcore_neo] QQ 昵称已设为 {target_nick}（实例={iid}）")
                    except Exception as e:
                        nick_res = f"fail:{e!r}"
                        logger.warning(f"[chatcore_neo] 设置 QQ 昵称 {target_nick} 失败（{iid}）: {e!r}")

            av_res = "skip:未开启头像同步"
            if bool(self._cfg("sync_qq_avatar_on_switch", True, inst=iid)):
                av_path, av_src = self._resolve_avatar_path(iid, target_doc)
                if av_path is None:
                    av_res = "skip:无对应头像文件"
                else:
                    sig = self._file_sig(av_path)
                    if not force and cached.get("avatar_sig") == sig:
                        av_res = "skip:头像未变化"
                    elif not force and time.monotonic() < self._avatar_cooldown_until.get(iid, 0.0):
                        av_res = "skip:头像接口冷却中"
                    else:
                        upload_path, is_temp, note = await asyncio.to_thread(
                            prepare_avatar_upload, av_path, temp_dir=self.temp_dir
                        )
                        try:
                            await self._call(bot, "set_qq_avatar", file=str(upload_path))
                            cached["avatar_sig"] = sig
                            cached["persona_id"] = target_doc.id
                            cached["updated_ts"] = time.time()
                            self.cache.set(iid, cached)
                            self._avatar_cooldown_until.pop(iid, None)
                            av_res = "ok"
                            logger.info(
                                f"[chatcore_neo] QQ 头像已设为 {av_path.name}"
                                f"（实例={iid}，来源={av_src}，{note}）"
                            )
                        except Exception as e:
                            self._avatar_cooldown_until[iid] = time.monotonic() + DEFAULT_COOLDOWN_S
                            av_res = f"fail:{e!r}"
                            logger.warning(
                                f"[chatcore_neo] 设置 QQ 头像 {av_path.name} 失败（{iid}）: {e!r}"
                            )
                        finally:
                            if is_temp:
                                try:
                                    upload_path.unlink(missing_ok=True)
                                except OSError:
                                    pass

            status = "ok" if (nick_res == "ok" or av_res == "ok") else (
                nick_res if nick_res.startswith("fail:") else (
                    av_res if av_res.startswith("fail:") else "skip"
                )
            )
            return {
                "inst": iid,
                "persona": target_doc.id,
                "nickname": target_nick,
                "nickname_status": nick_res,
                "avatar_status": av_res,
                "status": status,
            }

    async def sync_all_instances(self, inst: str = "", *, force: bool = False) -> dict[str, Any]:
        """对齐所有启用实例（或指定实例）的 QQ 昵称与头像。"""
        targets = self._all_inst_ids(inst)
        ok = skip = fail = 0
        details: list[dict[str, Any]] = []
        reasons: dict[str, int] = {}
        fail_insts: list[str] = []
        for iid in targets:
            res = await self.sync_instance(iid, None, force=force)
            details.append(res)
            st = str(res.get("status") or "")
            if st == "ok":
                ok += 1
            elif st.startswith("fail:"):
                fail += 1
                fail_insts.append(iid)
                k = st[5:]
                reasons[k] = reasons.get(k, 0) + 1
            else:
                skip += 1
                reasons[st] = reasons.get(st, 0) + 1
        return {
            "total": len(targets), "ok": ok, "skipped": skip, "failed": fail,
            "reasons": reasons, "fail_insts": fail_insts, "details": details,
        }

    # ------------------------------------------------------------ 一次性清空群名片

    async def clear_group_cards(self, inst: str = "", group_id: str = "") -> dict[str, Any]:
        """清空机器人所在群的群名片（使群内显示统一回退为 QQ 昵称）。"""
        targets = self._all_inst_ids(inst)
        total_groups = cleared = skipped = failed = 0
        details: list[dict[str, Any]] = []
        reasons: dict[str, int] = {}

        for iid in targets:
            get_cli = getattr(self.plugin, "_platform_client", None)
            bot = get_cli(iid) if callable(get_cli) else None
            if bot is None:
                failed += 1
                reasons["找不到平台客户端"] = reasons.get("找不到平台客户端", 0) + 1
                details.append({"inst": iid, "status": "fail:找不到平台客户端"})
                continue
            uid = await self.resolve_bot_uid(bot)
            if not uid:
                failed += 1
                reasons["拿不到机器人 QQ"] = reasons.get("拿不到机器人 QQ", 0) + 1
                details.append({"inst": iid, "status": "fail:拿不到机器人 QQ"})
                continue

            gids: list[str] = []
            if group_id:
                gids = [str(group_id).strip()]
            else:
                try:
                    gl = await self._call(bot, "get_group_list")
                    for item in (gl or []):
                        gid = str((item or {}).get("group_id") or "").strip()
                        if gid:
                            gids.append(gid)
                except Exception as e:
                    failed += 1
                    k = f"get_group_list失败:{e!r}"
                    reasons[k] = reasons.get(k, 0) + 1
                    details.append({"inst": iid, "status": f"fail:{k}"})
                    continue

            inst_ok = inst_skip = inst_fail = 0
            for gid in gids:
                total_groups += 1
                try:
                    await self._call(bot, "set_group_card",
                                     group_id=int(gid), user_id=int(uid), card="")
                    cleared += 1
                    inst_ok += 1
                except Exception as e:
                    s = str(e).lower()
                    if "not found" in s or "1200" in s or "不存在" in str(e):
                        skipped += 1
                        inst_skip += 1
                    else:
                        failed += 1
                        inst_fail += 1
                        k = repr(e)
                        reasons[k] = reasons.get(k, 0) + 1
            logger.info(
                f"[chatcore_neo] 清空群名片完成（实例={iid}）："
                f"成功 {inst_ok} / 跳过 {inst_skip} / 失败 {inst_fail}"
            )
            details.append({
                "inst": iid, "uid": uid, "groups": len(gids),
                "cleared": inst_ok, "skipped": inst_skip, "failed": inst_fail,
            })

        return {
            "total_insts": len(targets), "total_groups": total_groups,
            "cleared": cleared, "skipped": skipped, "failed": failed,
            "reasons": reasons, "details": details,
        }

    # ------------------------------------------------------------ 抓取在线实例默认头像

    @staticmethod
    def _download_qq_avatar(uid: str) -> bytes:
        url = f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req, timeout=15) as resp:
            return resp.read()

    async def fetch_online_default_avatars(self, inst: str = "", *,
                                           overwrite: bool = False) -> dict[str, Any]:
        """从在线实例抓取各自当前 QQ 头像，按默认人格 id 存进 `avatars/`。"""
        self.avatars_dir.mkdir(parents=True, exist_ok=True)
        targets = self._all_inst_ids(inst)
        saved = skipped = failed = 0
        details: list[dict[str, Any]] = []

        for iid in targets:
            doc = self._default_doc_for(iid)
            if doc is None:
                skipped += 1
                details.append({"inst": iid, "status": "skip:未配置默认人格"})
                continue
            existing = find_avatar(doc.id, self.avatars_dir)
            if existing is not None and not overwrite:
                skipped += 1
                details.append({"inst": iid, "persona": doc.id,
                                "file": existing.name, "status": "skip:已存在头像"})
                continue

            get_cli = getattr(self.plugin, "_platform_client", None)
            bot = get_cli(iid) if callable(get_cli) else None
            if bot is None:
                failed += 1
                details.append({"inst": iid, "persona": doc.id,
                                "status": "fail:找不到平台客户端"})
                continue
            uid = await self.resolve_bot_uid(bot)
            if not uid:
                failed += 1
                details.append({"inst": iid, "persona": doc.id,
                                "status": "fail:拿不到机器人 QQ"})
                continue

            try:
                raw = await asyncio.to_thread(self._download_qq_avatar, uid)
            except Exception as e:
                failed += 1
                details.append({"inst": iid, "uid": uid, "persona": doc.id,
                                "status": f"fail:下载失败 {e!r}"})
                continue

            info = inspect_image_bytes(raw)
            if not info.get("ok"):
                failed += 1
                details.append({"inst": iid, "uid": uid, "persona": doc.id,
                                "status": f"fail:无效图片 {info.get('error')}"})
                continue

            ext = ".png" if info["fmt"] == "png" else ".jpg"
            dst = self.avatars_dir / f"{doc.id}{ext}"
            dst.write_bytes(raw)

            cached = dict(self.cache.get(iid) or {})
            cached["avatar_sig"] = self._file_sig(dst)
            cached["persona_id"] = doc.id
            cached["updated_ts"] = time.time()
            self.cache.set(iid, cached)

            saved += 1
            logger.info(
                f"[chatcore_neo] 已抓取在线实例默认头像：{iid} (QQ={uid}) → {dst.name}"
                f" ({info['width']}x{info['height']} {info['fmt']})"
            )
            details.append({
                "inst": iid, "uid": uid, "persona": doc.id,
                "file": dst.name, "width": info["width"], "height": info["height"],
                "fmt": info["fmt"], "status": "ok",
            })

        return {
            "total": len(targets), "saved": saved, "skipped": skipped,
            "failed": failed, "avatars_dir": str(self.avatars_dir), "details": details,
        }
