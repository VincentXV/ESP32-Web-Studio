import base64, binascii, hashlib, json, mimetypes, os, re, struct, subprocess, tempfile, urllib.request, urllib.error, secrets, threading, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.environ.pop('SSLKEYLOGFILE', None)
TOKEN = secrets.token_urlsafe(32)
MPREMOTE = str(Path.home() / '.local/bin/mpremote.exe')

def midi_summary(raw):
    if len(raw) < 14 or raw[:4] != b'MThd': raise ValueError('MIDI 檔案格式不正確')
    header_len = int.from_bytes(raw[4:8], 'big')
    if header_len < 6 or len(raw) < 8 + header_len: raise ValueError('MIDI 標頭不完整')
    fmt, tracks, division = struct.unpack('>HHH', raw[8:14])
    if division & 0x8000: raise ValueError('暫不支援使用 SMPTE 時間格式的 MIDI')
    lines = [f'MIDI 格式 {fmt}，{tracks} 軌，每四分音符 {division} ticks。以下時間以每軌累積 ticks 表示。']
    pos = 8 + header_len
    for track in range(tracks):
        if raw[pos:pos+4] != b'MTrk' or pos+8 > len(raw): raise ValueError('MIDI 音軌格式不正確')
        end = pos + 8 + int.from_bytes(raw[pos+4:pos+8], 'big'); pos += 8
        if end > len(raw): raise ValueError('MIDI 音軌不完整')
        tick = 0; running = None; lines.append(f'音軌 {track+1}:')
        def varint():
            nonlocal pos
            value = 0
            for _ in range(4):
                if pos >= end: raise ValueError('MIDI 事件不完整')
                b = raw[pos]; pos += 1; value = (value << 7) | (b & 127)
                if not b & 128: return value
            raise ValueError('MIDI 事件長度不正確')
        while pos < end:
            tick += varint()
            if pos >= end: raise ValueError('MIDI 事件不完整')
            status = raw[pos]
            if status & 128:
                pos += 1
                if status < 0xf0: running = status
            elif running is not None: status = running
            else: raise ValueError('MIDI running status 不正確')
            if status == 0xff:
                running = None
                if pos >= end: raise ValueError('MIDI 中繼事件不完整')
                kind = raw[pos]; pos += 1; length = varint(); value = raw[pos:pos+length]; pos += length
                if pos > end: raise ValueError('MIDI 中繼事件不完整')
                if kind == 0x51 and len(value) == 3:
                    tempo = int.from_bytes(value, 'big')
                    if tempo: lines.append(f'tick {tick}: 速度 {60000000/tempo:.2f} BPM')
                elif kind == 0x58 and len(value) >= 2: lines.append(f'tick {tick}: 拍號 {value[0]}/{2**value[1]}')
                elif kind in (1,3,5,6): lines.append(f'tick {tick}: 文字 {value.decode("utf-8", "replace")[:200]}')
            elif status in (0xf0, 0xf7):
                running = None; length = varint(); pos += length
                if pos > end: raise ValueError('MIDI 系統事件不完整')
            elif 0x80 <= status < 0xf0:
                command = status & 0xf0; count = 1 if command in (0xc0,0xd0) else 2
                if pos + count > end: raise ValueError('MIDI 音符事件不完整')
                a = raw[pos]; b = raw[pos+1] if count == 2 else 0; pos += count; channel = (status & 15)+1
                if command == 0x90 and b: lines.append(f'tick {tick}: channel {channel} note on {a} velocity {b}')
                elif command == 0x80 or (command == 0x90 and b == 0): lines.append(f'tick {tick}: channel {channel} note off {a}')
                elif command == 0xc0: lines.append(f'tick {tick}: channel {channel} program {a}')
            else: raise ValueError('不支援的 MIDI 事件')
            if len(lines) >= 5000:
                lines.append('事件過多，後續內容已省略。'); return '\n'.join(lines)
    return '\n'.join(lines)

def transcribe_audio(raw, ext, key):
    boundary = '----ESP32Studio' + secrets.token_hex(16)
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\ngpt-transcribe\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio{ext}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n').encode() + raw + f'\r\n--{boundary}--\r\n'.encode()
    req = urllib.request.Request('https://api.openai.com/v1/audio/transcriptions', data=body,
        headers={'Authorization':'Bearer '+key, 'Content-Type':'multipart/form-data; boundary='+boundary})
    try:
        with urllib.request.urlopen(req, timeout=180) as response: return json.load(response).get('text','')
    except urllib.error.HTTPError as e:
        try: msg=json.load(e).get('error',{}).get('message','音檔轉錄失敗')
        except Exception: msg='音檔轉錄失敗'
        raise ValueError('音檔轉錄失敗：' + msg)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def reply(self, status, data, kind='application/json; charset=utf-8'):
        raw = (json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else data).encode('utf-8')
        self.send_response(status); self.send_header('Content-Type', kind); self.send_header('Content-Length', str(len(raw))); self.send_header('Cache-Control', 'no-store'); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        if self.path == '/': return self.reply(200, (ROOT / 'index.html').read_text(encoding='utf-8').replace('__TOKEN__', TOKEN), 'text/html; charset=utf-8')
        if self.path == '/api/board-config':
            try: return self.reply(200, json.loads((ROOT / 'board-config.json').read_text(encoding='utf-8')))
            except (OSError, ValueError) as e: return self.reply(500, {'error':'無法讀取硬體設定：' + str(e)})
        self.reply(404, {'error':'Not found'})
    def do_POST(self):
        if self.headers.get('X-Studio-Token') != TOKEN or self.headers.get('Origin') not in ('http://127.0.0.1:8765', 'http://localhost:8765'):
            return self.reply(403, {'error':'無效的請求來源'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length > 16000000: raise ValueError('附件總大小超過限制')
            data = json.loads(self.rfile.read(length))
            if self.path == '/api/ports':
                p = subprocess.run([MPREMOTE, 'connect', 'list'], capture_output=True, text=True, timeout=15)
                if p.returncode: raise ValueError(p.stderr or p.stdout)
                return self.reply(200, {'ports':[x.split()[0] for x in p.stdout.splitlines() if x.startswith('COM')]})
            if self.path == '/api/chat':
                key = data.get('key','').strip()
                if not key: raise ValueError('請先在設定中輸入 OpenAI API key')
                model = data.get('model','gpt-5.2'); effort = data.get('effort','medium')
                messages = data.get('messages', [])[-30:]
                if not isinstance(messages, list): raise ValueError('訊息格式錯誤')
                instructions = '你是一位 ESP32 與 MicroPython 開發夥伴。請用繁體中文回答。編寫程式時提供完整可執行的 Python 程式碼區塊，考慮硬體接線和腳位；不確定的地方先詢問。'
                try:
                    board = json.loads((ROOT / 'board-config.json').read_text(encoding='utf-8'))
                except (OSError, ValueError) as e:
                    raise ValueError('無法讀取硬體設定：' + str(e))
                instructions += '\n使用者已確認以下硬體設定。討論與撰寫程式時請使用此設定的 GPIO；標為 null 的內容請勿猜測，應先確認：\n' + json.dumps(board, ensure_ascii=False)
                code = data.get('code', '')
                if isinstance(code, str) and messages:
                    messages = list(messages)
                    last = dict(messages[-1])
                    last['content'] += '\n\n目前編輯器的 main.py（作為參考）：\n```python\n' + code[:50000] + '\n```'
                    messages[-1] = last
                api_messages = []; transcripts = {}
                for message_index, message in enumerate(messages):
                    content = [{'type': 'input_text', 'text': message.get('content', '')}]
                    for attachment_index, attachment in enumerate(message.get('attachments', [])):
                        name = attachment.get('name', 'file')[:200]
                        mime = attachment.get('type', '')
                        ext = Path(name).suffix.lower()
                        if 'transcript' in attachment:
                            content.append({'type':'input_text', 'text':'語音附件 ' + name + ' 的逐字稿：\n' + attachment['transcript']})
                            continue
                        encoded = attachment.get('data', '')
                        try:
                            raw = base64.b64decode(encoded, validate=True)
                        except (ValueError, binascii.Error):
                            raise ValueError('附件格式錯誤')
                        if len(raw) > 8 * 1024 * 1024:
                            raise ValueError('單一附件不可超過 8 MB')
                        if ext in ('.mid', '.midi'):
                            content.append({'type':'input_text', 'text':'MIDI 附件 ' + name + ' 的事件資料：\n' + midi_summary(raw)})
                        elif ext in ('.flac','.mp3','.mp4','.mpeg','.mpga','.m4a','.ogg','.wav','.webm'):
                            digest = hashlib.sha256(raw).hexdigest()
                            transcript = transcripts.get(digest)
                            if transcript is None: transcript = transcribe_audio(raw, ext, key); transcripts[digest] = transcript
                            transcripts[f'{message_index}:{attachment_index}'] = transcript
                            content.append({'type':'input_text', 'text':'語音附件 ' + name + ' 的逐字稿：\n' + transcript})
                        elif mime in ('image/png', 'image/jpeg', 'image/webp', 'image/gif'):
                            content.append({'type':'input_text', 'text':'圖片附件：' + name})
                            content.append({'type':'input_image', 'image_url':'data:' + mime + ';base64,' + encoded})
                        elif ext in ('.pdf','.doc','.docx','.dot','.odt','.rtf','.ppt','.pptx','.pot','.pps','.xls','.xlsx','.xla','.xlsm','.tsv','.iif'):
                            file_mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
                            content.append({'type':'input_file', 'filename':name, 'file_data':'data:' + file_mime + ';base64,' + encoded})
                        else:
                            try:
                                text = raw.decode('utf-8-sig')
                                if '\x00' in text: raise UnicodeDecodeError('utf-8', raw, 0, 1, 'binary data')
                            except UnicodeDecodeError:
                                raise ValueError('目前無法解析此檔案格式：' + name + '。可改為 UTF-8 文字、PDF 或支援的音訊、圖片、Office、MIDI 格式。')
                            content.append({'type':'input_text', 'text':'附件 ' + name + ' 的內容：\n' + text})
                    if message.get('role') == 'assistant':
                        api_messages.append({'role':'assistant', 'content':message.get('content','')})
                    else:
                        api_messages.append({'role':'user', 'content':content})
                payload = {'model':model,'instructions':instructions,'input':api_messages,'reasoning':{'effort':effort}}
                req = urllib.request.Request('https://api.openai.com/v1/responses', data=json.dumps(payload).encode(), headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
                try:
                    with urllib.request.urlopen(req, timeout=180) as response: result=json.load(response)
                except urllib.error.HTTPError as e:
                    try: err=json.load(e).get('error',{}).get('message','API 請求失敗')
                    except Exception: err='API 請求失敗'
                    raise ValueError(err)
                output = '\n'.join(c.get('text','') for item in result.get('output',[]) for c in item.get('content',[]) if c.get('type') == 'output_text')
                if not output: raise ValueError('API 沒有回傳文字，請調整模型或思考程度後重試。')
                return self.reply(200, {'text':output, 'transcripts':transcripts})
            if self.path == '/api/upload':
                port = data.get('port',''); code=data.get('code','')
                if not re.fullmatch(r'COM[1-9][0-9]*',port): raise ValueError('請選擇有效的 COM 埠')
                if not isinstance(code,str) or not code.strip(): raise ValueError('編輯器沒有程式碼')
                with tempfile.TemporaryDirectory() as folder:
                    path=Path(folder)/'main.py'; path.write_text(code,encoding='utf-8')
                    p=subprocess.run([MPREMOTE,'connect',port,'fs','cp',str(path),':main.py'],capture_output=True,text=True,timeout=30)
                    if p.returncode: raise ValueError((p.stderr or p.stdout).strip())
                    p=subprocess.run([MPREMOTE,'connect',port,'reset'],capture_output=True,text=True,timeout=15)
                    if p.returncode: raise ValueError('已上傳 main.py，但重新啟動失敗：'+(p.stderr or p.stdout))
                return self.reply(200, {'message':'main.py 已上傳，開發板已重啟。'})
            self.reply(404, {'error':'Not found'})
        except Exception as e: self.reply(400, {'error':str(e)})

if __name__ == '__main__':
    server=ThreadingHTTPServer(('127.0.0.1',8765),Handler)
    print('ESP32 Studio: http://127.0.0.1:8765',flush=True)
    threading.Timer(1,lambda:webbrowser.open('http://127.0.0.1:8765')).start()
    server.serve_forever()
