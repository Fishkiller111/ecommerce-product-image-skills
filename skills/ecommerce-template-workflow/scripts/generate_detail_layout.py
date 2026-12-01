#!/usr/bin/env python3
"""Generate a product-free APIMart detail layout and save a resumable task receipt."""
import argparse
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from PIL import Image

API = 'https://api.apimart.ai/v1'
MODEL = 'gpt-image-2-official'


class LayoutError(Exception):
    pass


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_request(path, key, payload=None):
    headers = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}
    body = json.dumps(payload).encode('utf-8') if payload is not None else None
    request = Request(API + path, data=body, headers=headers)
    with build_opener(RejectRedirects()).open(request, timeout=45) as response:
        return json.load(response)


def write_receipt(path, receipt, *, reserve=False):
    data = json.dumps(receipt, ensure_ascii=False, indent=2) + '\n'
    if reserve:
        with path.open('x', encoding='utf-8') as file:
            file.write(data)
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_text(data, encoding='utf-8')
        staged.replace(path)


def submit_or_resume(receipt_path, payload, key):
    try:
        write_receipt(receipt_path, {'request': payload, 'status': 'submitting'}, reserve=True)
    except FileExistsError:
        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        if receipt.get('request') != payload:
            raise LayoutError('原任务参数与本次请求不同；修改提示词时请使用新输出文件。')
        task_id = receipt.get('task_id')
        if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
            raise LayoutError('原提交状态未知，请先在 APIMart 核对任务记录。')
        return task_id

    try:
        result = api_request('/images/generations', key, payload)
    except HTTPError as error:
        if error.code in (400, 401, 402, 403, 422, 429):
            receipt_path.unlink()
        raise
    task_id = result['data'][0]['task_id']
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
        raise LayoutError('提交响应中的任务编号无效，请在 APIMart 核对任务记录。')
    write_receipt(receipt_path, {'request': payload, 'task_id': task_id, 'status': 'submitted'})
    return task_id


def wait_for_task(task_id, key, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            task = api_request(f'/tasks/{task_id}?language=zh', key)['data']
        except HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise
        except (URLError, TimeoutError):
            pass
        else:
            if task['status'] in ('completed', 'failed', 'cancelled'):
                return task
        time.sleep(3)
    raise LayoutError('等待任务超时；可使用相同命令继续查询原任务。')


def save_layout(task, output):
    urls = task['result']['images'][0]['url']
    url = urls if isinstance(urls, str) else urls[0]
    if urlsplit(url).scheme != 'https':
        raise LayoutError('版面下载地址须使用 HTTPS。')
    # Deliver a decoded PNG and do not send credentials to the media host.
    with tempfile.TemporaryFile() as media, urlopen(url, timeout=45) as response:
        while chunk := response.read(1024 * 1024):
            media.write(chunk)
        media.seek(0)
        with Image.open(media) as asset:
            image = asset.convert('RGB')
    with output.open('xb') as file:
        try:
            image.save(file, format='PNG')
            file.flush()
        except BaseException:
            file.close()
            output.unlink()
            raise
    return list(image.size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('prompt', type=Path, help='布景、排版和定稿文字的 UTF-8 提示词')
    parser.add_argument('--out', type=Path, required=True, help='新 PNG 路径')
    parser.add_argument('--size', default='4:5', help='APIMart 支持的宽高比')
    parser.add_argument('--resolution', choices=('1k', '2k', '4k'), default='2k')
    parser.add_argument('--quality', choices=('low', 'medium', 'high'), default='high')
    parser.add_argument('--timeout', type=int, default=480, help='轮询等待秒数')
    args = parser.parse_args()
    key = os.environ.get('APIMART_API_KEY', '').strip()
    if not key:
        parser.error('未配置 APIMART_API_KEY。请使用已有的 APIMart 连接，或按详情图流程调用当前会话的内置图片生成器。')
    if args.out.suffix.lower() != '.png' or args.out.exists():
        parser.error('--out 须为尚未存在的 PNG 文件。')
    prompt = args.prompt.read_text(encoding='utf-8-sig').strip()
    if not prompt or args.timeout < 1:
        parser.error('需要非空提示词和正数等待时间。')

    payload = {'model': MODEL, 'prompt': prompt, 'size': args.size,
               'resolution': args.resolution, 'quality': args.quality, 'n': 1}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    receipt_path = args.out.with_suffix('.task.json')
    try:
        task_id = submit_or_resume(receipt_path, payload, key)
        print(f'APIMart 任务 {task_id}', flush=True)
        task = wait_for_task(task_id, key, args.timeout)
        status = task['status']
        receipt = {'request': payload, 'task_id': task_id, 'status': status}
        if status == 'completed':
            receipt['dimensions'] = save_layout(task, args.out)
        write_receipt(receipt_path, receipt)
        if status != 'completed':
            parser.exit(1, f'APIMart 任务状态：{status}。\n')
    except HTTPError as error:
        parser.exit(1, f'APIMart 请求失败，HTTP {error.code}。\n')
    except LayoutError as error:
        parser.exit(1, f'APIMart 详情版面生成未完成：{error}\n')
    except (OSError, KeyError, IndexError, TypeError, ValueError) as error:
        parser.exit(1, f'APIMart 详情版面生成未完成（{type(error).__name__}）。\n')
    print(args.out.resolve())


if __name__ == '__main__':
    main()
