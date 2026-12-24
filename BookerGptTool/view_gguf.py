import os
import sys
import json
import logging
from os import path

import gguf
from gguf import GGUFReader, GGUFValueType

logger = logging.getLogger(__name__)


def _display_value(reader, field):
    """把字段值转成简洁的展示字符串（长数组/长字符串做截断）。"""
    if not field.types:
        return 'N/A'
    t0 = field.types[0]
    if t0 == GGUFValueType.ARRAY:
        inner = field.types[1]
        n = len(field.data)
        if n > 50:
            return f'<{inner.name}[{n}]>'
        vals = field.contents()
        head = ', '.join(repr(v) for v in vals[:8])
        return '[' + head + (f', ... ({n})' if n > 8 else '') + ']'
    v = field.contents()
    if isinstance(v, bytes):
        v = v.decode('utf-8', 'replace')
    s = repr(v)
    return s if len(s) <= 80 else s[:77] + '...'


def _pretty_type(field):
    if not field.types:
        return 'N/A'
    if field.types[0] == GGUFValueType.ARRAY:
        nest = len(field.types) - 1
        return '[' * nest + str(field.types[-1].name) + ']' * nest
    return str(field.types[-1].name)


def _tensor_dims(tensor):
    dims = list(tensor.shape) + [1] * (4 - len(tensor.shape))
    return ', '.join(str(d) for d in dims)


def view_gguf(args):
    if args.debug:
        logger.setLevel(logging.DEBUG)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                            format='[%(levelname)s] %(message)s')

    if not path.isfile(args.oai_model):
        logger.error(f'文件不存在: {args.oai_model}')
        sys.exit(1)

    reader = GGUFReader(args.oai_model, 'r')
    arch = reader.get_field('general.architecture')
    arch = arch.contents() if arch else '?'
    logger.info(f"加载 {args.oai_model}: 架构={arch}，键值对={len(reader.fields)}，张量={len(reader.tensors)}")

    if args.json:
        _dump_json(reader, args)
        return

    endian = reader.endianess.name
    print(f'* 文件为 {endian} 字节序；架构 {arch}；'
          f'键值对 {len(reader.fields)} 个，张量 {len(reader.tensors)} 个')
    print('* 元信息 (key/value):')
    for i, field in enumerate(reader.fields.values(), 1):
        line = f'  {i:5d}: {_pretty_type(field):10} | {field.name:40} = {_display_value(reader, field)}'
        print(line)

    if not args.no_tensors:
        print('* 张量信息:')
        total_elements = 0
        total_bytes = 0
        for i, t in enumerate(reader.tensors, 1):
            total_elements += t.n_elements
            total_bytes += t.n_bytes
            print(f'  {i:5d}: {t.n_elements:12d} | {_tensor_dims(t):24} | '
                  f'{t.tensor_type.name:7} | {t.name}')
        if total_elements > 0:
            print(f'* 合计: {total_elements} 个元素 / {total_bytes} 字节，'
                  f'平均 {total_bytes * 8 / total_elements:.4f} bits/weight')
        else:
            print('* 合计: 0 个元素')


def _dump_json(reader, args):
    from gguf import GGUFValueType
    result = {
        'file': args.oai_model,
        'endian': reader.endianess.name,
        'kv_count': len(reader.fields),
        'tensor_count': len(reader.tensors),
        'metadata': {},
        'tensors': {},
    }
    arch = reader.get_field('general.architecture')
    if arch:
        result['architecture'] = arch.contents()
    for name, field in reader.fields.items():
        entry = {'type': (field.types[0].name if field.types else 'UNKNOWN')}
        if field.types and field.types[0] == GGUFValueType.ARRAY:
            entry['array_types'] = [t.name for t in field.types]
            if args.json_array:
                entry['value'] = field.contents()
        else:
            entry['value'] = field.contents()
        result['metadata'][name] = entry
    if not args.no_tensors:
        for name, t in enumerate(reader.tensors):
            result['tensors'][t.name] = {
                'index': name,
                'shape': [int(d) for d in t.shape],
                'type': t.tensor_type.name,
                'elements': t.n_elements,
                'bytes': t.n_bytes,
            }
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)


def reg_subparser(subparsers):
    p = subparsers.add_parser("view-gguf", help="读取 GGUF 文件并打印元信息与张量信息（使用 gguf-py 库）")
    p.add_argument("model", help="GGUF 文件路径")
    p.add_argument("--no-tensors", action="store_true", help="不打印张量信息")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p.add_argument("--json-array", action="store_true", help="JSON 输出包含完整数组值（可能很长）")
    p.set_defaults(func=view_gguf)
