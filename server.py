#!/usr/bin/env python3
import argparse
import json
import os
import re
import time
import threading
import base64
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import urllib.request
import urllib.error
from datetime import datetime
import difflib


class TokenBucket:
    def __init__(self, rate, capacity):
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.last_update = time.time()
        self.lock = threading.Lock()

    def consume(self, tokens=1):
        with self.lock:
            now = time.time()
            elapsed = now - self.last_update
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            self.last_update = now
            if self.tokens >= tokens:
                self.tokens -= tokens
                return True
            return False

    def wait_for_token(self):
        while not self.consume():
            time.sleep(0.01)


RECORDINGS_DIR = 'recordings'
os.makedirs(RECORDINGS_DIR, exist_ok=True)

CONFIG = {
    'path_prefixes': [],
    'ignore_extensions': ['.js', '.css', '.png', '.jpg', '.jpeg', '.gif', '.svg', '.ico', '.woff', '.woff2', '.ttf', '.eot']
}


def should_filter_request(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in CONFIG['ignore_extensions']:
        return True
    if CONFIG['path_prefixes']:
        if not any(path.startswith(prefix) for prefix in CONFIG['path_prefixes']):
            return True
    return False


def save_recording(recording_data, filename=None):
    if not filename:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f'recording_{timestamp}.json'
    filepath = os.path.join(RECORDINGS_DIR, filename)
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(recording_data, f, indent=2, ensure_ascii=False)
    return filename


def load_recording(filename):
    filepath = os.path.join(RECORDINGS_DIR, filename)
    with open(filepath, 'r', encoding='utf-8') as f:
        return json.load(f)


def list_recordings():
    recordings = []
    for f in os.listdir(RECORDINGS_DIR):
        if f.endswith('.json'):
            filepath = os.path.join(RECORDINGS_DIR, f)
            stat = os.stat(filepath)
            try:
                with open(filepath, 'r', encoding='utf-8') as rf:
                    data = json.load(rf)
                    count = len(data.get('records', []))
            except:
                count = 0
            recordings.append({
                'filename': f,
                'size': stat.st_size,
                'created': datetime.fromtimestamp(stat.st_ctime).isoformat(),
                'record_count': count
            })
    return sorted(recordings, key=lambda x: x['created'], reverse=True)


class ProxyHandler(BaseHTTPRequestHandler):
    target_url = None
    current_recording = None
    records = []

    def do_GET(self):
        self.handle_request('GET')

    def do_POST(self):
        self.handle_request('POST')

    def do_PUT(self):
        self.handle_request('PUT')

    def do_DELETE(self):
        self.handle_request('DELETE')

    def do_PATCH(self):
        self.handle_request('PATCH')

    def do_HEAD(self):
        self.handle_request('HEAD')

    def do_OPTIONS(self):
        self.handle_request('OPTIONS')

    def handle_request(self, method):
        if should_filter_request(self.path):
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b'Filtered')
            return

        target_parsed = urlparse(self.target_url)
        target_host = target_parsed.netloc
        target_scheme = target_parsed.scheme

        url = f"{target_scheme}://{target_host}{self.path}"

        request_body = b''
        if 'Content-Length' in self.headers:
            content_length = int(self.headers['Content-Length'])
            request_body = self.rfile.read(content_length)

        request_headers = dict(self.headers)
        request_headers.pop('Host', None)

        record = {
            'timestamp': datetime.now().isoformat(),
            'method': method,
            'url': url,
            'path': self.path,
            'request_headers': request_headers,
            'request_body_b64': base64.b64encode(request_body).decode()
        }

        try:
            req = urllib.request.Request(url, data=request_body if method != 'GET' else None, headers=request_headers, method=method)
            with urllib.request.urlopen(req, timeout=30) as response:
                response_body = response.read()
                response_headers = dict(response.headers)

                response_headers.pop('Transfer-Encoding', None)
                response_headers['Content-Length'] = str(len(response_body))

                record['response_status'] = response.status
                record['response_headers'] = response_headers
                record['response_body_b64'] = base64.b64encode(response_body).decode()

                self.send_response(response.status)
                for key, value in response_headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(response_body)

        except urllib.error.HTTPError as e:
            response_body = e.read()
            response_headers = dict(e.headers)

            response_headers.pop('Transfer-Encoding', None)
            response_headers['Content-Length'] = str(len(response_body))

            record['response_status'] = e.code
            record['response_headers'] = response_headers
            record['response_body_b64'] = base64.b64encode(response_body).decode()

            self.send_response(e.code)
            for key, value in response_headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(response_body)
        except Exception as e:
            error_body = str(e).encode('utf-8')
            record['response_status'] = 500
            record['response_headers'] = {'Content-Length': str(len(error_body))}
            record['response_body_b64'] = base64.b64encode(error_body).decode()

            self.send_response(500)
            self.send_header('Content-Length', str(len(error_body)))
            self.end_headers()
            self.wfile.write(error_body)

        self.records.append(record)

    def log_message(self, format, *args):
        pass


class WebUIHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/' or path == '/index.html':
            self.send_html(INDEX_HTML)
        elif path == '/api/recordings':
            self.send_json(list_recordings())
        elif path.startswith('/api/recordings/'):
            filename = path[len('/api/recordings/'):]
            try:
                self.send_json(load_recording(filename))
            except:
                self.send_response(404)
                self.end_headers()
        elif path == '/api/config':
            self.send_json(CONFIG)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/api/playback':
            content_length = int(self.headers['Content-Length'])
            body = json.loads(self.rfile.read(content_length))
            filename = body.get('filename')
            rate = body.get('rate', 1)
            target = body.get('target')

            result = run_playback(filename, rate, target)
            self.send_json(result)
        elif path == '/api/config':
            content_length = int(self.headers['Content-Length'])
            config = json.loads(self.rfile.read(content_length))
            CONFIG.update(config)
            self.send_json({'status': 'ok'})
        elif path == '/api/stop_recording':
            if hasattr(self.server, 'proxy_server') and self.server.proxy_server:
                if len(self.server.proxy_server.RequestHandlerClass.records) > 0:
                    recording_data = {
                        'target': self.server.proxy_server.RequestHandlerClass.target_url,
                        'created': datetime.now().isoformat(),
                        'records': self.server.proxy_server.RequestHandlerClass.records
                    }
                    save_recording(recording_data)
                self.server.proxy_server.shutdown()
                self.server.proxy_server = None
            self.send_json({'status': 'ok'})
        else:
            self.send_response(404)
            self.end_headers()

    def send_html(self, content):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(content.encode('utf-8'))

    def send_json(self, data):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode('utf-8'))

    def log_message(self, format, *args):
        pass


def compare_bodies(original_body_bytes, new_body_bytes):
    try:
        original_json = json.loads(original_body_bytes.decode('utf-8'))
        new_json = json.loads(new_body_bytes.decode('utf-8'))
        if original_json == new_json:
            return True, 1.0, 'json_match'
        else:
            return False, 0.0, 'json_mismatch'
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass

    try:
        original_str = original_body_bytes.decode('utf-8')
        new_str = new_body_bytes.decode('utf-8')
        similarity = difflib.SequenceMatcher(None, original_str, new_str).ratio()
        return original_str == new_str, similarity, 'string_compare'
    except UnicodeDecodeError:
        return original_body_bytes == new_body_bytes, 1.0 if original_body_bytes == new_body_bytes else 0.0, 'binary_compare'


def run_playback(filename, rate=1, target_url=None):
    recording = load_recording(filename)
    records = recording['records']

    if not target_url:
        target_url = recording['target']

    target_parsed = urlparse(target_url)
    target_host = target_parsed.netloc
    target_scheme = target_parsed.scheme

    bucket = TokenBucket(rate, rate)
    results = []

    for i, record in enumerate(records):
        bucket.wait_for_token()

        original_path = record['path']
        url = f"{target_scheme}://{target_host}{original_path}"

        request_body = base64.b64decode(record['request_body_b64']) if record.get('request_body_b64') else b''
        request_headers = record['request_headers']
        method = record['method']

        original_response_body = base64.b64decode(record['response_body_b64']) if record.get('response_body_b64') else b''

        result = {
            'index': i,
            'method': method,
            'path': original_path,
            'original_status': record['response_status']
        }

        try:
            req = urllib.request.Request(url, data=request_body if method != 'GET' else None, headers=request_headers, method=method)
            with urllib.request.urlopen(req, timeout=30) as response:
                response_body = response.read()
                result['new_status'] = response.status
                result['success'] = True
        except urllib.error.HTTPError as e:
            response_body = e.read()
            result['new_status'] = e.code
            result['success'] = False
        except Exception as e:
            response_body = str(e).encode('utf-8')
            result['new_status'] = 500
            result['success'] = False

        status_match = result['original_status'] == result['new_status']
        body_match, body_similarity, compare_type = compare_bodies(original_response_body, response_body)
        result['status_match'] = status_match
        result['body_similarity'] = body_similarity
        result['compare_type'] = compare_type
        result['has_diff'] = not status_match or not body_match

        results.append(result)

    diff_count = sum(1 for r in results if r['has_diff'])
    return {
        'total': len(results),
        'diff_count': diff_count,
        'diffs': [r for r in results if r['has_diff']],
        'results': results
    }


INDEX_HTML = '''<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>HTTP 录制回放工具</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { font-family: -apple-system, sans-serif; padding: 20px; max-width: 1400px; margin: 0 auto; }
        h1 { margin-bottom: 20px; color: #333; }
        .tabs { display: flex; gap: 10px; margin-bottom: 20px; border-bottom: 1px solid #eee; }
        .tab { padding: 10px 20px; cursor: pointer; border: none; background: none; font-size: 16px; }
        .tab.active { border-bottom: 2px solid #007bff; color: #007bff; }
        .tab-content { display: none; }
        .tab-content.active { display: block; }
        .card { background: #f8f9fa; border-radius: 8px; padding: 20px; margin-bottom: 20px; }
        button { background: #007bff; color: white; border: none; padding: 8px 16px; border-radius: 4px; cursor: pointer; }
        button:hover { background: #0056b3; }
        button:disabled { background: #ccc; cursor: not-allowed; }
        table { width: 100%; border-collapse: collapse; margin-top: 10px; }
        th, td { padding: 12px; text-align: left; border-bottom: 1px solid #ddd; }
        th { background: #f1f3f4; }
        tr:hover { background: #f5f5f5; }
        .diff { color: #dc3545; font-weight: bold; }
        .success { color: #28a745; }
        pre { background: #fff; padding: 15px; border-radius: 4px; overflow-x: auto; max-height: 400px; }
        .config-group { margin-bottom: 15px; }
        label { display: block; margin-bottom: 5px; font-weight: 500; }
        input, textarea { width: 100%; padding: 8px; border: 1px solid #ddd; border-radius: 4px; }
        .status { padding: 4px 8px; border-radius: 4px; font-size: 12px; }
        .status.running { background: #d4edda; color: #155724; }
        .status.stopped { background: #f8d7da; color: #721c24; }
    </style>
</head>
<body>
    <h1>HTTP 录制回放工具</h1>

    <div class="tabs">
        <button class="tab active" onclick="showTab('recordings')">录制文件</button>
        <button class="tab" onclick="showTab('config')">配置</button>
        <button class="tab" onclick="showTab('playback')">回放</button>
    </div>

    <div id="recordings" class="tab-content active">
        <div class="card">
            <h3>录制文件列表</h3>
            <table id="recordingsTable">
                <thead>
                    <tr><th>文件名</th><th>创建时间</th><th>记录数</th><th>大小</th><th>操作</th></tr>
                </thead>
                <tbody></tbody>
            </table>
        </div>
        <div id="recordingDetail" class="card" style="display:none;">
            <h3>录制详情</h3>
            <div id="detailContent"></div>
        </div>
    </div>

    <div id="config" class="tab-content">
        <div class="card">
            <h3>过滤配置</h3>
            <div class="config-group">
                <label>路径前缀（逗号分隔，留空则录制所有）</label>
                <input type="text" id="pathPrefixes" placeholder="/api,/v1">
            </div>
            <div class="config-group">
                <label>忽略的扩展名（逗号分隔）</label>
                <input type="text" id="ignoreExts" value=".js,.css,.png,.jpg,.jpeg,.gif,.svg,.ico">
            </div>
            <button onclick="saveConfig()">保存配置</button>
        </div>
    </div>

    <div id="playback" class="tab-content">
        <div class="card">
            <h3>回放控制</h3>
            <div class="config-group">
                <label>选择录制文件</label>
                <select id="playbackFile"></select>
            </div>
            <div class="config-group">
                <label>目标服务器（留空使用录制时的目标）</label>
                <input type="text" id="playbackTarget" placeholder="http://api.example.com">
            </div>
            <div class="config-group">
                <label>回放速率 (QPS)</label>
                <input type="number" id="playbackRate" value="1" min="1">
            </div>
            <button onclick="startPlayback()">开始回放</button>
        </div>
        <div id="playbackResult" class="card" style="display:none;">
            <h3>回放结果</h3>
            <div id="playbackSummary"></div>
            <table id="playbackTable">
                <thead>
                    <tr><th>#</th><th>方法</th><th>路径</th><th>原状态</th><th>新状态</th><th>比较类型</th><th>相似度</th><th>差异</th></tr>
                </thead>
                <tbody></tbody>
            </table>
        </div>
    </div>

    <script>
        let recordings = [];
        let currentRecording = null;

        function showTab(name) {
            document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
            document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
            event.target.classList.add('active');
            document.getElementById(name).classList.add('active');
        }

        async function loadRecordings() {
            const res = await fetch('/api/recordings');
            recordings = await res.json();
            const tbody = document.querySelector('#recordingsTable tbody');
            tbody.innerHTML = '';
            recordings.forEach(r => {
                const tr = document.createElement('tr');
                tr.innerHTML = `
                    <td>${r.filename}</td>
                    <td>${new Date(r.created).toLocaleString()}</td>
                    <td>${r.record_count}</td>
                    <td>${(r.size / 1024).toFixed(2)} KB</td>
                    <td>
                        <button onclick="viewRecording('${r.filename}')">查看</button>
                        <button onclick="selectForPlayback('${r.filename}')">回放</button>
                    </td>
                `;
                tbody.appendChild(tr);
            });

            const select = document.getElementById('playbackFile');
            select.innerHTML = '';
            recordings.forEach(r => {
                const opt = document.createElement('option');
                opt.value = r.filename;
                opt.textContent = r.filename;
                select.appendChild(opt);
            });
        }

        function tryDecodeBase64(b64) {
            if (!b64) return '(空)';
            try {
                const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
                const decoder = new TextDecoder('utf-8', { fatal: false });
                return decoder.decode(bytes);
            } catch (e) {
                return '(二进制数据，无法显示)';
            }
        }

        async function viewRecording(filename) {
            const res = await fetch('/api/recordings/' + filename);
            currentRecording = await res.json();
            const detail = document.getElementById('recordingDetail');
            const content = document.getElementById('detailContent');

            let html = `<p><strong>目标服务器:</strong> ${currentRecording.target}</p>
                <p><strong>记录数:</strong> ${currentRecording.records.length}</p>
                <h4>请求列表:</h4>`;

            currentRecording.records.forEach((r, i) => {
                const requestBodyDecoded = tryDecodeBase64(r.request_body_b64);
                const responseBodyDecoded = tryDecodeBase64(r.response_body_b64);
                html += `
                    <div style="margin: 10px 0; padding: 10px; background: #fff; border-radius: 4px;">
                        <strong>${r.method} ${r.path}</strong> (${r.response_status})
                        <details>
                            <summary>查看详情</summary>
                            <p><strong>请求头:</strong></p>
                            <pre>${JSON.stringify(r.request_headers, null, 2)}</pre>
                            <p><strong>请求体:</strong></p>
                            <pre>${requestBodyDecoded || '(空)'}</pre>
                            <p><strong>响应头:</strong></p>
                            <pre>${JSON.stringify(r.response_headers, null, 2)}</pre>
                            <p><strong>响应体:</strong></p>
                            <pre>${responseBodyDecoded || '(空)'}</pre>
                        </details>
                    </div>
                `;
            });

            content.innerHTML = html;
            detail.style.display = 'block';
        }

        function selectForPlayback(filename) {
            document.getElementById('playbackFile').value = filename;
            showTab('playback');
        }

        async function loadConfig() {
            const res = await fetch('/api/config');
            const config = await res.json();
            document.getElementById('pathPrefixes').value = config.path_prefixes.join(',');
            document.getElementById('ignoreExts').value = config.ignore_extensions.join(',');
        }

        async function saveConfig() {
            const prefixes = document.getElementById('pathPrefixes').value.split(',').map(s => s.trim()).filter(s => s);
            const exts = document.getElementById('ignoreExts').value.split(',').map(s => s.trim()).filter(s => s);
            await fetch('/api/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ path_prefixes: prefixes, ignore_extensions: exts })
            });
            alert('配置已保存');
        }

        function getCompareTypeName(type) {
            const names = {
                'json_match': 'JSON匹配',
                'json_mismatch': 'JSON不匹配',
                'string_compare': '字符串比较',
                'binary_compare': '二进制比较'
            };
            return names[type] || type;
        }

        async function startPlayback() {
            const filename = document.getElementById('playbackFile').value;
            const rate = parseInt(document.getElementById('playbackRate').value);
            const target = document.getElementById('playbackTarget').value || null;

            if (!filename) {
                alert('请选择录制文件');
                return;
            }

            const btn = event.target;
            btn.disabled = true;
            btn.textContent = '回放中...';

            const res = await fetch('/api/playback', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ filename, rate, target })
            });
            const result = await res.json();

            document.getElementById('playbackResult').style.display = 'block';
            document.getElementById('playbackSummary').innerHTML = `
                <p>总计: ${result.total} 条请求</p>
                <p>存在差异: ${result.diff_count} 条</p>
            `;

            const tbody = document.querySelector('#playbackTable tbody');
            tbody.innerHTML = '';
            result.results.forEach(r => {
                const tr = document.createElement('tr');
                tr.className = r.has_diff ? 'diff' : 'success';
                tr.innerHTML = `
                    <td>${r.index + 1}</td>
                    <td>${r.method}</td>
                    <td>${r.path}</td>
                    <td>${r.original_status}</td>
                    <td>${r.new_status}</td>
                    <td>${getCompareTypeName(r.compare_type)}</td>
                    <td>${(r.body_similarity * 100).toFixed(1)}%</td>
                    <td>${r.has_diff ? '是' : '否'}</td>
                `;
                tbody.appendChild(tr);
            });

            btn.disabled = false;
            btn.textContent = '开始回放';
        }

        loadRecordings();
        loadConfig();
    </script>
</body>
</html>'''


def run_proxy(mode, target_url, port, webui_port=8000):
    ProxyHandler.target_url = target_url
    ProxyHandler.records = []

    proxy_server = HTTPServer(('0.0.0.0', port), ProxyHandler)
    print(f"代理服务器已启动: http://0.0.0.0:{port}")
    print(f"目标服务器: {target_url}")
    print(f"Web UI: http://localhost:{webui_port}")

    web_server = HTTPServer(('0.0.0.0', webui_port), WebUIHandler)
    web_server.proxy_server = proxy_server

    proxy_thread = threading.Thread(target=proxy_server.serve_forever)
    proxy_thread.daemon = True
    proxy_thread.start()

    try:
        web_server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if len(ProxyHandler.records) > 0:
            recording_data = {
                'target': target_url,
                'created': datetime.now().isoformat(),
                'records': ProxyHandler.records
            }
            filename = save_recording(recording_data)
            print(f"已保存录制文件: {filename}")
        proxy_server.shutdown()


def main():
    parser = argparse.ArgumentParser(description='HTTP 录制回放工具')
    parser.add_argument('--mode', required=True, choices=['record', 'webui'], help='运行模式')
    parser.add_argument('--target', help='目标服务器 URL')
    parser.add_argument('--port', type=int, default=8080, help='代理端口')
    parser.add_argument('--webui-port', type=int, default=8000, help='Web UI 端口')
    args = parser.parse_args()

    if args.mode == 'record':
        if not args.target:
            print("--target 参数在录制模式下是必需的")
            return
        run_proxy(args.mode, args.target, args.port, args.webui_port)
    elif args.mode == 'webui':
        web_server = HTTPServer(('0.0.0.0', args.webui_port), WebUIHandler)
        web_server.proxy_server = None
        print(f"Web UI 已启动: http://localhost:{args.webui_port}")
        try:
            web_server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
