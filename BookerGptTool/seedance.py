"""SeedanceClient — Seedance (火山方舟 Ark) API client.

Ported from ``BookerAutoVideo/seedance.py`` (requests-based, no seedance-sdk).
Wraps 文生图 (text-to-image, synchronous), 图生视频 (image-to-video, async task
with polling), URL fetch, and download.

Every Seedance call site in this CLI routes through ``SeedanceClient``'s
functions. Configuration comes from the global Seedance arguments
(``-sk/--seedance-key``, ``-sh/--seedance-host``, ``-sm/--seedance-model``,
``--poll-timeout``), falling back to ``SEEDANCE_API_KEY`` / ``SEEDANCE_BASE_URL``
/ ``SEEDANCE_MODEL``.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import re
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = 'https://ark.cn-beijing.volces.com/api/v3'

# 便捷别名 → 方舟真实模型 ID。未命中则原样透传（视为已是真实模型 ID / 接入点 ID）。
_MODEL_ALIASES = {
    # 视频（Seedance）
    'seedance-2.0': 'doubao-seedance-2-0-260128',
    'seedance-2.0-fast': 'doubao-seedance-2-0-fast-260128',
    'seedance-2.0-mini': 'doubao-seedance-2-0-mini-260128',
    'seedance-1.5': 'doubao-seedance-1-5-pro-251215',
    # 图片（Seedream）
    'seedance-image': 'doubao-seedream-5-0-lite-260128',
    'seedream': 'doubao-seedream-5-0-lite-260128',
    'seedream-5.0': 'doubao-seedream-5-0-lite-260128',
    'seedream-4.0': 'doubao-seedream-4-0-250828',
}

# 图片像素档位表：方舟 Seedream 图像模型要求总像素落在 [3,686,400, 16,777,216]。
_IMAGE_SIZE_TABLE = {
    '1080p': {
        '1:1': '1024x1024', '16:9': '1376x768', '9:16': '768x1376',
        '4:3': '1184x896', '3:4': '896x1184', '3:2': '1248x832',
        '2:3': '832x1248', '21:9': '1568x672', '3:1': '1728x576', '1:3': '576x1728',
    },
    '2k': {
        '1:1': '2048x2048', '16:9': '2720x1536', '9:16': '1536x2720',
        '4:3': '2368x1760', '3:4': '1760x2368', '3:2': '2496x1664',
        '2:3': '1664x2496', '21:9': '3136x1344', '3:1': '3552x1184', '1:3': '1184x3552',
    },
    '4k': {
        '1:1': '4096x4096', '16:9': '5472x3072', '9:16': '3072x5472',
        '4:3': '4736x3552', '3:4': '3552x4736', '3:2': '4992x3328',
        '2:3': '3328x4992', '21:9': '6272x2688', '3:1': '7104x2368', '1:3': '2368x7104',
    },
}


class SeedanceError(Exception):
    """Seedance API 错误基类。"""


class SeedanceAuthError(SeedanceError):
    """鉴权失败（401/403）或未配置 API Key。"""


class SeedanceTimeoutError(SeedanceError):
    """轮询超时。"""


def _resolve_model(name: Optional[str], default: str) -> str:
    name = name or default
    return _MODEL_ALIASES.get(name, name)


def _norm_tier(resolution: str) -> str:
    """分辨率档位归一：'4k'→4k；'1080p'→1080p；其余（480p/720p/2k/空）→2k。"""
    r = (resolution or '').lower()
    if r in ('4k', '4k-ultra'):
        return '4k'
    if r == '1080p':
        return '1080p'
    return '2k'


def _image_size(ratio: str, resolution: str = '1080p') -> str:
    """由画幅与分辨率档位推出图像像素尺寸（宽x高），保证对 Seedream 合法。"""
    table = _IMAGE_SIZE_TABLE[_norm_tier(resolution)]
    return table.get(ratio, table['16:9'])


def _ratio_res_to_size(ratio: str, resolution: str = '1080p') -> str:
    """(宽高比, 分辨率档位) → 'WxH'。未知宽高比/档位时回退到 16:9 该档。"""
    return _image_size(ratio, resolution)


_RATIO_ORDER = ['1:1', '16:9', '9:16', '4:3', '3:4', '3:2', '2:3', '21:9', '3:1', '1:3']


def _ratio_aspect(ratio: str) -> float:
    a, b = ratio.split(':')
    return float(a) / float(b)


def _size_parts(size) -> Optional[Tuple[int, int]]:
    m = re.match(r'\s*(\d+)\s*[x×]\s*(\d+)', str(size or '').lower())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _size_to_ratio_res(size, default_res: str = '2k') -> Tuple[str, str]:
    """把 'WxH' 像素串转成 (宽高比, 分辨率档位)。

    宽高比按 aspect 就近匹配；档位在同宽高比下按像素量就近匹配。
    解析失败时回退 ('16:9', norm(default_res))。
    """
    wh = _size_parts(size)
    if not wh:
        return '16:9', _norm_tier(default_res)
    W, H = wh
    target_aspect = W / H if H else 1.0
    target_px = W * H
    ratio = min(_RATIO_ORDER, key=lambda r: abs(_ratio_aspect(r) - target_aspect))
    tier = _norm_tier(default_res)
    best_d = None
    for t in _IMAGE_SIZE_TABLE:
        cw, ch = _size_parts(_IMAGE_SIZE_TABLE[t][ratio])
        d = abs(cw * ch - target_px)
        if best_d is None or d < best_d:
            tier, best_d = t, d
    return ratio, tier


def _ark_error_msg(resp) -> str:
    """从方舟/网关错误响应里提取可读原因（error.code/message / api_error_*）。"""
    try:
        data = resp.json()
    except Exception:
        return resp.text[:500]
    if not isinstance(data, dict):
        return str(data)[:500]
    err = data.get('error') or {}
    if isinstance(err, dict) and (err.get('message') or err.get('code')):
        return f"{err.get('code', '')}: {err.get('message', '')}".strip(': ')
    if data.get('api_error_message'):
        return f"{data.get('api_error_code', '')}: {data['api_error_message']}".strip(': ')
    if data.get('message'):
        return str(data['message'])
    return str(data)[:500]


def _to_image_ref(path_or_url) -> str:
    """把图片入参规范为方舟可接受的引用：bytes / URL / asset:// / data URI / 本地文件。"""
    if isinstance(path_or_url, (bytes, bytearray)):
        return f'data:image/png;base64,{base64.b64encode(bytes(path_or_url)).decode("ascii")}'
    s = (path_or_url or '').strip()
    if s.startswith(('http://', 'https://', 'data:', 'asset://')):
        return s
    p = Path(s)
    if p.exists() and p.is_file():
        mime = (mimetypes.guess_type(str(p))[0] or 'image/jpeg').lower()
        b64 = base64.b64encode(p.read_bytes()).decode('ascii')
        return f'data:{mime};base64,{b64}'
    return s


def _to_audio_ref(path_or_url: str) -> str:
    """把音频入参规范为方舟可接受的引用：URL / asset:// / data URI；本地音频文件转 data URI。"""
    s = (path_or_url or '').strip()
    if s.startswith(('http://', 'https://', 'data:', 'asset://')):
        return s
    p = Path(s)
    if p.exists() and p.is_file():
        mime = (mimetypes.guess_type(str(p))[0] or 'audio/mp3').lower()
        b64 = base64.b64encode(p.read_bytes()).decode('ascii')
        logger.info(f'本地音频转 data URI：{p.name} -> {mime} ({len(b64)} 字符 base64)')
        return f'data:{mime};base64,{b64}'
    return s


class SeedanceClient:
    """Seedance API 客户端（requests 同步封装）。"""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 model: str = 'seedance-2.0', timeout: int = 600,
                 poll_interval: int = 3) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.model = model
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._request_timeout = 60.0
        self._http = requests.Session()
        self._http.headers.update({
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
        })
        self._image_results: dict = {}

    # ── 通用：从方舟错误响应里提取可读信息 ─────────────────────────
    def _ark_error(self, resp: "requests.Response", ctx: str) -> str:
        try:
            data = resp.json()
            err = data.get('error') or {}
            msg = err.get('message') or data.get('message') or str(data)
            code = err.get('code') or data.get('code')
            return f'{code}: {msg}' if code else msg
        except Exception:
            return resp.text[:500]

    def _check(self, resp: "requests.Response", ctx: str) -> None:
        if resp.status_code in (401, 403):
            raise SeedanceAuthError(
                f'Seedance 鉴权失败（{resp.status_code}）：请检查 API Key 与 Base URL。'
                f'详情：{self._ark_error(resp, ctx)}')
        if resp.status_code >= 400:
            raise SeedanceError(f'{ctx}（HTTP {resp.status_code}）：{self._ark_error(resp, ctx)}')

    # ── 文生图（S4）：方舟 images/generations 为同步接口 ────────────
    def create_image_task(self, prompt: str, ratio: str = '16:9',
                          resolution: str = '1080p', model: Optional[str] = None,
                          ref_images: Optional[List] = None) -> str:
        """创建文生图任务（同步生成，返回本地任务句柄 id）。
        ref_images 非空时为参考图生图（图生图）：经 _to_image_ref 规范化后放入 image 字段。"""
        model_id = _resolve_model(model, self.model)
        size = _image_size(ratio, resolution)
        payload = {'model': model_id, 'prompt': prompt, 'size': size,
                   'response_format': 'url', 'watermark': False}
        refs = [_to_image_ref(r) for r in (ref_images or []) if r]
        if refs:
            payload['image'] = refs
        try:
            resp = self._http.post(f'{self.base_url}/images/generations',
                                   json=payload, timeout=self._request_timeout)
        except Exception as e:
            raise SeedanceError(f'创建文生图任务失败：{e}') from e
        self._check(resp, '创建文生图任务失败')
        data = resp.json()
        items = data.get('data') or []
        url = items[0].get('url') if items else None
        if not url:
            raise SeedanceError(f'文生图响应中无图片 URL：{str(data)[:500]}')
        task_id = uuid.uuid4().hex
        self._image_results[task_id] = url
        return task_id

    def wait_image_task(self, task_id: str, timeout: Optional[int] = None,
                        poll_interval: Optional[int] = None) -> str:
        image_url = self._image_results.get(task_id)
        if image_url:
            return image_url
        raise SeedanceError(f'文生图任务句柄无效（task_id={task_id}），请重新创建')

    def download_image(self, url: str, dest_path: str) -> str:
        return self._download_file(url, dest_path, what='图片', max_retries=1)

    def call_tti(self, text: str, model_name: Optional[str] = None,
                 ratio: str = '16:9', resolution: str = '1080p') -> bytes:
        """文生图（同步）一次：提交 → 取图片 URL → 下载为 bytes。失败抛 SeedanceError。"""
        task_id = self.create_image_task(text, ratio=ratio, resolution=resolution, model=model_name)
        url = self.wait_image_task(task_id)
        resp = self._http.get(url, timeout=self._request_timeout, allow_redirects=True)
        resp.raise_for_status()
        return resp.content

    def call_tti_retry(self, text: str, model_name: Optional[str] = None,
                       ratio: str = '16:9', resolution: str = '1080p',
                       retry: int = 10, nothrow: bool = True) -> Optional[bytes]:
        """文生图带重试：成功返回 bytes；失败按 nothrow 决定返回 None 或抛出。"""
        for i in range(max(1, retry)):
            try:
                return self.call_tti(text, model_name, ratio, resolution)
            except KeyboardInterrupt:
                raise
            except Exception as ex:
                logger.debug(f'Seedance 文生图重试 {i + 1}/{retry}: {ex}')
                if i == retry - 1 and not nothrow:
                    raise
        return None

    def call_iti(self, text: str, model_name: Optional[str] = None,
                 ref_imgs: Optional[List] = None,
                 ratio: str = '16:9', resolution: str = '1080p') -> bytes:
        """参考图生图（图生图，同步）一次：以 ref_imgs 为参考图 + 提示词 → 出图 bytes。

        参考图（本地路径 / URL / data URI / bytes）经 _to_image_ref 规范化后走
        images/generations 的 image 字段；ref_imgs 为空则退化为纯文生图。
        """
        refs = [r for r in (ref_imgs or []) if r]
        task_id = self.create_image_task(text, ratio=ratio, resolution=resolution,
                                         model=model_name, ref_images=refs or None)
        url = self.wait_image_task(task_id)
        resp = self._http.get(url, timeout=self._request_timeout, allow_redirects=True)
        resp.raise_for_status()
        return resp.content

    def call_iti_retry(self, text: str, model_name: Optional[str] = None,
                       ref_imgs: Optional[List] = None,
                       ratio: str = '16:9', resolution: str = '1080p',
                       retry: int = 10, nothrow: bool = True) -> Optional[bytes]:
        """参考图生图带重试：成功返回 bytes；失败按 nothrow 决定返回 None 或抛出。"""
        for i in range(max(1, retry)):
            try:
                return self.call_iti(text, model_name, ref_imgs, ratio, resolution)
            except KeyboardInterrupt:
                raise
            except Exception as ex:
                logger.debug(f'Seedance 参考图生图重试 {i + 1}/{retry}: {ex}')
                if i == retry - 1 and not nothrow:
                    raise
        return None

    # ── 图生视频（S7）：方舟 contents/generations/tasks 异步任务 ────
    def create_video_task(self, prompt: str, *, duration: int = 8,
                          resolution: str = '1080p', ratio: str = '16:9',
                          audio: bool = True, model: Optional[str] = None,
                          first_frame: Optional[str] = None,
                          audio_ref: Optional[str] = None,
                          ref_images: Optional[List[str]] = None,
                          max_ref_images: int = 9) -> str:
        """创建图生视频任务，返回方舟真实任务 id。"""
        model_id = _resolve_model(model, self.model)
        content: List[dict] = [{'type': 'text', 'text': prompt}]
        if first_frame:
            content.append({'type': 'image_url',
                           'image_url': {'url': _to_image_ref(first_frame)},
                           'role': 'first_frame'})
        refs = list(ref_images or [])
        if len(refs) > max_ref_images:
            logger.warning(f'参考图数量 {len(refs)} 超过上限 {max_ref_images}，截断')
            refs = refs[:max_ref_images]
        for ref in refs:
            content.append({'type': 'image_url',
                           'image_url': {'url': _to_image_ref(ref)},
                           'role': 'reference_image'})
        if audio_ref:
            content.append({'type': 'audio_url',
                           'audio_url': {'url': _to_audio_ref(audio_ref)},
                           'role': 'reference_audio'})
        payload = {'model': model_id, 'content': content, 'ratio': ratio,
                   'duration': duration, 'resolution': resolution,
                   'generate_audio': bool(audio_ref) or audio, 'watermark': False}
        try:
            resp = self._http.post(f'{self.base_url}/contents/generations/tasks',
                                   json=payload, timeout=self._request_timeout)
        except Exception as e:
            raise SeedanceError(f'创建图生视频任务失败：{e}') from e
        self._check(resp, '创建图生视频任务失败')
        task_id = resp.json().get('id')
        if not task_id:
            raise SeedanceError(f'图生视频响应中无任务 id：{_ark_error_msg(resp)}')
        return task_id

    def wait_video_task(self, task_id: str, timeout: Optional[int] = None,
                        poll_interval: Optional[int] = None) -> str:
        """轮询图生视频任务直到终态，返回生成视频的 URL。"""
        timeout = timeout or self.timeout
        poll_interval = poll_interval or self.poll_interval
        url = f'{self.base_url}/contents/generations/tasks/{task_id}'
        start = time.time()
        while time.time() - start < timeout:
            try:
                resp = self._http.get(url, timeout=self._request_timeout)
            except Exception as e:
                logger.warning(f'查询图生视频任务失败：{e}，继续轮询')
                time.sleep(poll_interval)
                continue
            if resp.status_code in (401, 403):
                raise SeedanceAuthError(f'Seedance 鉴权失败（{resp.status_code}）：请检查 API Key 与 Base URL')
            if resp.status_code >= 400:
                logger.warning(f'查询失败（HTTP {resp.status_code}）：{self._ark_error(resp, "查询任务")}，继续轮询')
                time.sleep(poll_interval)
                continue
            data = resp.json()
            status = data.get('status')
            if status == 'succeeded':
                video_url = (data.get('content') or {}).get('video_url')
                if not video_url:
                    raise SeedanceError(f'图生视频任务成功但无 video_url：{str(data)[:500]}')
                return video_url
            if status in ('failed', 'cancelled', 'expired'):
                err = data.get('error') or {}
                reason = err.get('message') if isinstance(err, dict) else str(err) or 'Unknown error'
                raise SeedanceError(f'图生视频任务 {status}：{reason}（task_id={task_id}）')
            time.sleep(poll_interval)
        raise SeedanceTimeoutError(f'图生视频轮询超时（{timeout}s），task_id={task_id} 可能仍在运行')

    def download_video(self, url: str, dest_path: str, max_retries: int = 3) -> str:
        return self._download_file(url, dest_path, what='视频', max_retries=max_retries)

    # ── 内部：流式下载（幂等 + 可选重试）────────────────────────────
    def _download_file(self, url: str, dest_path: str, what: str,
                       max_retries: int = 1) -> str:
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.stat().st_size > 0:
            return str(dest)
        last_exc = None
        for attempt in range(max_retries):
            try:
                with self._http.get(url, stream=True, timeout=(30, 120),
                                    allow_redirects=True) as resp:
                    resp.raise_for_status()
                    with open(dest, 'wb') as f:
                        for chunk in resp.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)
                if dest.stat().st_size == 0:
                    raise SeedanceError(f'下载{what}为空')
                return str(dest)
            except Exception as e:
                last_exc = e
                if attempt == max_retries - 1:
                    break
                time.sleep(2 ** attempt)
        raise SeedanceError(f'下载{what}失败（重试 {max_retries} 次后）：{last_exc}')

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def __enter__(self) -> "SeedanceClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def create_client_from_args(args) -> SeedanceClient:
    """从命令行参数创建 SeedanceClient（优先级：CLI > 环境变量 > 默认值）。"""
    api_key = getattr(args, 'seedance_key', None) or os.environ.get('SEEDANCE_API_KEY')
    base_url = getattr(args, 'seedance_host', None) \
        or os.environ.get('SEEDANCE_BASE_URL', DEFAULT_BASE_URL)
    model = getattr(args, 'seedance_model', None) \
        or os.environ.get('SEEDANCE_MODEL', 'seedance-2.0')
    poll_timeout = getattr(args, 'poll_timeout', 600)

    if not api_key:
        raise SeedanceAuthError('未配置 Seedance API Key（--seedance-key 或 SEEDANCE_API_KEY）')

    return SeedanceClient(api_key=api_key, base_url=base_url,
                          model=model, timeout=poll_timeout)
