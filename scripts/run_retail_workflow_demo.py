"""Offline Workbench demo: teacher demonstration -> freeze -> worker reuse.

The workspace contains a new after-sales batch. Use the Workbench panel to run
the bundled demonstration, then run the frozen workflow on this batch. All
decisions come from a scripted fixture; no API key or model request is used.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pico.retail_samples import NEW_INPUTS
from pico.web import Workbench, make_server
from retail_workflow_demo_support import RetailWorkflowDemoClient


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8775)
    parser.add_argument('--open', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    directory = args.output or Path(tempfile.mkdtemp(prefix='goaltree-retail-demo-'))
    directory = directory.resolve()
    if directory.exists() and any(directory.iterdir()):
        parser.error('--output must be an empty or new directory')
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in NEW_INPUTS.items():
        (directory / name).write_text(text, encoding='utf-8')
    (directory / 'README.md').write_text(
        '# GoalTree 售后准入演示\n\n'
        '1. 选择「负向示例：教师规则导致同 SKU 误暂缓」，点击「示范并生成候选规则」，查看准入区第 2 题拦截原因。\n'
        '2. 再选择「售后示例：窗口内退款」，生成合规候选，通过后点击「发布候选规则」。\n'
        '3. 执行入口默认选中基础流程；发布后可选择新版本，点击「运行当前批次」，批准写入。\n'
        '4. 结果页显示规则哈希、模型、升级原因和逐项暂缓。\n',
        encoding='utf-8')
    app = Workbench(directory, model_factory=RetailWorkflowDemoClient,
                    harness_profile='workbench', shell_backend='host')
    server = make_server(app, args.port)
    url = f'http://127.0.0.1:{server.server_port}/'
    print(json.dumps({'url': url, 'workspace': str(directory),
                      'model_calls': 0, 'mode': 'scripted-offline'},
                     ensure_ascii=False), flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
