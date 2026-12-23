import os
import sys
import logging
import argparse
import importlib.util
from os import path

logger = logging.getLogger(__name__)

# 默认 converter 查找顺序：--converter 参数 > 环境变量 LLAMA_CPP_CONVERTER > 常见本地路径
DEFAULT_CONVERTERS = [
    os.environ.get('LLAMA_CPP_CONVERTER', ''),
    r'D:\src\llama.cpp\convert_hf_to_gguf.py',
    'convert_hf_to_gguf.py',
]

# 默认额外注册为 LlamaModel 别名的架构名（结构上等价于 Llama-3 的自定义模型）
DEFAULT_ARCH_ALIASES = ['MiniMindModel']


def _resolve_converter(explicit):
    """返回 convert_hf_to_gguf.py 的可读路径；找不到则抛错。"""
    candidates = [explicit] if explicit else DEFAULT_CONVERTERS
    for c in candidates:
        if c and path.isfile(c):
            return c
    searched = explicit or '、'.join(c for c in DEFAULT_CONVERTERS if c)
    raise FileNotFoundError(
        f'找不到 convert_hf_to_gguf.py，已尝试：{searched}\n'
        f'请用 -c/--converter 指定 llama.cpp 仓库中的 convert_hf_to_gguf.py 路径'
    )


def _load_converter(converter_path):
    """以模块形式加载外部 converter，使其 `__file__` 正确从而优先使用仓库自带的 gguf-py。"""
    # 强制用仓库的 gguf-py（含 QK-norm 张量映射），避免被已装入的 pip gguf 抢占
    for name in list(sys.modules):
        if name == 'gguf' or name.startswith('gguf.'):
            del sys.modules[name]
    spec = importlib.util.spec_from_file_location('hf2gguf_converter', converter_path)
    conv = importlib.util.module_from_spec(spec)
    sys.modules['hf2gguf_converter'] = conv
    spec.loader.exec_module(conv)
    logger.debug('gguf 模块来源: %s', getattr(conv.gguf, '__file__', '?'))
    return conv


def _register_arch_aliases(conv, arch_names, vocab_pre):
    """把 arch_names 中的架构注册为 LlamaModel 子类的别名（TEXT 模型）。

    该子类覆写 get_vocab_base_pre：自定义模型的 BPE 预分词器无法被 converter 的
    哈希表识别（会抛 NotImplementedError），这里直接返回指定的 pre 方案
    （byte-level BPE 模型默认 "gpt-2"）。
    """
    base = conv.LlamaModel

    class _CustomArchModel(base):
        model_arch = base.model_arch
        _vocab_pre = vocab_pre

        def get_vocab_base_pre(self, tokenizer):
            return self._vocab_pre

    _CustomArchModel.__name__ = f'{base.__name__}+arch-alias'

    for name in arch_names:
        conv.ModelBase.register(name)(_CustomArchModel)
        logger.info(f"已注册架构别名: {name} -> {base.__name__} (vocab-pre={vocab_pre})")


def _patch_trust_remote_code(conv):
    """让 load_hparams 优先以 trust_remote_code=True 读取自定义模型 config（失败回退原逻辑）。"""
    orig = conv.ModelBase.load_hparams

    @staticmethod
    def load_hparams_trusted(dir_model, is_mistral_format):
        if is_mistral_format:
            return orig(dir_model, True)
        from transformers import AutoConfig
        try:
            config = AutoConfig.from_pretrained(dir_model, trust_remote_code=True).to_dict()
            logger.info(f"以 trust_remote_code=True 加载配置: {dir_model}")
        except Exception as e:
            logger.warning(f"trust_remote_code 加载失败({e})，回退原始逻辑")
            return orig(dir_model, False)
        # 复刻原 load_hparams 中的 config 键重命名逻辑
        if "llm_config" in config:
            config["text_config"] = config["llm_config"]
        if "lm_config" in config:
            config["text_config"] = config["lm_config"]
        if "thinker_config" in config:
            config["text_config"] = config["thinker_config"]["text_config"]
        if "language_config" in config:
            config["text_config"] = config["language_config"]
        if "lfm" in config:
            config["text_config"] = config["lfm"]
        return config

    conv.ModelBase.load_hparams = load_hparams_trusted


def _patch_llama_qknorm(conv):
    """把 QK-norm 张量加入 Llama 架构的张量集合，使 q_norm/k_norm 能被映射为
    attn_q_norm/attn_k_norm（C++ 侧 llama 运行时支持该张量）。幂等。"""
    gguf = conv.gguf
    tensors = gguf.MODEL_TENSORS[gguf.MODEL_ARCH.LLAMA]
    added = []
    for t in (gguf.MODEL_TENSOR.ATTN_Q_NORM, gguf.MODEL_TENSOR.ATTN_K_NORM):
        if t not in tensors:
            tensors.append(t)
            added.append(t.name)
    if added:
        logger.info("已为 Llama 架构补充 QK-norm 张量: %s", ', '.join(added))


def _build_argv(args):
    """把本命令解析出的参数翻译成 converter 的 argv（argv[0] 为程序名，其后为参数）。"""
    argv = [path.basename(_CONVERTER), args.model]
    # 键值对参数：仅在显式提供时传入
    for attr, flag in [
        ('outfile', '--outfile'),
        ('outtype', '--outtype'),
        ('model_name', '--model-name'),
        ('split_max_tensors', '--split-max-tensors'),
        ('split_max_size', '--split-max-size'),
        ('metadata', '--metadata'),
    ]:
        val = getattr(args, attr)
        if val is not None:
            argv += [flag, str(val)]
    # 布尔开关：仅在开启时传入
    for attr, flag in [
        ('vocab_only', '--vocab-only'),
        ('no_lazy', '--no-lazy'),
        ('use_temp_file', '--use-temp-file'),
        ('verbose', '--verbose'),
        ('bigendian', '--bigendian'),
        ('remote', '--remote'),
        ('mmproj', '--mmproj'),
        ('dry_run', '--dry-run'),
        ('print_supported_models', '--print-supported-models'),
    ]:
        if getattr(args, attr):
            argv.append(flag)
    # 透传额外原始参数
    if args.raw:
        argv += list(args.raw)
    return argv


_CONVERTER = None


def hf2gguf(args):
    global _CONVERTER
    if args.debug:
        logger.setLevel(logging.DEBUG)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                            format='[%(levelname)s] %(message)s')

    _CONVERTER = _resolve_converter(args.converter)
    logger.info(f"converter: {_CONVERTER}")

    conv = _load_converter(_CONVERTER)
    arch_names = args.arch or DEFAULT_ARCH_ALIASES
    _register_arch_aliases(conv, arch_names, args.vocab_pre)
    _patch_llama_qknorm(conv)
    if not args.no_trust:
        _patch_trust_remote_code(conv)

    argv = _build_argv(args)
    logger.debug(f"执行: {argv[0]} " + ' '.join(argv[1:]))
    old_argv = sys.argv
    sys.argv = argv
    try:
        conv.main()
    finally:
        sys.argv = old_argv
    logger.info('转换完成')


def reg_subparser(subparsers):
    p = subparsers.add_parser("hf2gguf", help="将 HuggingFace 模型转换为 GGUF（llama.cpp 格式）")
    p.add_argument("model", help="模型目录（含 config.json 与权重；--remote 时为 HF 仓库 ID）")
    p.add_argument("-c", "--converter", default=None,
                   help="convert_hf_to_gguf.py 路径（默认取 LLAMA_CPP_CONVERTER 环境变量或常见本地路径）")
    p.add_argument("--arch", action="append", default=None,
                   help="额外注册为 LlamaModel 别名的架构名，可多次指定（默认 MiniMindModel）")
    p.add_argument("--vocab-pre", default="gpt-2",
                   help="别名架构导出词表时使用的 BPE 预分词方案（默认 gpt-2，适用于 byte-level BPE 自定义模型）")
    p.add_argument("--no-trust", dest="no_trust", action="store_true",
                   help="禁用 trust_remote_code 配置加载")
    # 以下参数透传给 converter
    p.add_argument("-o", "--outfile", default=None, help="输出 GGUF 路径（{ftype} 会被替换为实际类型）")
    p.add_argument("--outtype", default=None,
                   choices=["f32", "f16", "bf16", "q8_0", "tq1_0", "tq2_0", "auto"],
                   help="输出精度（默认 auto）")
    p.add_argument("--model-name", default=None, help="模型名称")
    p.add_argument("--vocab-only", action="store_true", help="仅导出词表")
    p.add_argument("--no-lazy", action="store_true", help="关闭惰性求值（更占内存）")
    p.add_argument("--use-temp-file", action="store_true", help="使用临时文件（内存不足时有用）")
    p.add_argument("--bigendian", action="store_true", help="目标为大端机器")
    p.add_argument("--remote", action="store_true", help="从 HuggingFace 远程读取（实验性）")
    p.add_argument("--mmproj", action="store_true", help="导出多模态投影器（实验性）")
    p.add_argument("--split-max-tensors", type=int, default=None, help="每个分片最大张量数")
    p.add_argument("--split-max-size", default=None, help="每个分片最大尺寸 N(K|M|G)")
    p.add_argument("--metadata", default=None, help="作者署名元数据覆盖文件")
    p.add_argument("--dry-run", action="store_true", help="仅打印分片计划，不写文件")
    p.add_argument("--print-supported-models", action="store_true", help="打印支持的模型并退出")
    p.add_argument("--verbose", action="store_true", help="提高日志详细度")
    p.add_argument("raw", nargs="*",
                   help="透传给 converter 的额外原始位置参数（需放在其它参数之后）")
    p.set_defaults(func=hf2gguf)
