import os
import sys
import subprocess
import logging
from os import path

logger = logging.getLogger(__name__)

# minimind 仓库根目录（trainer/ 的上一级，也是 dataset/、model-* 所在处）
DEFAULT_TRAINER_DIR = r'D:\src\minimind-custom\trainer'
# 默认模型变体（基线标准 Transformer）
DEFAULT_MODEL_VARIANT = 'model-einops'

# 子命令名 -> (脚本文件名, 说明)。子命令名保持为 train_*。
TRAIN_SUBCOMMANDS = {
    'train_pretrain':     ('train_pretrain.py',     'MiniMind 预训练（从零训练基础语言模型）'),
    'train_full_sft':     ('train_full_sft.py',     'MiniMind 全参数 SFT 微调'),
    'train_lora':         ('train_lora.py',         'MiniMind LoRA 微调'),
    'train_dpo':          ('train_dpo.py',          'MiniMind DPO 直接偏好优化'),
    'train_ppo':          ('train_ppo.py',          'MiniMind PPO 强化学习'),
    'train_grpo':         ('train_grpo.py',         'MiniMind GRPO 组相对策略优化'),
    'train_agent':        ('train_agent.py',        'MiniMind Agent RL 训练'),
    'train_distillation': ('train_distillation.py', 'MiniMind 知识蒸馏'),
    'train_tokenizer':    ('train_tokenizer.py',    'MiniMind 分词器训练'),
}


def _ensure_model_link(root, variant, force=False):
    """确保 <root>/model 指向选定变体（脚本 import model.model_minimind 需要它）。幂等。

    - 已存在（符号链接或目录）：不改动，仅记录其指向；
    - 不存在：创建指向 <root>/<variant> 的符号链接（失败时给出明确提示）。
    """
    model_link = path.join(root, 'model')
    target = path.join(root, variant)
    if not path.isdir(target):
        logger.warning(f"模型变体目录不存在: {target}（可选: model-einops / model-mamba / ...）")
    if path.islink(model_link) or path.exists(model_link):
        real = path.realpath(model_link) if path.islink(model_link) else model_link
        logger.info(f"model 已存在，使用现有: {real}")
        return
    if force and path.exists(model_link):
        return
    try:
        os.symlink(target, model_link)
        logger.info(f"已创建符号链接: {model_link} -> {target}")
    except OSError as e:
        logger.error(
            f"无法创建符号链接 {model_link} -> {target}: {e}\n"
            f"请手动执行: mklink /J {model_link} {target}（或 ln -s {variant} model）"
        )


def _train_handler(args):
    trainer_dir = args.trainer_dir
    if not path.isdir(trainer_dir):
        logger.error(f"trainer 目录不存在: {trainer_dir}（用 --trainer-dir 指定）")
        sys.exit(1)
    root = path.abspath(path.join(trainer_dir, os.pardir))

    script = path.join(trainer_dir, args.train_script)
    if not path.isfile(script):
        logger.error(f"找不到训练脚本: {script}")
        sys.exit(1)

    # train_tokenizer 独立（只依赖 tokenizers），不需要 model 变体；其余需要
    need_model = args.train_script != 'train_tokenizer'
    if need_model:
        _ensure_model_link(root, args.model_variant)

    # 组装命令：以 __main__ 方式运行脚本（训练逻辑位于 if __name__=='__main__'）
    cmd = [args.python, script] + (list(args.raw) if args.raw else [])
    env = dict(os.environ)
    existing = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = root + (os.pathsep + existing if existing else '')

    logger.info(f"运行训练: {' '.join(cmd)}")
    if args.debug:
        logger.debug(f"PYTHONPATH: {env['PYTHONPATH']}")
    proc = subprocess.run(cmd, env=env, cwd=trainer_dir)
    sys.exit(proc.returncode)


def reg_subparser(subparsers):
    for name, (script, help_text) in TRAIN_SUBCOMMANDS.items():
        p = subparsers.add_parser(name, help=help_text)
        p.add_argument("--trainer-dir", default=DEFAULT_TRAINER_DIR,
                       help="trainer 脚本所在目录（默认 minimind 仓库的 trainer/）")
        p.add_argument("--model-variant", default=DEFAULT_MODEL_VARIANT,
                       help="模型变体目录名（作为 model 包，默认 model-einops）")
        p.add_argument("--python", default=sys.executable,
                       help="用于运行训练脚本的 Python 解释器（默认当前解释器）")
        p.add_argument("raw", nargs="*",
                       help="透传给训练脚本的原始参数（放在其它参数之后）")
        p.set_defaults(func=_train_handler, train_script=script)
