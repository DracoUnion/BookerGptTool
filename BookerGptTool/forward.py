from flask import Flask, request as req, jsonify, Response
import json
import traceback
import yaml
import requests
import random
from os import path
import logging
import waitress
from .util import kill_by_port

logging.basicConfig(
    level=logging.INFO, 
    format='[%(asctime)s][%(name)s][%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

def forward(args):
    if args.debug:
        logger.setLevel(logging.DEBUG)
    if args.force:
        killed = kill_by_port(args.listen_port)
        logger.info(f'force: 已杀掉占用端口 {args.listen_port} 的进程 {killed} 个')
    keys = yaml.safe_load(
        open(args.fname, encoding='utf8').read())

    app = Flask(__name__)

    @app.post('/v1/chat/completions')
    def oai_api_forward():
        hdrs, data = dict(req.headers), req.get_json()
        key = random.choice(keys)
        hdrs['Authorization'] = f'Bearer {key["api_key"]}'
        hdrs.pop('Host')
        data['model'] = key['model']
        # KIMI 模型只能接受温度 0.6
        if 'api.kimi.com/coding' in key['base_url']:
            data['temperature'] = 0.6
        stream = data.get('stream', False)
        url = key['base_url'] + '/chat/completions'
        trunc_key = lambda s: s[:4] + '...' + s[-4:]
        logger.info(
            f'url: {url}, ' + 
            f'key: {trunc_key(key["api_key"])}, ' + 
            f'model: {key["model"]}'
        )
        logger.debug(f'headers: {hdrs}')
        logger.debug(f'data: {json.dumps(data)[:500]}')
        r = requests.post(
            url,
            json=data,
            headers=hdrs,
            stream=stream,
            timeout=(args.conn_timeout, args.read_timeout),
        )
        logger.info(
            f'HTTP {r.status_code}: {url}, ' + 
            f'{trunc_key(key["api_key"])}, ' + 
            f'{key["model"]}'
        )
        if not stream:
            logger.debug(f'reply: {r.text[:500]}')
            return jsonify(r.json()), r.status_code
        
        # 流式：使用生成器转发 SSE 事件
        def generate():
            # 逐行读取 OpenAI 的流式响应
            for line in r.iter_lines(decode_unicode=False):
                if line:  # 跳过空行
                    # OpenAI 的 SSE 格式为 "data: {...}"，每块后有两个换行
                    line = line.decode('utf-8')
                    logger.debug(f'line: {line}')
                    yield line + "\n\n"

        return Response(generate(), mimetype="text/event-stream")

    @app.errorhandler(Exception)
    def handle_ex(e):
        """
        捕获所有未在视图层处理的异常，返回 OpenAI 风格的错误 JSON。
        """
        # 针对特定异常可定制，这里统一返回 500
        logging.warn(traceback.format_exc())
        return jsonify({
            "error": {
                "message": f"Internal server error: {str(e)}",
                "type": "server_error",
                "param": None,
                "code": None
            }
        }), 500

    if args.waitress:
        waitress.serve(
            app, 
            host=args.listen_host, 
            port=args.listen_port, 
            threads=args.threads,
            connection_limit=1_000_000,
            channel_timeout=args.conn_timeout,
        )
    else:
        app.run(args.listen_host, args.listen_port, False)


def reg_subparser(subparsers):
    forward_parser = subparsers.add_parser("forward", help="启动 OpenAI API 转发服务")
    forward_parser.add_argument("fname", help="包含 key 的 YAML 文件名")
    forward_parser.add_argument("-lh", "--listen-host", type=str, default='localhost', help="监听地址")
    forward_parser.add_argument("-lp", "--listen-port", type=int, default=5000, help="监听端口")
    forward_parser.add_argument("-w", "--waitress", action='store_true', help="使用 waitress 服务")
    forward_parser.add_argument("-f", "--force", action='store_true', help="启动前杀掉占用监听端口的进程")
    forward_parser.add_argument("-t", "--threads", type=int, default=8, help="线程数")
    forward_parser.set_defaults(func=forward)
