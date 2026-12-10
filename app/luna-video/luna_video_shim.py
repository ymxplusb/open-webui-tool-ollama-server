#!/usr/bin/env python3
"""luna-video-shim : an OpenAI Videos API front for LTX-2.5 on Luna's ComfyUI.

Open WebUI 0.13 generates video only through an OpenAI-compatible /videos API. ComfyUI has no such API,
so this service translates:

  GET  /v1/models                  -> the one model this shim serves (ltx-2.5-luna)
  POST /v1/videos                  -> wake Luna if asleep, queue the LTX-2.5 t2v (or i2v when an
                                      input_reference image is sent) workflow, return the job
  GET  /v1/videos/{id}             -> queued | in_progress | completed | failed (from ComfyUI queue/history)
  GET  /v1/videos/{id}/content     -> the finished MP4

The job id IS the ComfyUI prompt id, so a restart of this shim loses nothing. Stdlib only.
Bind 127.0.0.1; nginx (the tool host ingress, Open WebUI web hosts only) fronts it. Callers need the bearer key.
"""
import email.parser, email.policy, json, os, random, re, socket, sys, time, uuid
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COMFY = os.environ.get('COMFY_URL', 'http://comfyui.example.internal:8188').rstrip('/')
MODEL = os.environ.get('MODEL_ID', 'ltx-2.5-luna')
WF_DIR = os.environ.get('WF_DIR', '/opt/luna-video')
KEY = open(os.environ.get('KEY_FILE', '/etc/luna-video/key')).read().strip()
WAKE_MACS = [m for m in os.environ.get('WAKE_MACS', '').split(',') if m]
WAKE_IPS = [i for i in os.environ.get('WAKE_IPS', '').split(',') if i]
MAX_SECONDS = int(os.environ.get('MAX_SECONDS', '10'))
DEFAULT_SIZE = os.environ.get('DEFAULT_SIZE', '1280x704')
MAX_PIXELS = int(os.environ.get('MAX_PIXELS', str(1920 * 1088)))
PREFIX = 'owui-video/ltx'
JOBS = {}  # id -> {created_at, seconds, size, prompt}


def log(*a):
    print(time.strftime('%Y-%m-%dT%H:%M:%S'), *a, flush=True)


def comfy(path, data=None, headers=None, timeout=30):
    req = urllib.request.Request(COMFY + path, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get('content-type', '')


def comfy_json(path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    raw, _ = comfy(path, data, {'Content-Type': 'application/json'} if data else None, timeout)
    return json.loads(raw)


def luna_up():
    try:
        comfy('/system_stats', timeout=4)
        return True
    except Exception:
        return False


def wake_luna():
    """Magic packets to every wake-armed NIC, then wait for ComfyUI (Luna sleeps after 2 h idle)."""
    if luna_up():
        return True
    log('Luna asleep or unreachable: sending magic packets', WAKE_MACS)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for mac in WAKE_MACS:
        pkt = b'\xff' * 6 + bytes.fromhex(mac.replace(':', '').replace('-', '')) * 16
        for ip in WAKE_IPS:
            for port in (9, 7):
                try:
                    s.sendto(pkt, (ip, port))
                except OSError as e:
                    log('wol send', ip, e)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        time.sleep(5)
        if luna_up():
            log('Luna is up')
            time.sleep(10)  # ComfyUI answers a little before CUDA is settled after resume
            return True
    return False


def parse_size(size):
    m = re.fullmatch(r'\s*(\d+)\s*[xX*]\s*(\d+)\s*', size or DEFAULT_SIZE) or re.fullmatch(r'(\d+)x(\d+)', DEFAULT_SIZE)
    w, h = int(m.group(1)), int(m.group(2))
    if w * h > MAX_PIXELS:  # keep the aspect, cap the pixels
        f = (MAX_PIXELS / (w * h)) ** 0.5
        w, h = int(w * f), int(h * f)
    w, h = max(256, w // 32 * 32), max(256, h // 32 * 32)
    return w, h


def build_workflow(prompt, seconds, w, h, image_name=None):
    wf = json.load(open(os.path.join(WF_DIR, 'i2v.api.json' if image_name else 't2v.api.json')))
    for nid, node in wf.items():
        ct, ins = node['class_type'], node['inputs']
        if ct == 'PrimitiveStringMultiline':
            ins['value'] = prompt
        elif ct == 'PrimitiveInt' and nid.endswith(':362'):
            ins['value'] = seconds
        elif ct == 'PrimitiveInt' and nid.endswith(':372'):
            ins['value'] = w
        elif ct == 'PrimitiveInt' and nid.endswith(':360'):
            ins['value'] = h
        elif ct == 'RandomNoise' and ins.get('noise_seed') != 42:
            ins['noise_seed'] = random.randint(1, 2**49)
        elif ct == 'SaveVideo':
            ins['filename_prefix'] = PREFIX
        elif ct == 'LoadImage' and image_name:
            ins['image'] = image_name
    return wf


def upload_image(filename, data, content_type):
    b = uuid.uuid4().hex
    name = f'owui-{uuid.uuid4().hex[:12]}' + (os.path.splitext(filename or '')[1] or '.png')
    body = (f'--{b}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
            f'Content-Type: {content_type or "image/png"}\r\n\r\n').encode() + data + \
           f'\r\n--{b}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--{b}--\r\n'.encode()
    raw, _ = comfy('/upload/image', body, {'Content-Type': f'multipart/form-data; boundary={b}'}, 60)
    return json.loads(raw)['name']


def video_output(hist):
    for out in (hist.get('outputs') or {}).values():
        for lst in out.values():
            if isinstance(lst, list):
                for item in lst:
                    if isinstance(item, dict) and str(item.get('filename', '')).lower().endswith(('.mp4', '.webm', '.mov')):
                        return item
    return None


def job_object(jid, status, extra=None):
    j = JOBS.get(jid, {})
    o = {'id': jid, 'object': 'video', 'model': MODEL, 'status': status,
         'created_at': j.get('created_at', int(time.time())), 'seconds': str(j.get('seconds', '')),
         'size': j.get('size', '')}
    o.update(extra or {})
    return o


def job_status(jid):
    try:
        hist = comfy_json('/history/' + urllib.parse.quote(jid)).get(jid)
    except Exception as e:
        return job_object(jid, 'in_progress', {'note': f'Luna unreachable: {e}'})
    if hist:
        st = (hist.get('status') or {})
        if st.get('status_str') == 'error' or (st.get('completed') and not video_output(hist)):
            msg = 'ComfyUI reported an error'
            for m in st.get('messages') or []:
                if m and m[0] == 'execution_error':
                    msg = (m[1] or {}).get('exception_message', msg)
            return job_object(jid, 'failed', {'error': {'message': str(msg)[:500]}})
        if video_output(hist):
            return job_object(jid, 'completed', {'progress': 100})
        return job_object(jid, 'in_progress')
    q = comfy_json('/queue')
    if any(item[1] == jid for item in q.get('queue_running', [])):
        return job_object(jid, 'in_progress')
    if any(item[1] == jid for item in q.get('queue_pending', [])):
        return job_object(jid, 'queued')
    return job_object(jid, 'failed', {'error': {'message': 'job not found on Luna (restarted or cleared)'}})


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'luna-video-shim'

    def log_message(self, fmt, *a):
        log(self.address_string(), fmt % a)

    def send_json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def err(self, code, msg):
        self.send_json(code, {'error': {'message': msg, 'type': 'invalid_request_error' if code < 500 else 'server_error'}})

    def authed(self):
        if self.headers.get('Authorization', '') == 'Bearer ' + KEY:
            return True
        self.err(401, 'invalid or missing bearer key')
        return False

    def path_parts(self):
        p = urllib.parse.urlparse(self.path).path.rstrip('/')
        if p.startswith('/v1'):
            p = p[3:]
        return p

    def do_GET(self):
        p = self.path_parts()
        if p == '/healthz':
            return self.send_json(200, {'ok': True, 'luna': luna_up()})
        if not self.authed():
            return
        if p == '/models':
            return self.send_json(200, {'object': 'list', 'data': [
                {'id': MODEL, 'object': 'model', 'owned_by': 'luna2024-comfyui', 'video': True}]})
        m = re.fullmatch(r'/videos/([\w-]+)(/content)?', p)
        if not m:
            return self.err(404, 'not found')
        jid = m.group(1)
        if not m.group(2):
            return self.send_json(200, job_status(jid))
        try:
            hist = comfy_json('/history/' + jid).get(jid) or {}
            item = video_output(hist)
            if not item:
                return self.err(404, 'video not ready')
            q = urllib.parse.urlencode({'filename': item['filename'], 'subfolder': item.get('subfolder', ''),
                                        'type': item.get('type', 'output')})
            data, ctype = comfy('/view?' + q, timeout=120)
        except Exception as e:
            return self.err(502, f'could not fetch the video from Luna: {e}')
        self.send_response(200)
        self.send_header('Content-Type', ctype.split(';')[0] or 'video/mp4')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if not self.authed():
            return
        if self.path_parts() != '/videos':
            return self.err(404, 'not found')
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n) if n else b''
        ctype = self.headers.get('Content-Type', '')
        fields, image = {}, None
        if ctype.startswith('multipart/form-data'):
            msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b'Content-Type: ' + ctype.encode() + b'\r\n\r\n' + raw)
            for part in msg.iter_parts():
                name = part.get_param('name', header='content-disposition')
                if part.get_filename() is not None:
                    image = (part.get_filename(), part.get_payload(decode=True), part.get_content_type())
                elif name:
                    fields[name] = part.get_payload(decode=True).decode('utf-8', 'replace')
        else:
            try:
                fields = json.loads(raw or b'{}')
            except ValueError:
                return self.err(400, 'body must be multipart/form-data or JSON')
        prompt = (fields.get('prompt') or '').strip()
        if not prompt:
            return self.err(400, 'prompt is required')
        try:
            seconds = int(float(fields.get('seconds') or 5))
        except ValueError:
            seconds = 5
        seconds = min(max(seconds, 1), MAX_SECONDS)
        w, h = parse_size(fields.get('size'))
        if not wake_luna():
            return self.err(503, 'Luna2024 did not wake up (it may be powered off); try again later')
        try:
            image_name = upload_image(*image) if image and image[1] else None
            wf = build_workflow(prompt, seconds, w, h, image_name)
            r = comfy_json('/prompt', {'prompt': wf, 'client_id': 'luna-video-shim'})
        except urllib.error.HTTPError as e:
            return self.err(502, f'ComfyUI refused the job: {e.read()[:400].decode("utf-8", "replace")}')
        except Exception as e:
            return self.err(502, f'ComfyUI error: {e}')
        jid = r['prompt_id']
        JOBS[jid] = {'created_at': int(time.time()), 'seconds': seconds, 'size': f'{w}x{h}', 'prompt': prompt[:200]}
        log('queued', jid, 'i2v' if image_name else 't2v', f'{w}x{h}', f'{seconds}s')
        self.send_json(200, job_object(jid, 'queued'))


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8795'))
    log('luna-video-shim on 127.0.0.1:%d -> %s' % (port, COMFY))
    ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
