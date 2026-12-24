import pymupdf as pymu
import ctypes
import sys
import psutil
import pyturndown
import httpx
import os
import traceback
import yaml
import argparse
from os import path
import logging
import json
import random
import copy
import re
import zipfile
import subprocess as subp
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
import tempfile
import uuid
import hashlib
from typing import *
from pydantic import BaseModel, parse_obj_as, ValidationError
from PIL import Image, ImageFile

Image.MAX_IMAGE_PIXELS = None
ImageFile.LOAD_TRUNCATED_IMAGES = True

def d(name):
    DIR = path.dirname(path.abspath(__file__))
    return path.join(DIR, name)

def md5(text: str):
    return hashlib.md5(text.encode('utf8')).hexdigest()

def gen_objs_md5(*args):
    args = [
        o if isinstance(o, str) else
            json_dump_model(o)
        for o in args
    ]
    return '_'.join(md5(o) for o in args)

def get_md_title(text):
    RE_TITLE = r'^#+\x20+(.+?)$'
    m = re.search(RE_TITLE, text, flags=re.M)
    if not m:
        return None, (None, None)
    return m.group(1).strip(), m.span(1)

def epub2html_pandoc(epub):
    fname = path.join(tempfile.gettempdir(), uuid.uuid4().hex + '.epub')
    ofname = fname[:-5] + '.html'
    open(fname, 'wb').write(epub)
    subp.Popen(['pandoc', fname, '-o', ofname]).communicate()
    html = open(ofname, encoding='utf8').read()
    os.remove(fname)
    os.remove(ofname)
    return html

def is_pic(fname):
    ext = [
        'jpg', 'jpeg', 'jfif', 'png', 
        'gif', 'tiff', 'webp'
    ]
    m = re.search(r'\.(\w+)$', fname.lower())
    return bool(m and m.group(1) in ext)

def read_zip(fname: str) -> Dict[str, bytes]:
    bio = BytesIO(open(fname, 'rb').read())
    zip = zipfile.ZipFile(bio, 'r')
    fdict = {n:zip.read(n) for n in zip.namelist()}
    zip.close()
    return fdict

def to_kebab(name: str) -> str:
    """将技能名转为 kebab-case slug"""
    s = re.sub(r"[^\w\s\u4e00-\u9fff\-]", "", name)
    s = re.sub(r"[\s_]+", "-", s).strip("-").lower()
    return s[:60] or "unnamed"

def reform_paras_mdcn(text, size=1500):
    text = re.sub(r'```[\s\S]+?```', '', text)
    lines = [l.strip() for l in text.split('\n') if l.strip()]
    lines = sum([
        re.split(r'(?<=[。，：！？；])', l) for l in lines
    ], [])
    lines = [l for l in lines if l]
    paras = ['']
    for l in lines:
        if len(paras[-1]) + len(l) > size:
            paras.append(l)
        else:
            paras[-1] += l
    return paras
    
def fix_lists(ans):
    # 调整列表格式
    ans = re.sub(r'^(\x20*)[\+\-\*]\x20+', r'\1-   ', ans, flags=re.M)
    ans = re.sub(r'^(\x20*)(\d+\.)\x20+', r'\1\2  ', ans, flags=re.M)
    return ans


def extname(fname):
    m = re.search(r'\.(\w+)$', fname)
    return m.group(1) if m else ''

def load_train_data_batch(fname, bs, exts=None):
    ds = load_train_data(fname, exts)
    iter_ = iter(ds)
    while True:
        try:
            yield [next(iter_) for _ in range(bs)]
        except StopIteration:
            break
    

def load_train_data(fname, exts=None):
    exts = exts or ['yaml', 'json', 'jsonl']
    if path.isfile(fname):
        fnames = [fname]
    elif path.isdir(fname):
        fnames = [
            path.join(fname, f) 
            for f in os.listdir(fname) 
        ]
    else:
        raise Exception('请提供 YAML 文件或其目录')
    fnames = [
        f for f in fnames
        if extname(f) in exts
    ]
    for f in fnames:
        ds = read_ds_file(f)
        for dit in ds:
            yield dit

def write_ds_file(fname, ds):
    ext = extname(fname).lower()
    if ext == 'yaml':
        data = yaml.safe_dump(ds, allow_unicode=True)
    elif ext == 'json':
        data = json.dumps(ds, ensure_ascii=False)
    elif ext == 'jsonl':
        data = '\n'.join(
            json.dumps(it, ensure_ascii=False) 
            for it in ds
        )
    else:
        raise Exception('文件必须是 JSON、JSONL、YAML')
    with open(fname, 'w', encoding='utf8') as f:
        f.write(data)


def read_ds_file(fname):
    ext = extname(fname).lower()
    data = open(fname, encoding='utf8').read()
    if ext == 'yaml':
        ds = yaml.safe_load(data)
    elif ext == 'json':
        ds = json.loads(data)
    elif ext == 'jsonl':
        lines = data.split('\n')
        ds = [
            json.loads(l)
            for l in lines if l.strip()
        ]
    else:
        raise Exception('文件必须是 JSON、JSONL、YAML')

    # random.shuffle(ds)
    return ds

def render_prompt(prompt: str, **kw):
    return re.sub(r"{(\w+)}", lambda g: kw.get(g.group(1), g.group(0)), prompt)

def norm_l2(arr, axis=-1):
    l2 = (arr**2).sum(axis, keepdims=True) ** 0.5
    return arr / l2

def group_chunks(chunks, limit=8000):
    groups = ['']
    for c in chunks:
        if len(groups[-1]) +  len(c) + 2 > limit:
            groups.append(c)
        else:
            groups[-1] += '\n\n' + c
    groups = [g for g in groups if g]
    return groups

def split_md_lines(md):
    lines = md.split('\n')
    res = []
    in_code = False
    code = ''
    for l in lines:
        if '```' in l:
            if in_code: 
                # 结尾
                code += l
                res.append(code)
                code = ''
            else:
                # 开头
                code += l + '\n'
            in_code = not in_code
        elif not in_code:
            if l.strip(): res.append(l)
        elif in_code:
            code += l + '\n'
    # 处理结尾缺失情况：
    if code:
        res.append(code + '```')
    return res

tok_en_zh = lambda text: \
    re.findall(r'[\u4e00-\u9fff]|[a-zA-Z]+', text)
get_ngram_set = lambda toks, n: \
    set(tuple(toks[i:i+n]) for i in range(len(toks)-n+1))

def ngram_jaccard(text1: str, text2: str, n: int = 3) -> float:
    set1 = get_ngram_set(tok_en_zh(text1.lower()), n)
    set2 = get_ngram_set(tok_en_zh(text2.lower()), n)
    inter = len(set1 & set2)
    union = len(set1 | set2)
    return inter / union if union else 0.0

def ngram_coverage(src: str, gen: str, n: int = 3) -> float:
    src_set = get_ngram_set(tok_en_zh(src.lower()), n)
    gen_set = get_ngram_set(tok_en_zh(gen.lower()), n)
    inter = len(src_set & gen_set)
    all_ = len(gen_set)
    return inter / all_ if all_ else 0.0

ext_code_block = lambda s: re.search(r'```\w*([\s\S]+)```', s).group(1)
ext_cont_block = lambda s: re.search(r'\[content\]([\s\S]+)\[/content\]', s).group(1)


def malloc_trim_linux():
    if sys.platform == 'linux':
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)

def read_pdf_text(data):
    pdf: pymu.Document = pymu.open('pdf', BytesIO(data))
    cont = '\n\n'.join([
        pg.get_text() for pg in pdf
    ])
    return cont

def _to_serializable(obj):
    """将对象（含 pydantic 模型/嵌套列表）递归转换为可 JSON/YAML 序列化的数据。"""
    if isinstance(obj, BaseModel):
        return obj.model_dump()
    if isinstance(obj, list):
        return [_to_serializable(it) for it in obj]
    return obj

def json_dump_model(obj) -> str:
    """将对象（含 pydantic 模型/列表/嵌套列表）序列化为 JSON 字符串。"""
    return json.dumps(_to_serializable(obj), ensure_ascii=False)

def json_load_model(text: str, model: Type[BaseModel]):
    """将 JSON 文本解析为指定 pydantic 模型。"""
    try:
        return parse_obj_as(model, json.loads(text))
    except json.JSONDecodeError:
        return None
    except ValidationError:
        return None


def write_text(fname: str, text: str, append: bool = False) -> None:
    """将 text 以 UTF-8 写入 fname（自动创建父目录）。"""
    os.makedirs(path.dirname(fname), exist_ok=True)
    open(fname, 'a' if append else 'w', encoding='utf8').write(text)

def read_text(fname: str) -> str:
    """以 UTF-8 读取 fname 的文本内容。"""
    if not path.isfile(fname):
        return None
    text = open(fname, encoding='utf8').read()
    chs = set(text)
    # 避免读取损坏的数据
    if len(chs) == 1 and '\x00' in chs:
        text = ""
    return text

def write_yaml_model(fname: str, obj: Any) -> None:
    """将对象（含 pydantic 模型/列表/嵌套列表）以 YAML 形式写入 fname。"""
    obj = _to_serializable(obj)
    os.makedirs(path.dirname(fname), exist_ok=True)
    with open(fname, 'w', encoding='utf8') as f:
        yaml.safe_dump(obj, f, allow_unicode=True, sort_keys=False)

def read_yaml_model(fname: str, model: Optional[Type[BaseModel]]):
    """从 fname 读取 YAML 并解析为指定 pydantic 模型；文件缺失或损坏时返回 None。"""
    if not path.isfile(fname) or not path.getsize(fname):
        return None
    try:
        data = yaml.safe_load(open(fname, encoding='utf8').read())
        return parse_obj_as(model, data) if model else data
    except yaml.error.YAMLError:
        return None
    except ValidationError:
        return None

def repl_code_block(md: str) -> Tuple[str, List[str]]:
    blocks = []
    def repl_func(g):
        s = g.group()
        tk = f'[PRE{len(blocks)}]'
        blocks.append(s)
        return tk
    CODE_BLOCK_RE = r'''
        # 代码块
        ```[\s\S]+?```
        |
        # 图片
        !\[.*?\]\(.+?\)
        |
        # 公式块
        \$\$[\s\S]+?\$\$
    '''
    md = re.sub(CODE_BLOCK_RE, repl_func, md, flags=re.VERBOSE)
    return md, blocks

def rec_code_block(md: str, blocks: List[str]) -> str:
    for i, b in enumerate(blocks):
        md = md.replace(f'[PRE{i}]', b)
    return md


def kill_by_port(port: int) -> int:
    """杀掉占用给定端口的进程，返回被杀掉的进程数量。"""
    killed = 0
    for proc in psutil.process_iter(['pid', 'name']):
        conns = proc.connections(kind='inet')
        for conn in conns:
            if conn.laddr.port == port:
                psutil.Process(proc.info['pid']).kill()
                killed += 1
                break
    return killed



# ── 文生图/图生图 尺寸换算 + 后端分发（--tti-type） ─────────────
# OpenAIClient 用 size(WxH)；SeedanceClient 用 宽高比+档位。用统一表（seedance._IMAGE_SIZE_TABLE）
# 提供两个方向换算，供按 --tti-type 在两个后端间分发。

def size_to_ratio_resolution(size, default_res='2k'):
    """'WxH' 像素串 → (宽高比, 分辨率档位)。无法解析时回退 ('16:9', norm(default_res))。"""
    from .seedance import _size_to_ratio_res
    return _size_to_ratio_res(size, default_res)


def ratio_resolution_to_size(ratio, resolution='1080p'):
    """(宽高比, 分辨率档位) → 'WxH'。未知宽高比回退该档 16:9。"""
    from .seedance import _ratio_res_to_size
    return _ratio_res_to_size(ratio, resolution)


def create_tti_client(args):
    """按 --tti-type（默认 env TTI_API_TYPE）选 TTI/ITI 后端，返回统一接口的客户端。

    - 'seedance'：_SeedanceTTIAdapter(SeedanceClient)；size(WxH) 经 size_to_ratio_resolution
      换算成 宽高比/档位 后再调 SeedanceClient。
    - 'minimax'：MinimaxClient（MiniMax H3-Image，/api/minimax/v2 异步生图），size(WxH) 直传。ref_imgs 可传 bytes（自动转 data URI）。
    - 其它（默认）：OpenAIClient（size 直传）。
    两者都提供 call_tti_retry / call_iti_retry（size 版，与 OpenAIClient 同签名）。
    """
    tti_type = (getattr(args, 'tti_type', 'openai') or 'openai').lower()
    if tti_type == 'seedance':
        from .seedance import SeedanceClient, DEFAULT_BASE_URL
        key = (getattr(args, 'ttv_key', None)
               or os.environ.get('SEEDANCE_API_KEY')
               or getattr(args, 'tti_key', None))
        host = (getattr(args, 'ttv_host', None)
                or os.environ.get('SEEDANCE_BASE_URL')
                or getattr(args, 'tti_host', None)
                or DEFAULT_BASE_URL)
        model = (getattr(args, 'ttv_model', None)
                 or getattr(args, 'tti_model', None) or 'seedance-2.0')
        return _SeedanceTTIAdapter(SeedanceClient(api_key=key, base_url=host, model=model))
    if tti_type == 'minimax':
        from .minimax import MinimaxClient, DEFAULT_BASE_URL
        key = getattr(args, 'tti_key', None)
        host = getattr(args, 'tti_host', None) or DEFAULT_BASE_URL
        model = getattr(args, 'tti_model', None) or 'MiniMax-H3-Image'
        return MinimaxClient(api_key=key, base_url=host, model=model)
    from .openai import OpenAIClient
    return OpenAIClient(api_key=getattr(args, 'tti_key', None),
                        base_url=getattr(args, 'tti_host', None))


class _SeedanceTTIAdapter:
    """把 SeedanceClient 包装成 OpenAI 式 size 接口：size(WxH) 经 size_to_ratio_resolution
    转 宽高比/档位 后再调用；ref_imgs（bytes/路径）经方舟 image 字段传入。"""

    def __init__(self, client):
        self._c = client

    def call_tti_retry(self, text, model_name=None, size=None, retry=10, nothrow=True):
        ratio, res = size_to_ratio_resolution(size)
        return self._c.call_tti_retry(text, model_name, ratio=ratio, resolution=res,
                                      retry=retry, nothrow=nothrow)

    def call_iti_retry(self, text, model_name=None, ref_imgs=None, size=None,
                       retry=10, nothrow=True):
        ratio, res = size_to_ratio_resolution(size)
        return self._c.call_iti_retry(text, model_name, ref_imgs, ratio=ratio, resolution=res,
                                      retry=retry, nothrow=nothrow)

def create_ttv_client(args):
    """按 --ttv-type（默认 env TTV_API_TYPE，缺省 'seedance'）选 TTV（图生视频）后端。

    - 'minimax'：MinimaxClient（metaso 原生 H3 视频协议 /video_generation +
      /query/video_generation/{id}，参考音频 data URI 可用）；base 复用 TTI
      （minimax 原生根）地址，未设时回退 -vh/--ttv-host，再缺省 metaso 根。
    - 其它（默认 'seedance'）：SeedanceClient（Ark 兼容协议），等价
      seedance.create_client_from_args。
    返回的客户端都提供 call_ttv_retry（一步式图生视频，dest_path 给出时返回
    本地路径）与 create_video_task/wait_video_task/download_video（可续跑）。
    """
    ttv_type = (getattr(args, 'ttv_type', 'seedance') or 'seedance').lower()
    if ttv_type == 'minimax':
        from .minimax import MinimaxClient, DEFAULT_BASE_URL
        key = (getattr(args, 'ttv_key', None)
               or getattr(args, 'tti_key', None)
               or os.environ.get('SEEDANCE_API_KEY'))
        host = (getattr(args, 'tti_host', None)
                or getattr(args, 'ttv_host', None)
                or DEFAULT_BASE_URL)
        model = getattr(args, 'ttv_model', None) or 'MiniMax-H3'
        return MinimaxClient(api_key=key, base_url=host, model=model)
    from .seedance import create_client_from_args
    return create_client_from_args(args)
