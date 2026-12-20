import re
import logging
import psutil

logger = logging.getLogger(__name__)


def ps_handle(args):
    pattern = re.compile(args.pattern)
    procs = []
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        name = proc.info.get('name') or ''
        if pattern.search(name):
            procs.append(proc)

    for proc in procs:
        info = proc.info
        cmdline = ' '.join(info.get('cmdline') or [])
        print(f"PID: {proc.pid}\tName: {info['name']}\tCmdline: {cmdline}")

    if args.kill_process:
        killed = 0
        for proc in procs:
            proc.kill()
            killed += 1
        print(f"已杀死 {killed} 个进程")


def reg_subparser(subparsers):
    ps_parser = subparsers.add_parser("ps", help="列出命令名称匹配给定正则的进程信息")
    ps_parser.add_argument("pattern", help="进程名匹配的正则表达式")
    ps_parser.add_argument("-kp", "--kill-process", action='store_true', help="杀死匹配的进程")
    ps_parser.set_defaults(func=ps_handle)
