import argparse
import sys
import logging
import os
from . import __version__
from . import (
    call,
    infer,
    forward,
    ps,
    hf2gguf,
    train,
    view_gguf,
)



def setup_debug_logging(args):
    """若 args.debug (--debug/-D) 开启，把所有 BookerGptTool 子模块的 logger 调至 DEBUG 级别，
    并在根日志器上挂一个 stderr 处理器，以便调试输出可见。"""
    if not getattr(args, "debug", False):
        return

    import logging

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(name)s:%(levelname)s: %(message)s"))
        root.addHandler(handler)

    prefix = "BookerGptTool."
    for name, logger in logging.Logger.manager.loggerDict.items():
        if isinstance(logger, logging.Logger) and name.startswith(prefix):
            logger.setLevel(logging.DEBUG)
    logging.getLogger("BookerGptTool").setLevel(logging.DEBUG)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")                                                            
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")    

    openai_key = os.environ.get('OPENAI_API_KEY')
    openai_url = os.environ.get('OPENAI_BASE_URL')
    openai_model = os.environ.get('OPENAI_CHAT_MODEL', 'gpt-3.5-turbo')
    openai_vmodel = os.environ.get('OPENAI_VIS_MODEL', '')
    tti_key = os.environ.get('TTI_API_KEY')
    tti_url = os.environ.get('TTI_BASE_URL')
    tti_model = os.environ.get('TTI_MODEL', '')
    tti_type = os.environ.get("TTI_API_TYPE", "openai")
    ttv_type = os.environ.get('TTV_API_TYPE', 'seedance')

    parser = argparse.ArgumentParser(prog="BookerGptTool", formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--version", action="version", version=f"PYBP version: {__version__}")
    parser.add_argument("-om", "--oai-model", default=openai_model, help="模型名称")
    parser.add_argument("-ok", "--oai-key", default=openai_key, help="OpenAI API Key")
    parser.add_argument("-r", "--retry", type=int, default=1_000_000, help="重试次数")
    parser.add_argument("-tm", "--temp", type=float, default=1, help="温度")
    parser.add_argument("-tp", "--top-p", type=float, help="top-p")
    parser.add_argument("-fp", "--frequency-penalty", type=float, help="频率惩罚")
    parser.add_argument("-pp", "--presence-penalty", type=float, help="存在惩罚")
    parser.add_argument("-mt", "--max-tokens", type=int, default=None, help="最大 token 数")
    parser.add_argument("-oh", "--oai-host", default=openai_url, help="API 地址")
    parser.add_argument("--emb", default=os.environ.get('EMB_MODEL_PATH', 'moka-ai/m3e-base'), help="Embedding 模型路径")
    parser.add_argument("-ov", "--oai-vmodel", default=openai_vmodel, help="视觉模型名称")
    parser.add_argument("-ik", "--tti-key", default=tti_key, help="OpenAI TTI API Key")
    parser.add_argument("-ih", "--tti-host", default=tti_url, help="TTI API 地址")
    parser.add_argument("-im", "--tti-model", default=tti_model, help="文生图模型名称")
    parser.add_argument("-ip", "--tti-type", default=tti_type,
                            help="文生图/图生图后端：seedance（方舟 Seedream）、minimax（MiniMax H3-Image）或 openai（默认；默认取环境变量 TTI_API_TYPE）")

    parser.add_argument('-vp', '--ttv-type', default=ttv_type,
                        help='图生视频后端：minimax（MiniMax H3 原生）或 seedance（Ark 兼容，默认；默认取环境变量 TTV_API_TYPE）')
    parser.add_argument("-ua", "--user-agent", default='claude-cli/2.1.41 (external, cli)', help="HTTP User-Agent 请求头")
    parser.add_argument("-ST", "--no-stream", action='store_true' , help="关闭流式输出模式")
    parser.add_argument("-eb", "--extra-body", help="额外请求体")
    parser.add_argument("-ct", "--conn-timeout", type=int, default=60, help="连接超时秒数")
    parser.add_argument("-rt", "--read-timeout", type=int, default=120, help="读取超时秒数")
    parser.add_argument("-rr", "--repetition-regex", default='', help="重复检测正则")
    parser.add_argument("-TN", "--no-think", action='store_true', help="关闭思考模式")
    parser.add_argument("-D", "--debug", action='store_true', help="调试模式")
    parser.set_defaults(func=lambda x: parser.print_help())
    subparsers = parser.add_subparsers()

    call.reg_subparser(subparsers)
    infer.reg_subparser(subparsers)
    forward.reg_subparser(subparsers)
    ps.reg_subparser(subparsers)
    hf2gguf.reg_subparser(subparsers)
    train.reg_subparser(subparsers)
    view_gguf.reg_subparser(subparsers)

    args = parser.parse_args()
    setup_debug_logging(args)
    args.func(args)
    
if __name__ == '__main__': main()
