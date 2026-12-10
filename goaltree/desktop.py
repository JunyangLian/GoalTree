"""Portable Windows launcher for the GoalTree Workbench.

Double-click opens a small window with two entry points: a user workspace or
the bundled offline after-sales demo. The HTTP service binds to 127.0.0.1 only,
opens the default browser when ready, and is stopped when the window closes.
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


def _run_window(mode, workspace, preferred, open_browser):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title('GoalTree')
    window.geometry('520x360')
    window.minsize(480, 320)
    window.configure(bg='#f9f9f9')
    state = {'server': None, 'thread': None, 'url': None, 'busy': False, 'closing': False}

    style = ttk.Style(window)
    try:
        style.theme_use('clam')
    except tk.TclError:
        pass
    style.configure('TButton', padding=(10, 6))
    style.configure('Accent.TButton', padding=(12, 8))

    card = tk.Frame(window, bg='#ffffff', highlightbackground='#e6e6e6',
                    highlightthickness=1, padx=24, pady=20)
    card.pack(fill='both', expand=True, padx=20, pady=18)
    tk.Label(card, text='GoalTree', bg='#ffffff', fg='#0d0d0d',
             font=('Segoe UI', 20, 'bold')).pack(anchor='w')
    tk.Label(card, text='本地工作区与重复任务 Agent', bg='#ffffff', fg='#5d5d5d',
             font=('Segoe UI', 10)).pack(anchor='w', pady=(2, 16))
    status = tk.Label(card, text='选择一个入口开始。服务只监听 127.0.0.1。',
                      bg='#ffffff', fg='#5d5d5d', anchor='w', justify='left',
                      wraplength=440, font=('Segoe UI', 9))
    status.pack(fill='x', pady=(0, 12))

    buttons = tk.Frame(card, bg='#ffffff')
    buttons.pack(fill='x')
    workspace_button = ttk.Button(buttons, text='打开工作区…')
    demo_button = ttk.Button(buttons, text='启动售后 Demo（离线）')
    last = last_workspace()
    last_button = ttk.Button(buttons, text='打开上次工作区')
    workspace_button.pack(side='left', padx=(0, 8))
    demo_button.pack(side='left', padx=(0, 8))
    if last:
        last_button.pack(side='left')

    exit_button = ttk.Button(card, text='退出 GoalTree')
    exit_button.pack(anchor='e', pady=(18, 0))

    def set_busy(value, text=None):
        state['busy'] = value
        for widget in (workspace_button, demo_button, last_button):
            widget.state(['disabled'] if value else ['!disabled'])
        if text:
            status.configure(text=text)

    def stop():
        if state['closing']:
            return
        state['closing'] = True
        server = state['server']
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                logging.exception('server shutdown failed')
            thread = state['thread']
            if thread is not None:
                thread.join(timeout=5)
            logging.info('GoalTree service stopped; runtime cleared')
        clear_runtime()
        window.destroy()

    def started(server, port, app):
        state['server'] = server
        state['url'] = 'http://127.0.0.1:%s/' % port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        state['thread'] = thread
        write_runtime(mode=state.get('mode'), url=state['url'], port=port,
                      workspace=str(app.root))
        logging.info('started mode=%s url=%s workspace=%s', state.get('mode'), state['url'], app.root)
        if open_browser:
            webbrowser.open(state['url'])
        set_busy(False, '服务已就绪：%s\n浏览器已打开。关闭本窗口或点击“退出 GoalTree”即可停止服务。'
                 % state['url'])
        window.title('GoalTree · %s' % state.get('mode'))

    def failed(exc):
        logging.exception('startup failed')
        set_busy(False, '启动失败：%s\n日志：%s' % (exc, user_root() / 'logs' / 'launcher.log'))
        messagebox.showerror('GoalTree 启动失败',
                             '%s\n\n可操作建议：\n'
                             '1. 关闭占用 8765/8775 端口的程序后重试；\n'
                             '2. 确认工作区可读写；\n'
                             '3. 查看日志：%s' % (exc, user_root() / 'logs' / 'launcher.log'))

    def start(mode, path=None):
        if state['busy'] or state['server'] is not None:
            return
        state['mode'] = mode
        set_busy(True, '正在启动…（%s）' % ('售后 Demo' if mode == 'demo' else path))
        def worker():
            try:
                app = build_app(mode, path)
                server, port = bind_server(app, preferred)
            except Exception as exc:  # noqa: BLE001 - shown to the user
                window.after(0, lambda: failed(exc))
                return
            def apply():
                if not state['closing']:
                    started(server, port, app)
            window.after(0, apply)
        threading.Thread(target=worker, daemon=True).start()

    def choose():
        path = filedialog.askdirectory(title='选择 GoalTree 工作区')
        if path:
            start('workspace', path)

    workspace_button.configure(command=choose)
    demo_button.configure(command=lambda: start('demo'))
    last_button.configure(command=lambda: start('workspace', last))
    exit_button.configure(command=stop)
    window.protocol('WM_DELETE_WINDOW', stop)

    if mode == 'demo':
        window.after(200, lambda: start('demo'))
    elif mode == 'workspace' and workspace:
        window.after(200, lambda: start('workspace', workspace))
    window.mainloop()
    stop()
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['--run-python-script'] and len(argv) >= 2:
        import runpy
        target = Path(argv[1]).resolve()
        sys.argv = [str(target)] + argv[2:]
        runpy.run_path(str(target), run_name='__main__')
        return 0
    parser = argparse.ArgumentParser(description='GoalTree portable launcher')
    parser.add_argument('--workspace', type=Path, help='Open a workspace directly')
    parser.add_argument('--demo', action='store_true', help='Start the offline after-sales demo')
    parser.add_argument('--port', type=int, default=None, help='Preferred port')
    parser.add_argument('--headless', action='store_true', help='No window; for automated acceptance')
    parser.add_argument('--no-browser', action='store_true', help='Do not open the browser')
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
        return _run_window(mode, args.workspace, preferred, open_browser)
    except Exception as exc:  # noqa: BLE001 - windowed exe has no console
        logging.exception('window startup failed')
        try:
            import tkinter.messagebox as messagebox
            messagebox.showerror('GoalTree 启动失败',
                                 '%s\n日志：%s' % (exc, user_root() / 'logs' / 'launcher.log'))
        except Exception:
            pass
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
