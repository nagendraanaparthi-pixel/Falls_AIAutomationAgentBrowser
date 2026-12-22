"""
FallsAI health check: open link 1 (login) -> open link 2 (app) -> click the sidebar items in
order, with per-click API capture.

FLOW
  1. Open link 1 (URL1 from .env) and sign in      (skipped when a saved session is still valid)
  2. Open link 2 (URL2 from .env)
  3. Click the sidebar items listed in CLICKS (below), one after another
  Every click clears the browser's own request log (agent-browser 'network requests'), waits
  until the API calls settle, then checks them. Any non-2xx / network error / hung request is
  returned as a failed request (method, url, status_code, error = response body + request payload).

SESSION HANDLING
  - First run  : full login, session saved to .auth/
  - Later runs : saved session reused (login skipped); if it expired, logs in again
  - FORCE_LOGIN=1 (in .env) forces a full login every run

Used by:
  - CLI:  python fallsai_check.py
  - API:  FastAPI (api.py) -> run_check() -> JSON
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime



# ---------------------------------------------------------------------------
# Settings from the .env file (same folder as this script). Nothing private is hardcoded.
# ---------------------------------------------------------------------------
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))


def _get(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


class config:
    """Read-only settings namespace: config.URL1, config.APP_USERNAME, ..."""
    # --- Links and app login (from .env) ---------------------------------------
    URL1 = _get("FALLSAI_URL1")                 # link 1: login page
    URL2 = _get("FALLSAI_URL2")                 # link 2: app page with the sidebar
    APP_USERNAME = _get("FALLSAI_USERNAME")
    APP_PASSWORD = os.environ.get("FALLSAI_PASSWORD", "")   # not stripped: keep exactly as typed


    # --- Run options -------------------------------------------------------------
    HEADLESS = _get("HEADLESS", "false").lower() in ("1", "true", "yes")
    FORCE_LOGIN = _get("FORCE_LOGIN", "0") == "1"
    KEEP_BROWSER_ON_FAIL = _get("KEEP_BROWSER_ON_FAIL", "1") == "1"   # leave browser open when a run fails
    AUTH_DIR = _get("AUTH_DIR") or os.path.join(BASE_DIR, ".auth")

    # --- Timeouts (seconds) ------------------------------------------------------
    STEP_TIMEOUT = int(_get("STEP_TIMEOUT", "20"))          # wait for a selector to appear
    IDLE_TIMEOUT = int(_get("IDLE_TIMEOUT", "15"))          # wait for APIs after a click
    SETTLE_SECS = float(_get("SETTLE_SECS", "0.6"))         # quiet time = APIs finished
    MIN_WAIT = float(_get("MIN_WAIT", "0.4"))               # let the click fire its request
    NO_API_WAIT = float(_get("NO_API_WAIT", "2.0"))         # quiet time before "no API" is declared
    POLL_EVERY = float(_get("POLL_EVERY", "0.4"))
    CMD_TIMEOUT = int(_get("CMD_TIMEOUT", "60"))
    OPEN_WAIT_SECS = float(_get("OPEN_WAIT_SECS", "5"))
    LOGIN_WAIT_TIMEOUT = int(_get("LOGIN_WAIT_TIMEOUT", "60"))
    SIGNIN_TIMEOUT = int(_get("SIGNIN_TIMEOUT", "40"))
    APP_READY_TIMEOUT = int(_get("APP_READY_TIMEOUT", "60"))


_RUN_LOCK = threading.Lock()


def resolve_cli():
    if os.name == "nt":
        return (
            shutil.which("agent-browser.cmd")
            or shutil.which("agent-browser")
            or "agent-browser.cmd"
        )
    return shutil.which("agent-browser") or "agent-browser"


CLI = resolve_cli()

# ---------------------------------------------------------------------------
# Selectors and click plan. Change selectors / names HERE only.
# ---------------------------------------------------------------------------
SEL_SIDEBAR = "#app > aside"

# The 7 sidebar links to click, in order: children 3 to 9 of the sidebar (children 1-2 are not menu links).
SIDEBAR_CHILD_FIRST = 3
SIDEBAR_CHILD_LAST = 9
SEL_SIDEBAR_ITEM = "#app > aside > a:nth-child({n})"

# (step name shown in the response, selector, must this click trigger an API call?)
# The real menu name/href is added to the step name automatically at run time.
CLICKS = [
    (f"Sidebar item {i}", SEL_SIDEBAR_ITEM.format(n=n), True)
    for i, n in enumerate(range(SIDEBAR_CHILD_FIRST, SIDEBAR_CHILD_LAST + 1), start=1)
]


class StepError(RuntimeError):
    """A step could not be performed (selector missing, page error...)."""


# ---------------------------------------------------------------------------
# JavaScript helpers (run inside the page via `agent-browser eval`)
# ---------------------------------------------------------------------------

# Finds the first VISIBLE match of a selector, climbs to its clickable ancestor, scrolls it into
# view and tags it so the CLI can do a REAL mouse click:  agent-browser click [data-hc-target=yes]
TARGET_SEL = "[data-hc-target=yes]"
TAG_JS = r"""
(() => {
  var all = Array.prototype.slice.call(document.querySelectorAll(__SEL__));
  var vis = all.filter(function(e) {
    var r = e.getBoundingClientRect(), st = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
  });
  Array.prototype.forEach.call(document.querySelectorAll('[data-hc-target]'),
    function(e){ e.removeAttribute('data-hc-target'); });
  if (!all.length) { return JSON.stringify({status: 'NOT_FOUND', matches: 0, visible: 0}); }
  if (!vis.length) { return JSON.stringify({status: 'NOT_VISIBLE', matches: all.length, visible: 0}); }
  var t = (vis[0].closest && vis[0].closest('button,a,[role="button"]')) || vis[0];
  t.scrollIntoView({block: 'center', inline: 'center'});
  t.setAttribute('data-hc-target', 'yes');
  return JSON.stringify({status: 'TAGGED', matches: all.length, visible: vis.length});
})()
"""

# Fallback only: simulated mouse events on the tagged element (used if the real click fails).
JS_CLICK_TARGET = r"""
(() => {
  var t = document.querySelector('[data-hc-target=yes]');
  if (!t) { return 'NOT_FOUND'; }
  var o = {bubbles: true, cancelable: true, view: window};
  ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(n){
    t.dispatchEvent(n.indexOf('pointer') === 0 ? new PointerEvent(n, o) : new MouseEvent(n, o));
  });
  return 'CLICKED';
})()
"""

# Shown in the error when an element is missing: where the browser is and which sidebar links exist.
DOM_HINT_JS = r"""
(() => {
  function vis(e) { var r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }
  var links = Array.prototype.slice.call(document.querySelectorAll('#app > aside > a')).filter(vis)
    .slice(0, 12).map(function(e) {
      return (e.getAttribute('href') || '') + (e.classList.contains('active') ? ' (active)' : '');
    });
  return JSON.stringify({url: location.href, sidebar_links: links});
})()
"""

LOGIN_PAGE_JS = (
    r"(location.href.toLowerCase().indexOf('b2clogin') >= 0) || "
    r"(location.href.toLowerCase().indexOf('login.microsoftonline.com') >= 0) || "
    r"!!document.querySelector('input[type=password]')"
)
CLEAR_STORAGE_JS = (
    r"(function(){ try { localStorage.clear(); } catch(e) {} "
    r"try { sessionStorage.clear(); } catch(e) {} return 'CLEARED'; })()"
)
APP_READY_JS = (
    "!document.querySelector('input[type=password]') && "
    "!!document.querySelector(" + json.dumps(SEL_SIDEBAR) + ")"
)
PAGE_ERROR_JS = r"""
(() => {
  var url = ''; try { url = location.href || ''; } catch(e) {}
  var body = ''; try { body = (document.body && document.body.innerText) ? document.body.innerText : ''; } catch(e) {}
  var t = (document.title || '') + '\n' + body.slice(0, 600);
  var m = t.match(/(502 bad gateway|503 service[^\n]{0,30}unavailable|504 gateway[^\n]{0,20}time[- ]?out|500 internal server error|this site can.t be reached|err_[a-z_]+|application error)/i);
  if (url.indexOf('chrome-error://') === 0 && !m) { return 'Browser network error page'; }
  return m ? m[0] : '';
})()
"""


# ---------------------------------------------------------------------------
# agent-browser plumbing
# ---------------------------------------------------------------------------

def js_to_cmd_safe(js: str) -> str:
    """Hex-encode JS so quotes/newlines survive the Windows .cmd shell."""
    hx = js.encode("utf-8").hex()
    return (
        "(function(){var h='" + hx + "';var s='';"
        "for(var i=0;i<h.length;i+=2){"
        "s+=String.fromCharCode(parseInt(h.substring(i,i+2),16));"
        "}"
        "return (0,eval)(s);})()"
    )


def _kill_tree(proc):
    """Kill a subprocess AND its children (taskkill /T on Windows)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run(*args, check=True, quiet=True, timeout=None):
    cmd = [CLI, *args]
    shown = []
    for a in args:
        if len(a) > 120 and a.startswith("(function(){var h='"):
            shown.append("(hex-encoded-js)")
        else:
            shown.append(a)
    if args and args[0] == "fill" and len(shown) >= 3:  # never log credentials
        shown = shown[:2] + ["******"]
    if not quiet:
        print(">", CLI, " ".join(shown), flush=True)
    to = config.CMD_TIMEOUT if timeout is None else timeout
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=creationflags
    )
    try:
        so, se = proc.communicate(timeout=to)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)   # kill the whole tree, or Windows keeps waiting for the stuck child
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        raise RuntimeError(
            f"agent-browser timed out after {to}s on: {' '.join(shown[:4])}. "
            "Close stuck Chrome/agent-browser windows ('agent-browser close') and retry."
        )
    rc = proc.returncode
    out = ((so or "") + (se or "")).replace("\r\n", "\n").replace("\r", "\n").strip()
    if check and rc != 0:
        raise RuntimeError(f"Command failed ({rc}): {' '.join(shown[:3])}\n{out}")
    return out, rc


def run_eval(js: str):
    out, _ = run("eval", js_to_cmd_safe(js))
    lines = [l.strip() for l in out.splitlines() if l.strip() and not l.strip().startswith("✓")]
    for line in reversed(lines):
        if line.startswith("{") or line.startswith("[") or line.startswith('"'):
            return line
    return lines[-1] if lines else ""


def safe_json(raw, default):
    if not raw or str(raw).strip() in ("null", '""', "''"):
        return default
    text = str(raw).strip()
    if text.startswith('"') and text.endswith('"'):
        try:
            text = json.loads(text)
            if not isinstance(text, str):
                return text
        except Exception:
            pass
    try:
        parsed = json.loads(text)
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except Exception:
                pass
        return parsed
    except Exception:
        for opener, closer in (("{", "}"), ("[", "]")):
            i, j = text.find(opener), text.rfind(closer)
            if i >= 0 and j > i:
                try:
                    return json.loads(text[i : j + 1])
                except Exception:
                    pass
        return default


def eval_text(js: str) -> str:
    text = str(run_eval(js) or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            return json.loads(text)
        except Exception:
            return text.strip('"')
    return text


def eval_bool(js: str) -> bool:
    return str(run_eval(js)).strip().lower() in ("true", "1", '"true"')


def browser_open(open_url: str, headed: bool = True, label: str = "page", state_file: str = None):
    open_url = (open_url or "").strip()
    if not open_url:
        raise RuntimeError("browser_open: url is empty")
    print(f"Opening {label} [{'headed' if headed else 'headless'}]", flush=True)
    open_args = []
    if headed:
        open_args.append("--headed")
    if state_file:
        open_args.extend(["--state", state_file])
    open_args.extend(["open", open_url])
    cmd = [CLI, *open_args]
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0

    def _spawn():
        return subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True, creationflags=creationflags,
        )

    proc = _spawn()
    try:
        proc.wait(timeout=config.OPEN_WAIT_SECS)
        if proc.returncode not in (0, None):
            print("WARN: open failed; closing stale daemon and retrying...", flush=True)
            run("close", check=False, timeout=10)
            time.sleep(0.5)
            try:
                _spawn().wait(timeout=config.OPEN_WAIT_SECS)
            except subprocess.TimeoutExpired:
                pass  # still loading, normal on Windows
    except subprocess.TimeoutExpired:
        pass  # still loading, normal on Windows
    time.sleep(0.5)


def get_page_url() -> str:
    return eval_text("location.href")


def check_page_error() -> str:
    """Gateway / Chrome network error page text, or ''."""
    try:
        return eval_text(PAGE_ERROR_JS)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Login (snapshot refs) + session reuse
# ---------------------------------------------------------------------------

def take_snapshot():
    out, _ = run("snapshot", "-i", "--json", check=False, timeout=20)
    data = safe_json(out, {})
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    refs, tree = {}, ""
    if isinstance(data, dict):
        refs = data.get("refs") or {}
        tree = data.get("snapshot") or ""
    if refs:
        return refs, tree or out
    out2, _ = run("snapshot", check=False, timeout=20)
    tree = out2 or out
    return parse_refs_from_text(tree), tree


def parse_refs_from_text(text):
    refs = {}
    text = text or ""
    for m in re.finditer(
        r'(textbox|button|link|searchbox|combobox|checkbox)\s+"([^"]*)"\s*\[[^\]]*?\bref=(e\d+)\]',
        text, re.IGNORECASE,
    ):
        refs[m.group(3)] = {"role": m.group(1).lower(), "name": m.group(2)}
    for m in re.finditer(r'@(e\d+)\s*\[([^\]]+)\]\s*"([^"]*)"', text, re.IGNORECASE):
        refs.setdefault(m.group(1), {"role": m.group(2).lower().split()[0], "name": m.group(3)})
    return refs


def find_ref(refs, tree, label, roles=None):
    roles = {r.lower() for r in roles} if roles else None
    label_l = label.lower().strip()

    def role_ok(meta):
        return not roles or (meta.get("role") or "").lower() in roles

    for ref, meta in refs.items():
        if role_ok(meta) and (meta.get("name") or "").strip().lower() == label_l:
            return ref
    role_alt = "|".join(re.escape(r) for r in roles) if roles else r"textbox|button|link|searchbox|combobox"
    m = re.search(rf'(?:{role_alt})\s+"{re.escape(label)}"[^\n]*?\bref=(e\d+)', tree or "", re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(rf'@(e\d+)\s*\[(?:{role_alt})[^\]]*\]\s*"{re.escape(label)}"', tree or "", re.IGNORECASE)
    if m:
        return m.group(1)
    for ref, meta in refs.items():
        if not role_ok(meta):
            continue
        name = (meta.get("name") or "").strip().lower()
        if label_l == "password" and name != "password":
            continue
        if label_l in name:
            return ref
    return None


def _first_ref(refs, tree, labels, roles):
    for label in labels:
        ref = find_ref(refs, tree, label, roles=roles)
        if ref:
            return ref
    return None


def wait_for_login_form():
    print(f"Waiting for login form (up to {config.LOGIN_WAIT_TIMEOUT}s)...", flush=True)
    deadline = time.time() + config.LOGIN_WAIT_TIMEOUT
    last_err = ""
    while time.time() < deadline:
        try:
            err = check_page_error()
            if err:
                raise StepError(f"Frontend unavailable on login page: {err}")
            refs, tree = take_snapshot()
            user_ref = _first_ref(refs, tree, ("Username", "Email", "Email address", "User name"),
                                  ("textbox", "searchbox"))
            pass_ref = find_ref(refs, tree, "Password", roles=("textbox", "searchbox"))
            btn_ref = _first_ref(refs, tree, ("Sign in", "Sign In", "Log in", "Login", "Submit", "Continue"),
                                 ("button", "link"))
            if user_ref and pass_ref and btn_ref:
                return user_ref, pass_ref, btn_ref
        except StepError:
            raise
        except Exception as e:
            last_err = str(e)
        time.sleep(0.8)
    raise StepError(
        f"Login form (Username/Password/Sign in) not found within {config.LOGIN_WAIT_TIMEOUT}s. {last_err}"
    )


def session_path(username: str, app_url: str) -> str:
    host = re.sub(r"^https?://", "", (app_url or "")).split("/")[0].lower()
    key = hashlib.sha1(f"{username}|{host}".encode("utf-8")).hexdigest()[:12]
    return os.path.join(config.AUTH_DIR, f"session_{key}.json")


def save_session(state_file: str):
    os.makedirs(config.AUTH_DIR, exist_ok=True)
    _, rc = run("state", "save", state_file, check=False)
    print("Session saved" if rc == 0 else "WARN: could not save session", flush=True)


def invalidate_session(state_file: str):
    try:
        if os.path.isfile(state_file):
            os.remove(state_file)
    except Exception:
        pass


def wait_for_app_ready(app_url: str) -> str:
    """After opening link 2: 'app' (sidebar present), 'login' (form) or 'unknown'."""
    deadline = time.time() + config.APP_READY_TIMEOUT
    while time.time() < deadline:
        try:
            if eval_bool(APP_READY_JS):
                return "app"
            err = check_page_error()
            if err:
                raise StepError(f"Frontend unavailable: {err}")
            if eval_bool(LOGIN_PAGE_JS):
                return "login"
        except StepError:
            raise
        except Exception as e:
            print(f"  ...app-ready retry: {e}", flush=True)
        time.sleep(config.POLL_EVERY)
    return "unknown"


SIGNIN_ERROR_JS = (
    "(() => { var m = (document.body ? document.body.innerText : '').match("
    "/(incorrect|invalid|wrong|does not match|couldn.t find|account is locked|too many)"
    "[^\\n]{0,80}/i); return m ? m[0] : ''; })()"
)


def _on_auth_page(url: str) -> bool:
    u = (url or "").lower()
    return any(x in u for x in ("b2clogin", "login.microsoftonline.com", "signin-oidc", "about:blank"))


def wait_for_signin_complete(app_url: str):
    """After clicking Sign in, wait until the browser is back on the app (no password form).

    Opening link 2 too early can cancel the sign-in redirect, so wait here first.
    """
    app_host = re.sub(r"^https?://", "", app_url).split("/")[0].lower()
    deadline = time.time() + config.SIGNIN_TIMEOUT
    good_polls, last_url = 0, ""
    while time.time() < deadline:
        try:
            last_url = get_page_url()
            if (
                app_host in last_url.lower()
                and not _on_auth_page(last_url)
                and not eval_bool("!!document.querySelector('input[type=password]')")
                and eval_text("document.readyState") == "complete"
            ):
                good_polls += 1
                if good_polls >= 2:  # stable on the app for ~1s
                    print("Sign-in finished", flush=True)
                    return
            else:
                good_polls = 0
                err = eval_text(SIGNIN_ERROR_JS)
                if err:
                    raise StepError(f"Sign-in rejected by login page: {err}")
        except StepError:
            raise
        except Exception as e:
            print(f"  ...sign-in wait retry: {e}", flush=True)
            good_polls = 0
        time.sleep(0.5)
    raise StepError(
        f"Sign-in did not finish within {config.SIGNIN_TIMEOUT}s (check username/password). "
        f"Last URL: {last_url or '(unknown)'}"
    )


# Microsoft SSO page (login.microsoftonline.com). Edit here if your tenant's page differs.
MS_EMAIL_INPUT = 'input[name="loginfmt"]'
MS_PASSWORD_INPUT = 'input[name="passwd"]'
MS_NEXT_BUTTON = "#idSIButton9"          # "Next" on the email screen, "Sign in" on the password screen
MS_STAY_YES_BUTTON = "#idSIButton9"      # "Yes" on the "Stay signed in?" screen
MS_STAY_PROMPT = "#KmsiCheckboxField, #idBtn_Back"
MS_STEP_TIMEOUT = 30


def wait_visible(selector: str, timeout: float) -> bool:
    """True once the first match of `selector` is visible (does not click)."""
    end = time.time() + timeout
    while time.time() < end:
        info = safe_json(run_eval(TAG_JS.replace("__SEL__", json.dumps(selector))), {})
        if isinstance(info, dict) and info.get("status") == "TAGGED":
            return True
        time.sleep(0.4)
    return False


JS_SET_VALUE = r"""
(() => {
  var all = Array.prototype.slice.call(document.querySelectorAll(__SEL__));
  var el = all.filter(function(e) { var r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })[0];
  if (!el) { return 'NOT_FOUND'; }
  el.focus();
  var setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(el, __VAL__);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'FILLED';
})()
"""


def type_into(selector: str, text: str, label: str):
    """Fill an input on a page that may re-render (Microsoft swaps screens with an animation).

    Each attempt re-finds the element, then tries: (1) real fill on the tagged element,
    (2) real fill on the CSS selector, (3) setting the value with JS. The text is never printed.
    """
    if not wait_visible(selector, MS_STEP_TIMEOUT):
        raise StepError(f"{label}: input not found within {MS_STEP_TIMEOUT}s ({selector})")
    last = ""
    for attempt in range(1, 6):
        time.sleep(0.8 if attempt == 1 else 0.6)      # let the screen transition finish
        info = safe_json(run_eval(TAG_JS.replace("__SEL__", json.dumps(selector))), {})
        if isinstance(info, dict) and info.get("status") == "TAGGED":
            out, rc = run("fill", TARGET_SEL, text, check=False, timeout=20)
            if rc == 0:
                print(f"  filled {label}", flush=True)
                return
            last = (out or "").splitlines()[-1][:120] if out else f"exit {rc}"
        out, rc = run("fill", selector, text, check=False, timeout=20)
        if rc == 0:
            print(f"  filled {label} (by selector)", flush=True)
            return
        js = JS_SET_VALUE.replace("__SEL__", json.dumps(selector)).replace("__VAL__", json.dumps(text))
        if eval_text(js) == "FILLED":
            print(f"  filled {label} (by JS)", flush=True)
            return
        print(f"  {label}: attempt {attempt} failed, retrying ({last})", flush=True)
    raise StepError(f"{label}: could not type into {selector} after 5 attempts. Last error: {last}")


def is_microsoft_login() -> bool:
    url = (get_page_url() or "").lower()
    return "login.microsoftonline.com" in url or eval_bool(
        "!!document.querySelector('input[name=\"loginfmt\"]')"
    )


# Stops Microsoft from launching the Windows "Sign in with a passkey" dialog (a native Windows
# window that no browser automation can click). The page then falls back to the password option.
JS_BLOCK_PASSKEY = r"""
(() => {
  try {
    if (navigator.credentials) {
      var deny = function() {
        return Promise.reject(new DOMException('Blocked by health check', 'NotAllowedError'));
      };
      navigator.credentials.get = deny;
      navigator.credentials.create = deny;
    }
  } catch (e) {}
  return 'OK';
})()
"""

# Finds a clickable element by its visible text and tags it (data-hc-target) for a real click.
JS_TAG_BY_TEXT = r"""
(() => {
  var want = __TEXTS__;
  var els = Array.prototype.slice.call(document.querySelectorAll(
    'div,button,a,span,li,td,[role=button],[role=link],[role=option]'));
  var hit = null, best = 1e9;
  els.forEach(function(el) {
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) { return; }
    var t = (el.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase();
    if (want.indexOf(t) < 0) { return; }
    var area = r.width * r.height;
    if (area < best) { best = area; hit = el; }
  });
  Array.prototype.forEach.call(document.querySelectorAll('[data-hc-target]'),
    function(e){ e.removeAttribute('data-hc-target'); });
  if (!hit) { return 'NOT_FOUND'; }
  var t = hit.closest('button,a,[role=button],[role=link],[role=option],[data-test-id],[tabindex]') || hit;
  t.scrollIntoView({block: 'center'});
  t.setAttribute('data-hc-target', 'yes');
  return 'TAGGED';
})()
"""

# "Choose a way to sign in" -> we want the password option, never the passkey one.
MS_PICK_PASSWORD_TEXTS = [
    "use my password",
    "use your password",
    "use your password instead",
    "password",
    "other ways to sign in",
    "sign in another way",
    "sign-in options",
]


def reach_password_screen(timeout: int = 45):
    """After 'Next': wait for the password box. If Microsoft shows 'Choose a way to sign in'
    (or similar), click 'Use my password'. Works even if you manually cancel a passkey dialog."""
    end = time.time() + timeout
    clicked_at = 0.0
    while time.time() < end:
        try:
            run_eval(JS_BLOCK_PASSKEY)
        except Exception:
            pass
        if wait_visible(MS_PASSWORD_INPUT, 1.5):
            return
        if time.time() - clicked_at > 3:          # do not hammer the same option
            for text in MS_PICK_PASSWORD_TEXTS:
                res = eval_text(JS_TAG_BY_TEXT.replace("__TEXTS__", json.dumps([text])))
                if res == "TAGGED":
                    how = real_click_target()
                    print(f"  Microsoft: chose '{text}' via {how}", flush=True)
                    clicked_at = time.time()
                    time.sleep(1.0)
                    break
        time.sleep(0.4)
    raise StepError(
        f"Password box did not appear within {timeout}s after 'Next'. "
        "A Windows passkey dialog or another sign-in screen may be waiting - see the open browser."
    )


def microsoft_sso_login(username: str, password: str):
    """Microsoft sign-in: email -> Next -> (choose 'Use my password') -> password -> Sign in
    -> (Stay signed in? Yes)."""
    print("Microsoft SSO: entering email...", flush=True)
    run_eval(JS_BLOCK_PASSKEY)
    type_into(MS_EMAIL_INPUT, username, "Microsoft email")
    click_selector(MS_NEXT_BUTTON, "Next")
    time.sleep(1.0)

    print("Microsoft SSO: reaching password screen...", flush=True)
    reach_password_screen()

    print("Microsoft SSO: entering password...", flush=True)
    type_into(MS_PASSWORD_INPUT, password, "Microsoft password")
    click_selector(MS_NEXT_BUTTON, "Sign in")

    # Optional "Stay signed in?" screen (appears for most tenants)
    if wait_visible(MS_STAY_PROMPT, 8):
        try:
            click_selector(MS_STAY_YES_BUTTON, "Stay signed in: Yes")
        except StepError:
            pass
    else:
        # Wrong password / locked account shows an error on the same screen
        err = eval_text(SIGNIN_ERROR_JS)
        if err:
            raise StepError(f"Sign-in rejected by Microsoft: {err}")


def do_login(username, password, login_url, app_url, headed):
    """Full sign-in from a clean browser, then open link 2."""
    run("close", check=False, timeout=15)
    time.sleep(0.5)
    browser_open("about:blank", headed=headed, label="blank")
    run("cookies", "clear", check=False, timeout=15)
    browser_open(login_url, headed=headed, label="login (link 1)")

    # Link 1 may redirect to Microsoft SSO or show a plain username/password form: wait for either.
    deadline = time.time() + config.LOGIN_WAIT_TIMEOUT
    kind = ""
    while time.time() < deadline and not kind:
        err = check_page_error()
        if err:
            raise StepError(f"Frontend unavailable on login page: {err}")
        if is_microsoft_login():
            kind = "microsoft"
        elif eval_bool("!!document.querySelector('input[type=password]')"):
            kind = "form"
        else:
            time.sleep(0.6)
    if not kind:
        raise StepError(
            f"No login screen (Microsoft SSO or username/password) appeared within {config.LOGIN_WAIT_TIMEOUT}s. "
            f"Last URL: {get_page_url() or '(unknown)'}"
        )

    if kind == "microsoft":
        microsoft_sso_login(username, password)
    else:
        try:
            run_eval(CLEAR_STORAGE_JS)
        except Exception:
            pass
        user_ref, pass_ref, btn_ref = wait_for_login_form()
        run("fill", f"@{user_ref}", username)
        run("fill", f"@{pass_ref}", password)
        run("click", f"@{btn_ref}")
    print("Sign in submitted - waiting for sign-in to finish...", flush=True)
    wait_for_signin_complete(app_url)
    browser_open(app_url, headed=headed, label="app (link 2)")


def prepare_app(username, password, login_url, app_url, headed, state):
    """Get the browser onto the app page. Sets state['login_check']."""
    state_file = session_path(username, app_url)
    reuse = (not config.FORCE_LOGIN) and os.path.isfile(state_file)
    logged_in_now = False

    if reuse:
        browser_open("about:blank", headed=headed, label="blank", state_file=state_file)
        browser_open(app_url, headed=headed, label="app (link 2)")
        page = wait_for_app_ready(app_url)
        print(f"Page state with saved session: {page}", flush=True)
        if page == "app":
            state["login_check"] = "SKIPPED"
        else:
            print("Saved session unusable -> logging in again", flush=True)
            invalidate_session(state_file)
            state["login_check"] = "FAIL"
            do_login(username, password, login_url, app_url, headed)
            logged_in_now = True
    else:
        state["login_check"] = "FAIL"
        do_login(username, password, login_url, app_url, headed)
        logged_in_now = True

    if logged_in_now:
        page = wait_for_app_ready(app_url)
        if page != "app":
            cur = ""
            try:
                cur = get_page_url()
            except Exception:
                pass
            raise StepError(
                f"LOGIN CHECK FAILED: app page not ready after sign-in (state={page}). "
                f"Last URL: {cur or '(unknown)'}"
            )
        state["login_check"] = "PASS" if (not reuse) else "PASS (session had expired, re-login)"
        save_session(state_file)


# ---------------------------------------------------------------------------
# Click helper + per-step network capture
# ---------------------------------------------------------------------------

def real_click_target() -> str:
    """Real mouse click on the tagged element; falls back to simulated events. Returns method used."""
    out, rc = run("click", TARGET_SEL, check=False, timeout=20)
    if rc == 0 and not re.search(r"(error|failed|not found|timeout|covered|intercept)", out or "", re.I):
        return "real click"
    reason = (out or f"exit code {rc}").strip().splitlines()[-1][:160] if (out or rc) else "unknown"
    if eval_text(JS_CLICK_TARGET) == "CLICKED":
        return f"JS click (real click failed: {reason})"
    raise StepError(f"Click failed: {reason}")


def click_selector(selector, label) -> str:
    """Wait for the first VISIBLE match of the selector, then click it. `label` is the friendly
    name used in the response (selectors are only printed to the console)."""
    end = time.time() + config.STEP_TIMEOUT
    info = {}
    while True:
        info = safe_json(run_eval(TAG_JS.replace("__SEL__", json.dumps(selector))), {})
        if isinstance(info, dict) and info.get("status") == "TAGGED":
            method = real_click_target()
            print(f"  click '{label}': {selector} via {method} "
                  f"({info.get('matches')} match(es), {info.get('visible')} visible)", flush=True)
            return f"Clicked {label}"
        if time.time() >= end:
            st = (info or {}).get("status", "NOT_FOUND")
            why = "found but not visible" if st == "NOT_VISIBLE" else "not found on the page"
            print(f"  '{label}' {why}: {selector}", flush=True)
            hint = ""
            try:
                h = safe_json(run_eval(DOM_HINT_JS), {})
                hint = f" | Page hint: url={h.get('url')}, sidebar links={h.get('sidebar_links')}"
            except Exception:
                pass
            raise StepError(f"{label}: element {why} within {config.STEP_TIMEOUT}s" + hint)
        time.sleep(config.POLL_EVERY)


ACTIVE_JS = r"""
(() => {
  var a = document.querySelector(__SEL__);
  return !!(a && a.classList && a.classList.contains('active'));
})()
"""


def click_or_reload(selector, label) -> str:
    """Click the menu item. If it is ALREADY the active page (clicking would not navigate or call
    any API), reload the page instead so its API calls are captured and checked."""
    try:
        already = eval_bool(ACTIVE_JS.replace("__SEL__", json.dumps(selector)))
    except Exception:
        already = False
    if not already:
        return click_selector(selector, label)
    print(f"  '{label}' is already the active page -> reloading it", flush=True)
    _, rc = run("reload", check=False, timeout=30)
    if rc != 0:
        run_eval("location.reload()")
    time.sleep(1.5)
    return f"Already on this page; reloaded {label}"


def net_clear():
    run("network", "requests", "--clear", check=False, timeout=15)


def _data(out):
    d = safe_json(out, {})
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        d = d["data"]
    return d if isinstance(d, dict) else {}


def net_list(types="xhr,fetch"):
    """Requests captured by the browser itself (CDP) since the last clear. Cannot be bypassed by the app."""
    args = ["network", "requests"]
    if types:
        args += ["--type", types]
    out, rc = run(*args, "--json", check=False, timeout=20)
    if rc != 0:
        raise RuntimeError(f"'network requests' failed: {(out or '')[:200]}")
    return _data(out).get("requests") or []


def net_detail(request_id) -> dict:
    out, _ = run("network", "request", str(request_id), "--json", check=False, timeout=20)
    return _data(out)


def wait_idle():
    """Wait until every API call has a response and no new call appeared for SETTLE_SECS.
    Returns (requests, timed_out). When nothing fired, waits NO_API_WAIT before giving up."""
    time.sleep(config.MIN_WAIT)
    end = time.time() + config.IDLE_TIMEOUT
    last_n, stable_since, reqs, fails = -1, None, [], 0
    while time.time() < end:
        try:
            reqs = net_list()
            fails = 0
        except RuntimeError:
            fails += 1
            if fails >= 2:
                raise
            time.sleep(1)
            continue
        pending = sum(1 for r in reqs if r.get("status") is None)
        quiet_needed = config.SETTLE_SECS if reqs else max(config.SETTLE_SECS, config.NO_API_WAIT)
        if pending == 0 and len(reqs) == last_n:
            stable_since = stable_since or time.time()
            if time.time() - stable_since >= quiet_needed:
                return reqs, False
        else:
            stable_since = None
        last_n = len(reqs)
        time.sleep(0.5)
    return reqs, True


def _cut(v, n=600):
    v = "" if v is None else str(v)
    return v if len(v) <= n else v[:n] + "..."


def failed_requests(reqs):
    """Error statuses (4xx/5xx) and calls with no response, with response body + request payload."""
    bad, detailed = [], 0
    for r in reqs:
        st = r.get("status")
        if st is not None and 200 <= int(st) < 400:
            continue
        payload, body = _cut(r.get("postData")), ""
        if st is not None and detailed < 5 and r.get("requestId"):
            det = net_detail(r["requestId"])
            body, payload = _cut(det.get("responseBody")), _cut(det.get("postData")) or payload
            detailed += 1
        parts = [f"HTTP {st}" if st is not None else
                 f"No response received (request failed or still pending after {config.IDLE_TIMEOUT}s)"]
        if body:
            parts.append(f"response: {body}")
        if payload:
            parts.append(f"payload: {payload}")
        bad.append({
            "method": r.get("method") or "GET",
            "url": r.get("url") or "",
            "status_code": int(st) if st is not None else 0,
            "error": " | ".join(parts),
        })
    return bad


def _calls_summary(reqs, bad):
    """Count only. Full reasons for failed calls are in failed_requests."""
    return f"{len(reqs)} API call(s): {len(reqs) - len(bad)} OK, {len(bad)} failed"


def _no_api_diagnostic() -> str:
    """Why 'no API'? Show what the browser saw at all, so other traffic is visible."""
    try:
        kinds = {}
        for r in net_list(types=None):
            k = r.get("resourceType") or "?"
            kinds[k] = kinds.get(k, 0) + 1
        return ("Browser saw no XHR/fetch call. Other traffic since the click: "
                + (", ".join(f"{k} x{v}" for k, v in kinds.items()) or "none")
                + ". (WebSocket/SignalR traffic is not listed.)")
    except Exception:
        return ""


def run_step(name, action, expect_api=True):
    """Clear the browser's request log, do one click, wait for its APIs, then judge the step."""
    t0 = time.time()
    err, info, reqs = None, "", []
    try:
        net_clear()
        info = action() or ""
        reqs, _ = wait_idle()
    except Exception as e:
        err = str(e)
        try:
            reqs = net_list()
        except Exception:
            reqs = []

    bad = failed_requests(reqs)
    extra = ""
    if err:
        status, detail = "FAIL", err
    elif bad:
        first = bad[0]
        status = "FAIL"
        detail = f"{len(bad)} API call(s) failed; first: {first['method']} {first['url']} ({first['status_code']})"
    elif expect_api and not reqs:
        status, detail = "FAIL", "No API call was triggered by this click"
        extra = _no_api_diagnostic()
    else:
        status, detail = "PASS", f"{info or 'OK'} - {len(reqs)} API call(s), all OK"

    secs = round(time.time() - t0, 2)
    print(f"[{status}] {name} ({secs}s) {detail}", flush=True)
    step = {
        "name": name,
        "status": status,
        "detail": detail,
        "seconds": secs,
        "output": _calls_summary(reqs, bad) + (("\n" + extra) if extra else ""),
        "failed_requests": bad,
    }
    return step, bool(err)   # err = the click itself could not be performed


SIDEBAR_LABEL_JS = r"""
(() => {
  var a = document.querySelector(__SEL__);
  if (!a) { return ''; }
  var t = (a.getAttribute('aria-label') || a.getAttribute('title') || a.innerText || '')
    .replace(/\s+/g, ' ').trim();
  return (t || a.getAttribute('href') || '').slice(0, 40);
})()
"""


def sidebar_label(selector: str) -> str:
    """Menu name (or href) of a sidebar link, used to make step names readable."""
    try:
        return eval_text(SIDEBAR_LABEL_JS.replace("__SEL__", json.dumps(selector)))
    except Exception:
        return ""


def run_click_flow():
    """Run the clicks in order. If a click cannot be performed, the remaining steps are SKIPPED."""
    steps, blocked_by = [], None
    try:
        print("Sidebar: " + run_eval(DOM_HINT_JS), flush=True)
    except Exception:
        pass
    for name, selector, expect_api in CLICKS:
        if not blocked_by:
            label = sidebar_label(selector)
            if label:
                name = f"{name} ({label})"
        if blocked_by:
            steps.append({
                "name": name, "status": "SKIPPED",
                "detail": f"Skipped because '{blocked_by}' failed",
                "seconds": 0, "output": "", "failed_requests": [],
            })
            continue
        step, click_failed = run_step(name, lambda s=selector, n=name: click_or_reload(s, n),
                                      expect_api=expect_api)
        steps.append(step)
        # A click that happened but got a bad / missing API result does not stop later steps;
        # only a click that could not be performed does.
        if click_failed:
            blocked_by = name
    return steps


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------

def run_check(
    username: str = None,
    password: str = None,
    headless: bool = None,
    url: str = None,
    app_url: str = None,
) -> dict:
    """Run the full check. Anything not passed in comes from .env (see config.py)."""
    global CLI
    CLI = resolve_cli()
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    started = time.time()

    headless = config.HEADLESS if headless is None else bool(headless)
    headed = not headless
    username = username or config.APP_USERNAME
    password = password or config.APP_PASSWORD
    login_url = (url or config.URL1 or "").strip()
    spongeai_url = (app_url or config.URL2 or "").strip()

    state = {"login_check": "N/A"}
    steps = []
    passed = False

    def _result(status, message):
        return {
            "run_id": run_id,
            "status": status,
            "message": message,
            "headless": headless,
            "url": login_url,
            "login_check": state["login_check"],
            "total_steps": len(steps),
            "passed_count": sum(1 for s in steps if s["status"] == "PASS"),
            "failed_count": sum(1 for s in steps if s["status"] == "FAIL"),
            "steps": steps,
            "duration_seconds": round(time.time() - started, 2),
        }

    missing = [n for n, v in (("FALLSAI_URL1", login_url), ("FALLSAI_URL2", spongeai_url),
                              ("FALLSAI_USERNAME", username), ("FALLSAI_PASSWORD", password)) if not v]
    if missing:
        return _result("ERROR", "Missing in .env: " + ", ".join(missing))

    with _RUN_LOCK:
        try:
            print(f"CLI: {CLI} | {'headless' if headless else 'headed'}", flush=True)
            prepare_app(username, password, login_url, spongeai_url, headed, state)
            print(f"LOGIN CHECK: {state['login_check']}", flush=True)

            steps.extend(run_click_flow())
            failed = [s for s in steps if s["status"] == "FAIL"]
            if failed:
                names = ", ".join(s["name"] for s in failed)
                n_api = sum(len(s["failed_requests"]) for s in failed)
                msg = f"Failed step: {names}"
                if n_api:
                    msg += f" ({n_api} failed API call(s) captured)"
                return _result("FAIL", msg)
            passed = True
            return _result("PASS", f"All {len(steps)} steps passed; all API calls returned 2xx")

        except Exception as e:
            print(f"[ERROR] HEALTH CHECK ERROR: {e}", flush=True)
            return _result("ERROR", str(e))
        finally:
            if (not passed) and config.KEEP_BROWSER_ON_FAIL and not headless:
                print("Run did not pass: browser LEFT OPEN so you can inspect the screen "
                      "(next run closes it; set KEEP_BROWSER_ON_FAIL=0 to disable).", flush=True)
            else:
                try:
                    run("close", check=False)
                    time.sleep(0.5)
                except Exception:
                    pass


def main():
    result = run_check()
    print(json.dumps(result, indent=2))
    sys.exit(0 if result.get("status") == "PASS" else 1)


if __name__ == "__main__":
    main()