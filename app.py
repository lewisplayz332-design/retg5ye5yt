# language: Python, file: app.py, runtime: Python 3.10+, target: Railway
import os, sys, re, ast, json, time, uuid, signal, shutil, threading
import subprocess, importlib.util
from dataclasses import dataclass
from flask import Flask, request, jsonify, render_template_string, redirect, url_for
import requests

app = Flask(__name__)
UPLOAD_FOLDER = 'uploads'
WORKER_DIR = 'workers'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(WORKER_DIR, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024

FILES = {}
LOGS = {}

def log_to_file(file_id, msg):
    if file_id not in LOGS:
        LOGS[file_id] = []
    ts = time.strftime("%H:%M:%S")
    LOGS[file_id].append(f"[{ts}] {msg}")
    if len(LOGS[file_id]) > 3000:
        LOGS[file_id].pop(0)

# ---------- dependency installer ----------
STDLIB = set(sys.builtin_module_names) | {
    "os","sys","time","json","random","re","math","subprocess","threading",
    "asyncio","uuid","datetime","hashlib","base64","inspect","shutil","socket",
    "traceback","logging","typing","collections","itertools","functools","io",
    "pathlib","urllib","ssl","queue","enum","contextlib","signal","platform",
    "struct","weakref","copy","heapq","bisect","decimal","fractions","statistics",
    "argparse","getpass","textwrap","difflib","unicodedata","string","csv",
    "sqlite3","zipfile","tarfile","gzip","pickle","shelve","http","email","html",
    "xml","abc","dataclasses","unittest","concurrent","multiprocessing","glob",
    "fnmatch","tempfile","zipimport","pkgutil","compileall","code","codeop","ast",
    "dis","symtable","keyword","token","tokenize","linecache","py_compile","pyclbr",
    "runpy","trace","tracemalloc","gc","types","array","numbers","cmath","operator",
    "secrets","hmac","codecs","stringprep","fcntl","pwd","grp","syslog","crypt",
    "termios","tty","pty","resource","select","selectors","socketserver","mmap",
    "ctypes","ftplib","poplib","imaplib","smtplib","wsgiref","xmlrpc","ipaddress",
    "mimetypes","binascii","quopri","uu","webbrowser","cgi","cgitb","warnings",
    "contextvars","zoneinfo","graphlib","tomllib",
}

PIP_ALIASES = {
    "PIL":"Pillow","cv2":"opencv-python","sklearn":"scikit-learn","yaml":"PyYAML",
    "bs4":"beautifulsoup4","Crypto":"pycryptodome","nacl":"PyNaCl",
    "skimage":"scikit-image","dateutil":"python-dateutil","dotenv":"python-dotenv",
    "telegram":"python-telegram-bot","socks":"PySocks","jwt":"PyJWT",
    "google":"google-api-python-client","firebase_admin":"firebase-admin",
    "discord":"discord.py","nextcord":"nextcord","pycord":"py-cord",
    "aiohttp":"aiohttp","websocket":"websocket-client","socketio":"python-socketio",
    "flask_cors":"flask-cors","psycopg2":"psycopg2-binary","magic":"python-magic",
    "decouple":"python-decouple","send2trash":"Send2Trash","email_validator":"email-validator",
    "reverse_geocoder":"reverse-geocoder","newsapi":"newsapi-python",
    "faker":"Faker","pillow":"Pillow",
}

SELFBOT_IMPORTS = {"discord", "selfcord", "nextcord", "pycord"}
SELFBOT_FORCE = ["curl_cffi", "discord.py-self"]
_install_lock = threading.Lock()

def _parse_python_imports(src):
    out = set()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                out.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name in ("__import__", "import_module"):
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    out.add(node.args[0].value.split(".")[0])
    return out

def _installed(mod):
    try:
        return importlib.util.find_spec(mod) is not None
    except Exception:
        return False

def _pip_name(mod):
    return PIP_ALIASES.get(mod, mod)

def install_python_deps(file_id, path):
    log = lambda m: log_to_file(file_id, m)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
    except Exception as e:
        log(f"❌ read fail: {e}"); return
    wanted = {m for m in _parse_python_imports(src) if m not in STDLIB}
    cache_path = os.path.join(os.path.dirname(path), ".deps.json")
    cache = {}
    if os.path.exists(cache_path):
        try: cache = json.load(open(cache_path))
        except Exception: cache = {}

    missing = []
    if wanted & SELFBOT_IMPORTS:
        for pkg in SELFBOT_FORCE:
            cache.pop(pkg, None)
            missing.append(pkg)
        log("🔧 selfbot stack: forcing latest curl_cffi + discord.py-self")

    for m in wanted:
        if m in SELFBOT_IMPORTS: continue
        if _installed(m): continue
        pkg = _pip_name(m)
        if cache.get(pkg) == "ok":
            log(f"↺ {pkg} cached"); continue
        missing.append(pkg)

    if not missing:
        log("✅ deps ready"); return

    with _install_lock:
        for pkg in missing:
            log(f"📦 pip install {pkg}")
            t0 = time.time()
            try:
                r = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--quiet",
                     "--no-input", "--disable-pip-version-check", "--no-cache-dir",
                     "--upgrade", pkg],
                    capture_output=True, text=True, timeout=300,
                )
            except subprocess.TimeoutExpired:
                log(f"❌ {pkg} timed out"); cache[pkg] = "timeout"; continue
            except Exception as e:
                log(f"❌ {pkg} error: {e}"); cache[pkg] = "error"; continue
            if r.returncode == 0:
                log(f"✅ {pkg} ({time.time()-t0:.1f}s)"); cache[pkg] = "ok"
            else:
                log(f"❌ {pkg}: {r.stderr.strip()[:200]}"); cache[pkg] = "fail"
    try: json.dump(cache, open(cache_path, "w"))
    except Exception: pass

def _run_cmd(cmd, cwd, file_id, timeout=600):
    log = lambda m: log_to_file(file_id, m)
    log(" ".join(cmd))
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            log(f"✅ {cmd[0]} ok"); return True
        log(f"❌ {cmd[0]}: {r.stderr.strip()[:200]}"); return False
    except subprocess.TimeoutExpired:
        log(f"❌ {cmd[0]} timed out"); return False
    except FileNotFoundError:
        log(f"❌ {cmd[0]} not in image"); return False
    except Exception as e:
        log(f"❌ {cmd[0]}: {e}"); return False

def dispatch_deps(file_id, meta):
    folder = meta["folder"]; path = meta["path"]; name = meta["original_name"].lower()
    try:
        if name.endswith(".py"):
            install_python_deps(file_id, path)
        elif name.endswith((".js", ".mjs")):
            if os.path.exists(os.path.join(folder, "package.json")) and not os.path.isdir(os.path.join(folder, "node_modules")):
                _run_cmd(["npm", "install", "--no-audit", "--no-fund"], folder, file_id)
        elif name.endswith(".rb"):
            if os.path.exists(os.path.join(folder, "Gemfile")):
                _run_cmd(["bundle", "install", "--quiet"], folder, file_id)
        elif name.endswith(".php"):
            if os.path.exists(os.path.join(folder, "composer.json")) and not os.path.isdir(os.path.join(folder, "vendor")):
                _run_cmd(["composer", "install", "--no-interaction", "--no-progress"], folder, file_id)
        elif name.endswith(".go"):
            if os.path.exists(os.path.join(folder, "go.mod")):
                _run_cmd(["go", "mod", "download"], folder, file_id)
        elif name.endswith(".jar"):
            if os.path.exists(os.path.join(folder, "pom.xml")):
                _run_cmd(["mvn", "-q", "-DskipTests", "dependency:copy-dependencies"], folder, file_id)
    except Exception as e:
        log_to_file(file_id, f"❌ deps dispatch: {e}")

# ---------- launcher ----------
LAUNCH = {
    ".py":  [sys.executable, "-u"],
    ".sh":  ["bash"],
    ".js":  ["node"],
    ".mjs": ["node"],
    ".rb":  ["ruby"],
    ".php": ["php"],
    ".pl":  ["perl"],
    ".lua": ["lua"],
    ".jar": ["java", "-jar"],
}
ALLOWED_SHEBANG = {"python", "python3", "bash", "sh", "node", "ruby", "php", "perl", "lua"}
EXT_RE = re.compile(r"^[A-Za-z0-9._-]{1,16}$")

def _safe_ext(filename):
    ext = os.path.splitext(filename)[1].lower()
    return ext if EXT_RE.match(ext) else ""

def _shebang_interp(path):
    try:
        with open(path, "rb") as f:
            first = f.readline(256).decode("utf-8", "replace").strip()
    except Exception:
        return None
    if not first.startswith("#!"): return None
    parts = first[2:].strip().split()
    if not parts: return None
    interp = os.path.basename(parts[0])
    if interp == "env" and len(parts) > 1:
        interp = os.path.basename(parts[1])
    return interp if interp in ALLOWED_SHEBANG else None

def build_command(path, original_name):
    ext = _safe_ext(original_name)
    if ext in LAUNCH:
        return LAUNCH[ext] + [os.path.basename(path)]
    interp = _shebang_interp(path)
    if interp:
        return [interp, os.path.basename(path)]
    return None

# ---------- Discord liveness ----------
class DiscordLiveness:
    def __init__(self, file_id, token, headers, wman, interval=60, threshold=3):
        self.file_id = file_id
        self.token = token
        self.headers = headers
        self.wman = wman
        self.interval = interval
        self.threshold = threshold
        self._stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        fails = 0
        while not self._stop.wait(self.interval):
            w = self.wman.workers.get(self.file_id)
            if not w or w.proc.poll() is not None:
                return
            try:
                r = requests.get(
                    "https://discord.com/api/v10/users/@me",
                    headers={**self.headers, "Authorization": self.token},
                    timeout=15,
                )
                if r.status_code == 200:
                    fails = 0
                elif r.status_code in (401, 403):
                    log_to_file(self.file_id, f"❌ REST {r.status_code}: token burned, stop")
                    w.state = "failed"
                    self.wman.stop(self.file_id, force=True)
                    return
                else:
                    fails += 1
            except Exception:
                fails += 1
            if fails >= self.threshold:
                log_to_file(self.file_id, f"⚠️ REST probe failed {fails}x, killing zombie")
                self.wman.stop(self.file_id, force=True)
                return

    def stop(self):
        self._stop.set()

# ---------- worker manager ----------
CLOSE_RE = re.compile(r"close code (\d+)")
AUTH_FAIL_RE = re.compile(r"4004|4003|Authentication failed", re.IGNORECASE)

@dataclass
class Worker:
    file_id: str
    proc: subprocess.Popen
    started_at: float
    restarts: int = 0
    state: str = "running"
    log_path: str = ""
    last_beat: float = 0.0
    liveness: object = None

class WorkerManager:
    def __init__(self, upload_root, max_restarts=3, beat_timeout=20.0):
        self.upload_root = upload_root
        self.max_restarts = max_restarts
        self.beat_timeout = beat_timeout
        self.workers = {}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        threading.Thread(target=self._watch, daemon=True).start()

    def _shim(self):
        return os.path.join(os.path.dirname(__file__), "runner.py")

    def _spawn(self, file_id, meta, restarts=0):
        cmd = meta.get("command")
        if not cmd: return None
        beat = os.path.join(WORKER_DIR, f"{file_id}.beat")
        log = os.path.join(WORKER_DIR, f"{file_id}.log")
        for p in (beat, log):
            try: os.remove(p)
            except FileNotFoundError: pass
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [sys.executable, "-u", self._shim(),
             "--file", meta["path"], "--cwd", meta["folder"],
             "--beat", beat, "--log", log, "--"] + cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace",
            bufsize=1, env=env, start_new_session=True,
        )
        w = Worker(file_id=file_id, proc=proc, started_at=time.time(),
                   restarts=restarts, log_path=log, last_beat=time.time())
        self.workers[file_id] = w
        threading.Thread(target=self._pump, args=(w,), daemon=True).start()
        return w

    def start(self, file_id, meta):
        with self.lock:
            if file_id in self.workers and self.workers[file_id].state == "running":
                return False, "already running"
            dispatch_deps(file_id, meta)
            w = self._spawn(file_id, meta)
            if not w:
                return False, "not executable"
            token = meta.get("discord_token")
            ident = meta.get("discord_identity")
            if token and ident:
                w.liveness = DiscordLiveness(file_id, token, ident, self)
                log_to_file(file_id, "🔍 Discord REST liveness probe started (60s/3-strike)")
            return True, f"started pid {w.proc.pid}"

    def _pump(self, w):
        for line in w.proc.stdout:
            if line.startswith("\x1e"):
                parts = line.split("\x1e", 2)
                if len(parts) == 3:
                    _, kind, payload = parts
                    if kind == "log":
                        log_to_file(w.file_id, payload.rstrip("\n"))
                        self._scan_line(w, payload)
                    elif kind == "beat":
                        w.last_beat = time.time()
            else:
                log_to_file(w.file_id, line.rstrip("\n"))
                self._scan_line(w, line)

    def _scan_line(self, w, line):
        if AUTH_FAIL_RE.search(line):
            log_to_file(w.file_id, "❌ auth fail — marking failed, no restart")
            w.state = "failed"
            self.stop(w.file_id, force=True)
            return
        m = CLOSE_RE.search(line)
        if m:
            code = int(m.group(1))
            if code == 1001:
                log_to_file(w.file_id, "↻ 1001 proxy restart, reconnect expected")
            elif code in (4003, 4004):
                log_to_file(w.file_id, f"❌ close {code} — marking failed, no restart")
                w.state = "failed"
                self.stop(w.file_id, force=True)

    def stop(self, file_id, force=False):
        with self.lock:
            w = self.workers.get(file_id)
            if not w: return False
            if w.liveness:
                w.liveness.stop()
            if w.proc.poll() is None:
                try: os.killpg(os.getpgid(w.proc.pid), signal.SIGTERM)
                except ProcessLookupError: pass
                if force:
                    try: os.killpg(os.getpgid(w.proc.pid), signal.SIGKILL)
                    except ProcessLookupError: pass
            if w.state == "running":
                w.state = "stopped"
            return True

    def _watch(self):
        while not self._stop.is_set():
            time.sleep(2.0)
            now = time.time()
            with self.lock:
                for fid, w in list(self.workers.items()):
                    if w.state == "failed": continue
                    if w.proc.poll() is not None:
                        code = w.proc.returncode
                        if w.state == "running":
                            if code == 0:
                                w.state = "exited"
                            elif w.restarts < self.max_restarts:
                                w.restarts += 1
                                log_to_file(fid, f"⚠️ died (code {code}); restart {w.restarts}/{self.max_restarts}")
                                self._restart_locked(fid, w)
                            else:
                                w.state = "failed"
                                log_to_file(fid, f"❌ failed after {self.max_restarts} restarts")
                    elif now - w.last_beat > self.beat_timeout:
                        log_to_file(fid, f"⚠️ heartbeat lost {now-w.last_beat:.0f}s; killing")
                        try: os.killpg(os.getpgid(w.proc.pid), signal.SIGKILL)
                        except ProcessLookupError: pass

    def _restart_locked(self, fid, w):
        meta = FILES.get(fid)
        if not meta: return
        try: self.stop(fid, force=True)
        except Exception: pass
        self.workers.pop(fid, None)
        self._spawn(fid, meta, restarts=w.restarts)

    def status(self, file_id):
        w = self.workers.get(file_id)
        if not w: return {"state": "absent"}
        return {"state": w.state, "pid": w.proc.pid, "restarts": w.restarts,
                "alive": w.proc.poll() is None,
                "age": round(time.time() - w.started_at, 1)}

WMAN = WorkerManager(UPLOAD_FOLDER)

# ---------- rehydrate on boot (Railway redeploy survival) ----------
def rehydrate_files(retries=5):
    for _ in range(retries):
        try:
            if os.path.isdir(UPLOAD_FOLDER) and os.listdir(UPLOAD_FOLDER):
                break
        except Exception:
            pass
        time.sleep(1)
    if not os.path.isdir(UPLOAD_FOLDER):
        return
    for entry in os.listdir(UPLOAD_FOLDER):
        folder = os.path.join(UPLOAD_FOLDER, entry)
        if not os.path.isdir(folder): continue
        file_id = entry
        files_in = [f for f in os.listdir(folder)
                    if os.path.isfile(os.path.join(folder, f))
                    and not f.startswith(".")]
        if not files_in: continue
        name = files_in[0]
        path = os.path.join(folder, name)
        cmd = build_command(path, name)
        FILES[file_id] = {
            "original_name": name,
            "size": os.path.getsize(path),
            "path": path,
            "folder": folder,
            "executable": cmd is not None,
            "command": cmd,
        }
        if file_id not in LOGS:
            LOGS[file_id] = []

rehydrate_files()

# ---------- routes ----------
def load_html():
    try:
        with open("index.html", "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return "<h1>index.html missing</h1>"

@app.route('/')
def index():
    file_list = []
    for fid, meta in FILES.items():
        st = WMAN.status(fid)
        file_list.append({
            "id": fid, "name": meta["original_name"],
            "size": meta["size"],
            "running": st.get("state") == "running",
            "state": st.get("state", "absent"),
            "executable": meta.get("executable", False),
        })
    return render_template_string(load_html(), files=file_list)

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return "No file part", 400
    file = request.files['file']
    if file.filename == '':
        return "No selected file", 400
    file_id = str(uuid.uuid4())
    folder = os.path.join(app.config['UPLOAD_FOLDER'], file_id)
    os.makedirs(folder, exist_ok=True)
    safe_name = os.path.basename(file.filename) or "upload"
    save_path = os.path.join(folder, safe_name)
    file.save(save_path)
    cmd = build_command(save_path, safe_name)
    FILES[file_id] = {
        "original_name": safe_name,
        "size": os.path.getsize(save_path),
        "path": save_path,
        "folder": folder,
        "executable": cmd is not None,
        "command": cmd,
    }
    LOGS[file_id] = []
    return redirect(url_for('index'))

@app.route('/run/<file_id>')
def run_file(file_id):
    if file_id not in FILES: return "Not found", 404
    ok, msg = WMAN.start(file_id, FILES[file_id])
    log_to_file(file_id, msg)
    return redirect(url_for('index'))

@app.route('/stop/<file_id>')
def stop_file(file_id):
    WMAN.stop(file_id, force=True)
    log_to_file(file_id, "⛔ stopped")
    return redirect(url_for('index'))

@app.route('/delete/<file_id>')
def delete_file(file_id):
    WMAN.stop(file_id, force=True)
    meta = FILES.pop(file_id, None)
    LOGS.pop(file_id, None)
    if meta:
        try: shutil.rmtree(meta["folder"])
        except Exception: pass
    return redirect(url_for('index'))

@app.route('/logs/<file_id>')
def get_logs(file_id):
    st = WMAN.status(file_id)
    return jsonify({"logs": LOGS.get(file_id, []),
                    "running": st.get("state") == "running",
                    "state": st.get("state")})

@app.route('/status/<file_id>')
def status(file_id):
    return jsonify(WMAN.status(file_id))

@app.route('/stdin/<file_id>', methods=['POST'])
def send_stdin(file_id):
    w = WMAN.workers.get(file_id)
    if not w or w.proc.poll() is not None:
        return jsonify({"error": "Process not running"}), 400
    data = request.json or {}
    text = data.get("text", "")
    try:
        w.proc.stdin.write(text + "\n")
        w.proc.stdin.flush()
        log_to_file(file_id, f"⌨️ > {text}")
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port, threaded=True)