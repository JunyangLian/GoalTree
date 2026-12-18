"""Portable Windows application for the PauperAgent Workbench (formerly GoalTree).

Double-click opens the Workbench directly in a desktop window through the
system WebView2 control; no external browser and no test entry points are
shown. The HTTP service binds to 127.0.0.1 only and is stopped when the window
closes. The sidebar workspace selector can open or switch local folders.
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

APP_NAME = 'GoalTree'  # %LOCALAPPDATA% folder; kept so saved workspaces and model pools stay reachable
DISPLAY_NAME = 'PauperAgent'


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


def _is_temporary(path):
    return 'temp' in {part.lower() for part in Path(path).parts}


def default_workspace():
    last = last_workspace()
    if last is not None and not _is_temporary(last):
        return last
    documents = Path.home() / 'Documents'
    root = (documents if documents.is_dir() else user_root()) / 'GoalTree'
    root.mkdir(parents=True, exist_ok=True)
    return root


def build_app(workspace):
    from kernel.web import Workbench
    path = Path(workspace).expanduser().resolve()
    if not path.is_dir():
        raise ValueError('工作区不存在或不可访问：%s' % path)
    remember_workspace(path)
    app = Workbench(path, harness_profile='workbench', load_env=True)
    try:
        from kernel.model_settings import apply_saved
        apply_saved(app)
    except Exception:
        logging.exception('saved model settings could not be applied')
    return app


def bind_server(app, preferred):
    from kernel.web import make_server
    from kernel.workspace_manager import WorkspaceManager
    manager = WorkspaceManager(app)
    candidates = [preferred] + [preferred + offset for offset in range(1, 16)]
    failures = []
    for port in candidates:
        try:
            return make_server(app, port, workspace_manager=manager), port
        except OSError as exc:
            failures.append('%s: %s' % (port, exc))
    try:
        return make_server(app, 0, workspace_manager=manager), 0
    except OSError as exc:
        failures.append('auto: %s' % exc)
    raise RuntimeError('无法启动本地服务。请关闭占用端口的程序后重试。\n' + '\n'.join(failures[-4:]))


def _run_headless(workspace, preferred, exit_after, open_browser, retail_demo=False):
    app = build_app(workspace)
    server, port = bind_server(app, preferred)
    url = 'http://127.0.0.1:%s/%s' % (server.server_port, '?retail_demo=1' if retail_demo else '')
    write_runtime(mode='workspace', url=url, port=server.server_port,
                  workspace=str(app.root), headless=True)
    logging.info('headless url=%s workspace=%s', url, app.root)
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
    webview.create_window(DISPLAY_NAME, url, width=1280, height=840,
                          min_size=(960, 640), background_color='#f9f9f9')
    webview.start()


def _run_app_window(workspace, preferred, retail_demo=False):
    try:
        app = build_app(workspace)
        server, port = bind_server(app, preferred)
    except Exception as exc:  # noqa: BLE001 - shown to the user
        logging.exception('startup failed')
        _show_error(DISPLAY_NAME + ' 启动失败',
                    '%s\n\n可操作建议：\n'
                    '1. 关闭占用 %s 端口的程序后重试；\n'
                    '2. 确认工作区可读写；\n'
                    '3. 查看日志：%s' % (exc, preferred, user_root() / 'logs' / 'launcher.log'))
        return 1
    url = 'http://127.0.0.1:%s/%s' % (server.server_port, '?retail_demo=1' if retail_demo else '')
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    write_runtime(mode='offline_demo' if retail_demo else 'workspace', url=url, port=server.server_port,
                  workspace=str(app.root))
    logging.info('started url=%s workspace=%s', url, app.root)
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
    parser = argparse.ArgumentParser(description='PauperAgent portable application')
    parser.add_argument('--workspace', type=Path, help='Workspace folder (defaults to the last one)')
    parser.add_argument('--port', type=int, default=None, help='Preferred port')
    parser.add_argument('--headless', action='store_true', help='No window; for automated acceptance')
    parser.add_argument('--no-browser', action='store_true', help='Do not open the browser in headless mode')
    parser.add_argument('--exit-after', type=int, default=0, help='Headless run seconds before exit')
    parser.add_argument('--retail-demo', action='store_true', help='Open the isolated offline retail demo on launch')
    args = parser.parse_args(argv)
    init_logging()
    logging.info('launcher start argv=%s frozen=%s', argv, getattr(sys, 'frozen', False))
    workspace = args.workspace or default_workspace()
    preferred = args.port or 8765
    open_browser = not args.no_browser
    if args.headless:
        try:
            return _run_headless(workspace, preferred, args.exit_after, open_browser, args.retail_demo)
        except Exception as exc:  # noqa: BLE001
            logging.exception('headless startup failed')
            print(DISPLAY_NAME + ' failed: %s' % exc)
            return 1
    try:
        return _run_app_window(workspace, preferred, args.retail_demo)
    except Exception as exc:  # noqa: BLE001 - windowed exe has no console
        logging.exception('window startup failed')
        _show_error(
            'GoalTree 启动失败',
            '%s\n\n请确认系统已安装 Microsoft Edge WebView2 Runtime。\n日志：%s'
            % (exc, user_root() / 'logs' / 'launcher.log'))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
