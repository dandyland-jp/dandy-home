#!/usr/bin/env python3
"""DANDY HOME 公開サイトの自動チェック（標準ライブラリのみ）

使い方:
  python3 _tools/checks/site_check.py static [--base origin/main]
      リポジトリ内のHTMLを調べる。--base を付けると、そのコミットと比べて
      「GA4・フォーム送信先・電話・LINE・canonical・index設定」が消えていないかも調べる（Pull Request用）。
  python3 _tools/checks/site_check.py layout [ページのパス ...]
      ローカルでサイトを配信し、ヘッドレスChromeで 320 / 390 / 1440px の横はみ出し・画像の読み込み失敗・JSエラーを調べる。
      GA4・Formspree など外部への通信はすべて遮断する（計測を汚さない）。
  python3 _tools/checks/site_check.py smoke [--site https://dandyland.co.jp]
      本番サイトを調べる。リポジトリのHTMLにある重要な要素（GA4・フォーム・電話・LINE・canonical）が
      本番にも出ているか、HTTP 200 か、画像・CSS・JS・フォントが読み込めるかを確認する（公開後・毎日）。

結果は標準出力に日本語で表示し、問題があれば終了コード 1 を返す。--json 出力先 を付けると結果をJSONでも保存する。
"""
import base64, http.server, json, os, re, socket, struct, subprocess, sys, tempfile, threading, time
import urllib.parse, urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
SITE = 'https://dandyland.co.jp'

# 守るべき固定値（変更されたら失敗にする）
GA_ID = 'G-KM2DSV4JS6'
FORM_ENDPOINT = 'https://formspree.io/f/xaenobnw'
TEL = 'tel:0428163369'
LINE = 'https://lin.ee/wMZ3Qpj'
# 変更してはいけないファイル（変更が必要なときはオーナーの承認を得て、このチェックを手動で外す）
PROTECTED_FILES = ['CNAME', 'js/main.js', 'robots.txt']
# 根拠のない断定・誇大表現（新しく追加されたら失敗にする）
BANNED = [r'最安', r'日本一', r'業界No\.?1', r'絶対に', r'必ず(直|治|防げ)', r'新築同等', r'耐震(性|性能)?が?\d+(\.\d+)?倍', r'強度が?\d+%']


def run(cmd, check=True):
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f'{" ".join(cmd)}: {r.stderr.strip()}')
    return r.stdout


def public_pages(ref=None):
    """公開されるHTML（_ で始まるフォルダ・recruit/ は対象外。recruit は未公開のため）"""
    out = run(['git', 'ls-files', '*.html'] if ref is None else ['git', 'ls-tree', '-r', '--name-only', ref])
    files = [f for f in out.split('\n') if f.endswith('.html')]
    return sorted(f for f in files if not f.startswith('_') and not f.startswith('recruit/') and '/_' not in f)


def read(path, ref=None):
    if ref is None:
        with open(os.path.join(ROOT, path), encoding='utf-8') as fh:
            return fh.read()
    r = subprocess.run(['git', 'show', f'{ref}:{path}'], cwd=ROOT, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def url_of(path):
    p = '/' + path
    return SITE + (p[:-len('index.html')] if p.endswith('index.html') else p)


def features(html):
    """ページの重要な要素を取り出す（比較用）"""
    canon = re.search(r'<link rel="canonical" href="([^"]+)"', html)
    robots = re.search(r'<meta name="robots" content="([^"]+)"', html)
    return {
        'ga4': f"gtag('config', '{GA_ID}')" in html,
        'form': FORM_ENDPOINT in html,
        'tel': f'href="{TEL}"' in html,
        'line': f'href="{LINE}"' in html,
        'canonical': canon.group(1) if canon else None,
        'noindex': bool(robots and 'noindex' in robots.group(1)),
        'title': bool(re.search(r'<title>[^<]+</title>', html)),
        'description': bool(re.search(r'<meta name="description" content="[^"]+"', html)),
    }


LABEL = {'ga4': 'GA4計測タグ', 'form': 'フォーム送信先（Formspree）', 'tel': '電話リンク', 'line': 'LINEリンク',
         'title': 'title', 'description': 'meta description'}


class Result:
    def __init__(self):
        self.errors, self.warnings, self.info = [], [], []

    def err(self, m): self.errors.append(m); print('NG  ' + m, flush=True)
    def warn(self, m): self.warnings.append(m); print('注意 ' + m, flush=True)
    def ok(self, m): self.info.append(m); print('OK  ' + m, flush=True)

    def finish(self, path=None):
        print(f'\n結果: 問題 {len(self.errors)}件 / 注意 {len(self.warnings)}件')
        if path:
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump({'errors': self.errors, 'warnings': self.warnings, 'info': self.info}, fh, ensure_ascii=False, indent=2)
        sys.exit(1 if self.errors else 0)


# ------------------------------------------------------------------ static
def refs_in(html):
    """ページ内の自サイトへの参照（リンク・画像・CSS・JS）"""
    html = re.sub(r'<!--.*?-->', '', html, flags=re.S)
    html = re.sub(r'<script type="application/ld\+json">.*?</script>', '', html, flags=re.S)
    found = set(re.findall(r'(?:href|src)="(/[^"#?]*)', html))
    for srcset in re.findall(r'(?:srcset|imagesrcset)="([^"]+)"', html):
        for part in srcset.split(','):
            u = part.strip().split(' ')[0]
            if u.startswith('/'):
                found.add(u.split('?')[0])
    found |= set(re.findall(r"url\('(/[^')?]+)", html))
    return found


def exists(ref_path):
    p = os.path.join(ROOT, urllib.parse.unquote(ref_path).lstrip('/'))
    if ref_path.endswith('/'):
        p = os.path.join(p, 'index.html')
    return os.path.exists(p)


def static(base=None, out=None):
    R = Result()
    pages = public_pages()
    for path in pages:
        html = read(path)
        f = features(html)
        url = url_of(path)
        if f['canonical'] != url:
            R.err(f'{path}: canonical が自分自身のURLではありません（{f["canonical"]}）')
        for k in ('title', 'description'):
            if not f[k]:
                R.err(f'{path}: {LABEL[k]} がありません')
        for j in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
            try:
                json.loads(j)
            except ValueError as e:
                R.err(f'{path}: 構造化データ（JSON-LD）の書式エラー {e}')
        for r in sorted(refs_in(html)):
            if r.startswith('/recruit'):
                R.err(f'{path}: 未公開の採用ページへのリンクがあります {r}')
            elif not exists(r):
                R.err(f'{path}: リンク先・ファイルがありません {r}')
        ids = re.findall(r'\sid="([^"]+)"', html)
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            R.err(f'{path}: id が重複しています {dup[:5]}')
        if GA_ID not in html:
            R.warn(f'{path}: GA4タグがありません')
        if 'formspree.io/f/' in html and FORM_ENDPOINT not in html:
            R.err(f'{path}: フォーム送信先が変わっています')
    # サイトマップ
    sm = read('sitemap.xml')
    locs = re.findall(r'<loc>([^<]+)</loc>', sm)
    for loc in locs:
        path = loc.replace(SITE + '/', '')
        path = (path + 'index.html') if (path == '' or path.endswith('/')) else path
        if path not in pages:
            R.err(f'sitemap.xml: 存在しない・非公開のページ {loc}')
    for path in pages:
        f = features(read(path))
        if not f['noindex'] and f['canonical'] not in locs and not path.startswith('privacy-policy'):
            R.warn(f'{path}: sitemap.xml に入っていません')
    # 変更前（--base）との比較
    if base:
        changed = run(['git', 'diff', '--name-only', f'{base}...HEAD']).split()
        for p in PROTECTED_FILES:
            if p in changed:
                R.err(f'{p} が変更されています（保護対象。オーナーの承認が必要）')
        if any(c.startswith('recruit/') for c in changed):
            R.err('recruit/（未公開の採用ページ）が変更されています')
        for path in public_pages(base):
            old = read(path, base)
            if path not in pages:
                R.err(f'{path}: ページが削除されています')
                continue
            new = read(path)
            fo, fn = features(old), features(new)
            for k in ('ga4', 'form', 'tel', 'line'):
                if fo[k] and not fn[k]:
                    R.err(f'{path}: {LABEL[k]} がなくなっています')
            if fo['canonical'] != fn['canonical']:
                R.err(f'{path}: canonical が変わっています {fo["canonical"]} → {fn["canonical"]}')
            if not fo['noindex'] and fn['noindex']:
                R.err(f'{path}: noindex になっています')
        diff = run(['git', 'diff', f'{base}...HEAD', '--', '*.html', '*.css'], check=False)
        added = '\n'.join(l[1:] for l in diff.split('\n') if l.startswith('+') and not l.startswith('+++'))
        for pat in BANNED:
            m = re.search(pat, added)
            if m:
                R.err(f'根拠のない断定・誇大表現が追加されています：「{m.group(0)}」')
    if not R.errors:
        R.ok(f'公開ページ {len(pages)}件・サイトマップ {len(locs)}件を確認しました')
    R.finish(out)


# ------------------------------------------------------------------ Chrome（DevTools Protocol・標準ライブラリのみ）
CHROME = os.environ.get('CHROME') or next((c for c in [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium', '/usr/bin/chromium-browser'] if os.path.exists(c)), None)


class WS:
    def __init__(self, url):
        hp, path = url[len('ws://'):].split('/', 1)
        h, p = hp.split(':')
        self.sock = socket.create_connection((h, int(p)))
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(f'GET /{path} HTTP/1.1\r\nHost: {hp}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                          f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n'.encode())
        buf = b''
        while b'\r\n\r\n' not in buf:
            buf += self.sock.recv(1)
        self.buf = b''

    def send(self, txt):
        d = txt.encode(); n = len(d); mask = os.urandom(4); hdr = bytearray([0x81])
        if n < 126: hdr.append(0x80 | n)
        elif n < 65536: hdr.append(0x80 | 126); hdr += struct.pack('>H', n)
        else: hdr.append(0x80 | 127); hdr += struct.pack('>Q', n)
        self.sock.sendall(bytes(hdr) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(d)))

    def _frame(self):
        while True:
            b = self.buf
            if len(b) >= 2:
                n = b[1] & 0x7f; off = 2
                if n == 126: n, off = (struct.unpack('>H', b[2:4])[0], 4) if len(b) >= 4 else (None, 0)
                elif n == 127: n, off = (struct.unpack('>Q', b[2:10])[0], 10) if len(b) >= 10 else (None, 0)
                if n is not None and len(b) >= off + n:
                    self.buf = b[off + n:]
                    return b[0], b[off:off + n]
            c = self.sock.recv(1 << 20)
            if not c: raise ConnectionError('closed')
            self.buf += c

    def recv(self):
        out = b''
        while True:
            b0, data = self._frame()
            if b0 & 0x0f == 8: raise ConnectionError('closed')
            if b0 & 0x0f in (9, 10): continue
            out += data
            if b0 & 0x80: return out.decode()


class Chrome:
    def __init__(self, port, rules):
        if not CHROME:
            raise RuntimeError('Google Chrome が見つかりません（環境変数 CHROME で指定できます）')
        self.dir = tempfile.mkdtemp(prefix='sitecheck')
        self.proc = subprocess.Popen([CHROME, '--headless=new', f'--remote-debugging-port={port}', f'--user-data-dir={self.dir}',
                                      '--no-first-run', '--disable-extensions', '--no-sandbox', f'--host-resolver-rules={rules}', 'about:blank'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            try:
                tabs = json.load(urllib.request.urlopen(f'http://127.0.0.1:{port}/json'))
                pg = [t for t in tabs if t['type'] == 'page']
                if pg: break
            except Exception:
                pass
            time.sleep(0.1)
        self.ws = WS(pg[0]['webSocketDebuggerUrl']); self.id = 0; self.handlers = []

    def send(self, method, **params):
        self.id += 1; self.ws.send(json.dumps({'id': self.id, 'method': method, 'params': params}))

    def call(self, method, **params):
        self.id += 1; mid = self.id
        self.ws.send(json.dumps({'id': mid, 'method': method, 'params': params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get('id') == mid:
                if 'error' in m: raise RuntimeError(f'{method}: {m["error"]}')
                return m.get('result', {})
            for h in self.handlers: h(m)

    def pump(self, secs):
        end = time.time() + secs; self.ws.sock.settimeout(0.05)
        try:
            while time.time() < end:
                try: m = json.loads(self.ws.recv())
                except (socket.timeout, BlockingIOError): continue
                for h in self.handlers: h(m)
        finally:
            self.ws.sock.settimeout(None)

    def js(self, expr):
        r = self.call('Runtime.evaluate', expression=expr, returnByValue=True, awaitPromise=True)
        return r['result'].get('value')

    def close(self):
        self.proc.terminate()
        try: self.proc.wait(5)
        except Exception: self.proc.kill()


CHECK_JS = """(()=>{const vw=document.documentElement.clientWidth;const bad=[];
for(const e of document.querySelectorAll('main *, header *, .fixed-cta *')){const cs=getComputedStyle(e);if(cs.display==='none'||cs.visibility==='hidden')continue;
if(e.closest('.works__track,.hw__scroller,[aria-hidden=true],.nav-overlay,#main-nav,dialog'))continue;
const r=e.getBoundingClientRect();if(r.width===0)continue;if(r.right>vw+1||r.left<-1)bad.push((e.className||e.tagName)+'');}
const imgs=[...document.querySelectorAll('main img')].filter(i=>!i.closest('.works__track,.hw__scroller,dialog')&&i.getAttribute('src')&&!(i.complete&&i.naturalWidth>0)).map(i=>i.getAttribute('src'));
return {over:document.documentElement.scrollWidth-vw,bad:bad.slice(0,3),broken:imgs.slice(0,5)}})()"""
SCROLL_JS = "(async()=>{for(let y=0;y<document.body.scrollHeight;y+=400){scrollTo(0,y);await new Promise(r=>setTimeout(r,120))}scrollTo(0,0);return 1})()"


def layout(paths, out=None):
    R = Result()
    if not paths:
        paths = ['/' + p[:-len('index.html')] for p in public_pages()]
    # ローカル配信（本番と同じドメイン名で開くため、Chrome側で dandyland.co.jp を 127.0.0.1 に向ける）
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=ROOT, **k)
    http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    srv.handle_error = lambda *a: None  # 読み込み途中でChromeが接続を切ったときの表示を抑える
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    blocked = []
    errors = []

    def on(m):
        if m.get('method') == 'Fetch.requestPaused':
            p = m['params']; u = p['request']['url']; host = urllib.parse.urlparse(u).hostname or ''
            if host in ('127.0.0.1', 'localhost'):
                c.send('Fetch.continueRequest', requestId=p['requestId'])
            else:  # GA4・Formspree・LINE などの外部通信は送らない
                blocked.append(host); c.send('Fetch.failRequest', requestId=p['requestId'], errorReason='BlockedByClient')
        elif m.get('method') == 'Runtime.exceptionThrown':
            errors.append(m['params']['exceptionDetails'].get('exception', {}).get('description', '')[:160])

    c = Chrome(9555, 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1')
    c.handlers.append(on)
    try:
        c.call('Fetch.enable', patterns=[{'urlPattern': '*', 'requestStage': 'Request'}])
        c.call('Runtime.enable'); c.call('Page.enable')
        for path in paths:
            for w, h in ((320, 640), (390, 844), (1440, 900)):
                errors.clear()
                c.call('Emulation.setDeviceMetricsOverride', width=w, height=h, deviceScaleFactor=1, mobile=w < 768)
                c.call('Page.navigate', url=f'http://127.0.0.1:{port}{path}')
                c.pump(2.5); c.js(SCROLL_JS); c.pump(1.5)
                r = c.js(CHECK_JS) or {}
                tag = f'{path} {w}px'
                if r.get('over', 0) > 0 or r.get('bad'):
                    R.err(f'{tag}: 横にはみ出しています（{r.get("over")}px {r.get("bad")}）')
                if r.get('broken'):
                    R.err(f'{tag}: 画像が読み込めません {r["broken"]}')
                if errors:
                    R.err(f'{tag}: JavaScriptエラー {errors[:2]}')
        if not R.errors:
            R.ok(f'{len(paths)}ページ × 3画面幅で、はみ出し・画像・JSエラーなし（外部への送信は遮断）')
    finally:
        c.close(); srv.shutdown()
    R.finish(out)


# ------------------------------------------------------------------ smoke（本番）
# 一時的な障害（5xx・タイムアウト・接続失敗）だけを再試行する。4xx（404など）は恒久的な不具合として再試行しない
RETRY_WAITS = [5, 15, 45]      # 1つのURLにつき最大3回まで再試行（待ち時間：秒）
RETRY_BUDGET = 20              # 1回のチェック全体での再試行の上限（超えたら再試行せず、そのまま失敗とする）
_retry = {'used': 0, 'recovered': []}
_sleep = time.sleep            # 検証用に差し替えられるようにしておく


def _fetch_once(url, timeout):
    req = urllib.request.Request(url, headers={'User-Agent': 'dandy-home-site-check/1.0', 'Cache-Control': 'no-cache'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b''
    except Exception as e:
        return 0, str(e).encode()


def fetch(url, timeout=30):
    st, body = _fetch_once(url, timeout)
    tries = [st]
    for wait in RETRY_WAITS:
        if not (st == 0 or st >= 500) or _retry['used'] >= RETRY_BUDGET:
            break
        _retry['used'] += 1
        _sleep(wait)
        st, body = _fetch_once(url, timeout)
        tries.append(st)
    if len(tries) > 1 and st == 200:
        _retry['recovered'].append(f'{url}（{"→".join(str(t) for t in tries)}）')
    return st, body


def smoke(site=SITE, out=None):
    R = Result()
    pages = public_pages()
    checked_assets = {}
    for path in pages:
        url = url_of(path).replace(SITE, site)
        st, body = fetch(url + ('?check=' + str(int(time.time())) if url.endswith('/') else ''))
        if st != 200:
            R.err(f'{url}: HTTP {st}')
            continue
        live = body.decode('utf-8', 'replace')
        want, got = features(read(path)), features(live)
        for k in ('ga4', 'form', 'tel', 'line', 'title', 'description'):
            if want[k] and not got[k]:
                R.err(f'{url}: 本番に {LABEL[k]} がありません')
        if got['canonical'] != want['canonical']:
            R.err(f'{url}: canonical が想定と違います（{got["canonical"]}）')
        if got['noindex'] and not want['noindex']:
            R.err(f'{url}: 本番が noindex になっています')
        for r in refs_in(live):
            if r.endswith('/') or r.startswith('/recruit') or r in checked_assets:
                continue
            st2, _ = fetch(site + r)
            checked_assets[r] = st2
            if st2 != 200:
                R.err(f'{url}: {r} が読み込めません（HTTP {st2}）')
    for p in ('/sitemap.xml', '/robots.txt'):
        st, _ = fetch(site + p)
        (R.ok if st == 200 else R.err)(f'{p}: HTTP {st}')
    for m in _retry['recovered']:
        R.warn(f'一時的なエラーから再試行で回復：{m}')
    if _retry['used'] >= RETRY_BUDGET:
        R.warn(f'再試行の上限（{RETRY_BUDGET}回）に達しました。広い範囲の障害の可能性があります')
    if not R.errors:
        R.ok(f'本番 {len(pages)}ページ・ファイル {len(checked_assets)}件：HTTP 200、GA4・フォーム・電話・LINE・canonical すべて正常')
    R.finish(out)


if __name__ == '__main__':
    args = sys.argv[1:]
    out = None
    if '--json' in args:
        i = args.index('--json'); out = args[i + 1]; del args[i:i + 2]
    mode = args[0] if args else 'static'
    if mode == 'static':
        static(args[args.index('--base') + 1] if '--base' in args else None, out)
    elif mode == 'layout':
        layout(args[1:], out)
    elif mode == 'smoke':
        smoke(args[args.index('--site') + 1] if '--site' in args else SITE, out)
    else:
        print(__doc__); sys.exit(2)
