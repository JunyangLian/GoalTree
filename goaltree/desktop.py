"""Portable Windows application for the GoalTree Workbench.

Double-click opens a small native chooser; the chosen Workbench is rendered in
a single desktop window through the system WebView2 control, so no external
browser is used. The HTTP service binds to 127.0.0.1 only and is stopped when
the window closes.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
import webbrowser

APP_NAME = 'GoalTree'


def user_root():
    base = os.environ.get('LOCALAPPDATA') or os.environ.get('APPDATA') or str(Path.home())
    root = Path(base) / APP_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def init_logging():
    logs = user_root() / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    stream = open(logs / 'launcher.log', 'a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stderr = stream
    logging.basicConfig(stream=stream, level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    # WebView2 throws these races while its window is being destroyed; the
    # service shutdown that follows is unaffected.
    class TeardownNoise(logging.Filter):
        def filter(self, record):
            try:
                message = record.getMessage()
            except Exception:
                return True
            return ('can only be accessed from the UI thread' not in message
                    and 'maximum recursion depth exceeded' not in message)
    for handler in logging.getLogger().handlers:
        handler.addFilter(TeardownNoise())
    return logs


def runtime_path():
    return user_root() / 'runtime.json'


def write_runtime(**values):
    path = runtime_path()
    path.write_text(json.dumps({'pid': os.getpid(), 'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                                **values}, ensure_ascii=False, indent=2), encoding='utf-8')


def clear_runtime():
    try:
        runtime_path().unlink()
    except OSError:
        pass


def config_path():
    return user_root() / 'config.json'


def last_workspace():
    try:
        value = json.loads(config_path().read_text(encoding='utf-8'))
        path = Path(value.get('last_workspace', ''))
        return path if path.is_dir() else None
    except (OSError, ValueError, TypeError):
        return None


def remember_workspace(path):
    try:
        config_path().write_text(json.dumps({'last_workspace': str(path)},
                                            ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        logging.exception('could not persist workspace configuration')


def make_demo_workspace():
    from pico.retail_samples import NEW_INPUTS
    root = user_root() / 'demo-workspace' / time.strftime('%Y%m%d-%H%M%S')
    root.mkdir(parents=True, exist_ok=True)
    for name, text in NEW_INPUTS.items():
        (root / name).write_text(text, encoding='utf-8')
    (root / 'README.md').write_text(
        '# GoalTree 售后准入 Demo\n\n'
        '1. 选择负向示例，点击「示范并生成候选规则」，查看第 2 题拦截原因。\n'
        '2. 选择正向示例，生成候选并发布。\n'
        '3. 选择发布版本运行，批准写入后生成 after_sales_review.json。\n',
        encoding='utf-8')
    return root


def build_app(mode, workspace=None):
    from pico.web import Workbench
    if mode == 'demo':
        from pico.retail_demo_fixture import RetailDemoClient
        root = make_demo_workspace()
        return Workbench(root, model_factory=RetailDemoClient,
                         harness_profile='workbench', shell_backend='host',
                         workflow_offline=True, load_env=False)
    path = Path(workspace).expanduser().resolve()
    if not path.is_dir():
        raise ValueError('工作区不存在或不可访问：%s' % path)
    remember_workspace(path)
    return Workbench(path, harness_profile='workbench', load_env=True)


def bind_server(app, preferred):
    from pico.web import make_server
    candidates = [preferred] + [preferred + offset for offset in range(1, 16)]
    failures = []
    for port in candidates:
        try:
            return make_server(app, port), port
        except OSError as exc:
            failures.append('%s: %s' % (port, exc))
    try:
        return make_server(app, 0), 0
    except OSError as exc:
        failures.append('auto: %s' % exc)
    raise RuntimeError('无法启动本地服务。请关闭占用端口的程序后重试。\n' + '\n'.join(failures[-4:]))


def _run_headless(mode, workspace, preferred, exit_after, open_browser):
    app = build_app(mode, workspace)
    server, port = bind_server(app, preferred)
    url = 'http://127.0.0.1:%s/' % server.server_port
    write_runtime(mode=mode, url=url, port=server.server_port,
                  workspace=str(app.root), headless=True)
    logging.info('headless mode=%s url=%s workspace=%s', mode, url, app.root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if open_browser:
        webbrowser.open(url)
    try:
        if exit_after:
            time.sleep(max(1, exit_after))
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        clear_runtime()
        logging.info('headless stopped; port released')
    return 0


def _show_error(title, text):
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, text)
        root.destroy()
    except Exception:
        logging.exception('could not show error dialog')


def _open_workbench(url):
    import webview
    webview.create_window('GoalTree', url, width=1280, height=840,
                          min_size=(960, 640), background_color='#f9f9f9')
    webview.start()


def _choose_entry():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.title('GoalTree')
    root.geometry('580x430')
    root.minsize(520, 400)
    root.configure(bg='#f9f9f9')
    choice = {}

    card = tk.Frame(root, bg='#ffffff', highlightbackground='#e6e6e6',
                    highlightthickness=1, padx=30, pady=24)
    card.pack(fill='both', expand=True, padx=22, pady=20)
    tk.Label(card, text='GoalTree', bg='#ffffff', fg='#0d0d0d',
             font=('Segoe UI', 22, 'bold')).pack(anchor='w')
    tk.Label(card, text='本地工作区与重复任务 Agent · 工作台在本窗口中打开',
             bg='#ffffff', fg='#5d5d5d', font=('Segoe UI', 10)).pack(anchor='w', pady=(4, 18))

    def pick(mode, path=None):
        choice['mode'], choice['path'] = mode, path
        root.destroy()

    demo = tk.Button(card, text='启动售后 Demo（离线）', anchor='w', justify='left',
                     bg='#0d0d0d', fg='#ffffff', activebackground='#2b2b2b',
                     activeforeground='#ffffff', relief='flat', bd=0, cursor='hand2',
                     font=('Segoe UI', 11, 'bold'), padx=16, pady=11,
                     command=lambda: pick('demo'))
    demo.pack(fill='x')
    tk.Label(card, text='脚本化夹具，不读取真实模型 Key，不发送 API 请求',
             bg='#ffffff', fg='#7a7a7a', font=('Segoe UI', 9)).pack(anchor='w', pady=(5, 12))

    def choose_folder():
        path = filedialog.askdirectory(parent=root, title='选择 GoalTree 工作区')
        if path:
            pick('workspace', path)

    workspace_button = tk.Button(card, text='打开工作区…', anchor='w',
                                 bg='#ffffff', fg='#0d0d0d', activebackground='#f2f2f2',
                                 relief='flat', bd=0, cursor='hand2',
                                 highlightthickness=1, highlightbackground='#d9d9d9',
                                 font=('Segoe UI', 11, 'bold'), padx=16, pady=11,
                                 command=choose_folder)
    workspace_button.pack(fill='x')
    tk.Label(card, text='选择本地文件夹，启动普通 Workbench',
             bg='#ffffff', fg='#7a7a7a', font=('Segoe UI', 9)).pack(anchor='w', pady=(5, 12))

    last = last_workspace()
    if last:
        tk.Label(card, text='上次工作区：%s' % last, bg='#ffffff', fg='#5d5d5d',
                 font=('Segoe UI', 9), wraplength=470, justify='left').pack(anchor='w')
        tk.Button(card, text='继续上次工作区', anchor='w',
                  bg='#ffffff', fg='#0d0d0d', activebackground='#f2f2f2',
                  relief='flat', bd=0, cursor='hand2',
                  highlightthickness=1, highlightbackground='#d9d9d9',
                  font=('Segoe UI', 10), padx=16, pady=9,
                  command=lambda: pick('workspace', last)).pack(fill='x', pady=(6, 0))

    tk.Label(card, text='服务只监听 127.0.0.1。关闭工作台窗口即停止服务并释放端口。\n'
                        '日志：%LOCALAPPDATA%\\GoalTree\\logs\\launcher.log',
             bg='#ffffff', fg='#7a7a7a', font=('Segoe UI', 9), justify='left').pack(
        anchor='w', side='bottom', pady=(16, 0))

    root.protocol('WM_DELETE_WINDOW', root.destroy)
    root.mainloop()
    if not choice:
        return None
    return choice['mode'], choice.get('path')


def _run_app_window(mode, workspace, preferred):
    if mode:
        choice = (mode, workspace)
    else:
        choice = _choose_entry()
        if not choice:
            return 0
    mode, workspace = choice
    try:
        app = build_app(mode, workspace)
        server, port = bind_server(app, preferred)
    except Exception as exc:  # noqa: BLE001 - shown to the user
        logging.exception('startup failed')
        _show_error('GoalTree 启动失败',
                    '%s\n\n可操作建议：\n'
                    '1. 关闭占用 %s 端口的程序后重试；\n'
                    '2. 确认工作区可读写；\n'
                    '3. 查看日志：%s' % (exc, preferred, user_root() / 'logs' / 'launcher.log'))
        return 1
    url = 'http://127.0.0.1:%s/' % server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    write_runtime(mode=mode, url=url, port=server.server_port, workspace=str(app.root))
    logging.info('started mode=%s url=%s workspace=%s', mode, url, app.root)
    try:
        _open_workbench(url)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        clear_runtime()
        logging.info('window closed; service stopped; port released')
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['--run-python-script'] and len(argv) >= 2:
        import runpy
        target = Path(argv[1]).resolve()
        sys.argv = [str(target)] + argv[2:]
        runpy.run_path(str(target), run_name='__main__')
        return 0
    parser = argparse.ArgumentParser(description='GoalTree portable application')
    parser.add_argument('--workspace', type=Path, help='Open a workspace directly')
    parser.add_argument('--demo', action='store_true', help='Start the offline after-sales demo')
    parser.add_argument('--port', type=int, default=None, help='Preferred port')
    parser.add_argument('--headless', action='store_true', help='No window; for automated acceptance')
    parser.add_argument('--no-browser', action='store_true', help='Do not open the browser in headless mode')
    parser.add_argument('--exit-after', type=int, default=0, help='Headless run seconds before exit')
    args = parser.parse_args(argv)
    init_logging()
    logging.info('launcher start argv=%s frozen=%s', argv, getattr(sys, 'frozen', False))
    mode = 'demo' if args.demo else ('workspace' if args.workspace else '')
    preferred = args.port or (8775 if mode == 'demo' else 8765)
    open_browser = not args.no_browser
    if args.headless:
        if not mode:
            parser.error('--headless requires --demo or --workspace')
        try:
            return _run_headless(mode, args.workspace, preferred, args.exit_after, open_browser)
        except Exception as exc:  # noqa: BLE001
            logging.exception('headless startup failed')
            print('GoalTree failed: %s' % exc)
            return 1
    try:
        return _run_app_window(mode, args.workspace, preferred)
    except Exception as exc:  # noqa: BLE001 - windowed exe has no console
        logging.exception('window startup failed')
        _show_error(
            'GoalTree 启动失败',
            '%s\n\n请确认系统已安装 Microsoft Edge WebView2 Runtime。\n日志：%s'
            % (exc, user_root() / 'logs' / 'launcher.log'))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
