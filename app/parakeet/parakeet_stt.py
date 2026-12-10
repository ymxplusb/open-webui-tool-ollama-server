#!/usr/bin/env python3
"""parakeet-stt : OpenAI-compatible speech-to-text on NVIDIA Parakeet TDT 0.6B v3 (ONNX, onnx-asr, GPU).

  POST /v1/audio/transcriptions   multipart: file, [model], [language], [response_format=json|text|verbose_json]
    -> {"text": ...}
  GET  /healthz  /v1/models

The model loads once at startup (always warm). Any audio ffmpeg can read is converted to 16 kHz mono PCM WAV first.
Requests are serialized on one GPU session (each takes well under a second). Binds 127.0.0.1 only; nginx
(the tool host ingress, Open WebUI web hosts only) fronts it. No API key of its own: the allowlist is the boundary, as for every sidecar.
"""
import email.parser, email.policy, json, os, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import onnxruntime as ort
import onnx_asr

MODEL_DIR = os.environ.get('MODEL_DIR', '/opt/parakeet/model')
MODEL_NAME = os.environ.get('MODEL_NAME', 'nemo-parakeet-tdt-0.6b-v3')
PUBLIC_ID = os.environ.get('PUBLIC_MODEL_ID', 'parakeet-tdt-0.6b-v3')
MAX_BYTES = int(os.environ.get('MAX_BYTES', str(100 * 1024 * 1024)))
MAX_SECONDS = float(os.environ.get('MAX_SECONDS', '1200'))
LOCK = threading.Lock()


def log(*a):
    print(time.strftime('%Y-%m-%dT%H:%M:%S'), *a, flush=True)


def load():
    if hasattr(ort, 'preload_dlls'):
        ort.preload_dlls()
    m = onnx_asr.load_model(MODEL_NAME, MODEL_DIR, providers=['CUDAExecutionProvider', 'CPUExecutionProvider'])
    log('loaded', MODEL_NAME, 'from', MODEL_DIR, 'available providers', ort.get_available_providers())
    return m


MODEL = load()


def to_wav(raw: bytes):
    src = tempfile.NamedTemporaryFile(delete=False, suffix='.in')
    src.write(raw)
    src.close()
    dst = src.name + '.wav'
    try:
        subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-y', '-i', src.name, '-ac', '1', '-ar', '16000',
                        '-c:a', 'pcm_s16le', '-t', str(MAX_SECONDS + 1), dst], check=True, timeout=120)
    finally:
        os.unlink(src.name)
    return dst, (os.path.getsize(dst) - 44) / 32000


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'parakeet-stt'

    def log_message(self, fmt, *a):
        log(self.address_string(), fmt % a)

    def send(self, code, body, ctype='application/json'):
        if isinstance(body, bytes):
            b = body
        elif ctype == 'application/json':
            b = json.dumps(body).encode()
        else:
            b = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def err(self, code, msg):
        self.send(code, {'error': {'message': msg, 'type': 'invalid_request_error' if code < 500 else 'server_error'}})

    def read_body(self):
        if 'chunked' in self.headers.get('Transfer-Encoding', '').lower():
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b';')[0].strip() or b'0', 16)
                if size == 0:
                    while self.rfile.readline() not in (b'\r\n', b'\n', b''):
                        pass
                    return bytes(out)
                out += self.rfile.read(size)
                self.rfile.readline()
                if len(out) > MAX_BYTES:
                    raise ValueError('upload too large')
        n = int(self.headers.get('Content-Length') or 0)
        if n > MAX_BYTES:
            raise ValueError('upload too large')
        return self.rfile.read(n) if n else b''

    def do_GET(self):
        p = self.path.split('?')[0].rstrip('/')
        if p in ('/healthz', '/v1/healthz', '/health'):
            return self.send(200, {'ok': True, 'model': PUBLIC_ID})
        if p in ('/v1/models', '/models'):
            return self.send(200, {'object': 'list', 'data': [{'id': PUBLIC_ID, 'object': 'model', 'owned_by': 'nvidia'}]})
        self.err(404, 'not found')

    def do_POST(self):
        p = self.path.split('?')[0].rstrip('/')
        if p not in ('/v1/audio/transcriptions', '/audio/transcriptions'):
            return self.err(404, 'not found')
        try:
            raw = self.read_body()
        except ValueError as e:
            return self.err(413, str(e))
        ctype = self.headers.get('Content-Type', '')
        if not ctype.startswith('multipart/form-data'):
            return self.err(400, 'expected multipart/form-data')
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b'Content-Type: ' + ctype.encode() + b'\r\n\r\n' + raw)
        fields, audio = {}, None
        for part in msg.iter_parts():
            name = part.get_param('name', header='content-disposition')
            if name == 'file':
                audio = part.get_payload(decode=True)
            elif name:
                fields[name] = part.get_payload(decode=True).decode('utf-8', 'replace').strip()
        if not audio:
            return self.err(400, 'no audio file in the request')
        t0 = time.monotonic()
        try:
            wav, secs = to_wav(audio)
        except Exception as e:
            return self.err(400, f'could not decode audio: {type(e).__name__}')
        try:
            if secs > MAX_SECONDS:
                return self.err(413, f'audio longer than {int(MAX_SECONDS)} s')
            with LOCK:
                text = MODEL.recognize(wav)
        except Exception as e:
            log('recognize failed', type(e).__name__, str(e)[:200])
            return self.err(500, 'transcription failed')
        finally:
            if os.path.exists(wav):
                os.unlink(wav)
        text = text if isinstance(text, str) else str(text)
        log('transcribed', f'{secs:.1f}s audio', f'{len(text)} chars', f'{time.monotonic() - t0:.2f}s')
        fmt = fields.get('response_format', 'json')
        if fmt == 'text':
            return self.send(200, text, 'text/plain; charset=utf-8')
        body = {'text': text}
        if fmt == 'verbose_json':
            body.update({'task': 'transcribe', 'duration': round(secs, 2), 'language': fields.get('language')})
        self.send(200, body)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8881'))
    log('parakeet-stt on 127.0.0.1:%d' % port)
    ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
