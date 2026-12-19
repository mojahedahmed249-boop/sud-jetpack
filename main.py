import asyncio
import base64
import json
import mimetypes
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

VERSION = "3.4.0"
GITHUB_API = "https://api.github.com"
MAX_READ_BYTES = 2 * 1024 * 1024
FLUTTER_PORT = 8080

def load_token() -> str:
    t = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if t:
        return t
    f = Path(__file__).with_name("token.txt")
    if f.exists():
        return f.read_text(encoding="utf-8").strip()
    return ""

WORKSPACE = Path(
    os.environ.get("SUDIDE_WORKSPACE", str(Path.home() / "sudide-workspace"))
).expanduser().resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="SUD IDE", version=VERSION)

_flutter_proc: Optional[subprocess.Popen] = None
_flutter_project: Optional[str] = None


def is_allowed_host(host: str) -> bool:
    if host in ("127.0.0.1", "localhost", "0.0.0.0") or host == socket.gethostname():
        return True
    if host.endswith(".app.github.dev") or host.endswith(".githubpreview.dev"):
        return True
    if host.endswith(".onrender.com"):
        return True
    return False


def is_allowed_origin(origin: Optional[str]) -> bool:
    if not origin:
        return True
    if origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost"):
        return True
    if ".app.github.dev" in origin or ".githubpreview.dev" in origin:
        return True
    if ".onrender.com" in origin:
        return True
    return False


@app.middleware("http")
async def guard(request: Request, call_next):
    host = request.headers.get("host", "").split(":")[0]
    origin = request.headers.get("origin")
    if not is_allowed_host(host) or not is_allowed_origin(origin):
        return JSONResponse(
            status_code=403,
            content={"detail": {"message": "Forbidden", "status": 403}},
        )
    return await call_next(request)


def fail(status: int, message: str, hint: str = "") -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"message": message, "hint": hint, "status": status},
    )


def safe_path(rel: str) -> Path:
    rel = (rel or "").strip().lstrip("/")
    p = (WORKSPACE / rel).resolve()
    if p != WORKSPACE and WORKSPACE not in p.parents:
        raise fail(400, "Path outside workspace", "المسار خارج مساحة العمل")
    return p


def rel_of(p: Path) -> str:
    r = p.relative_to(WORKSPACE).as_posix()
    return "" if r == "." else r


class PathBody(BaseModel):
    path: str = ""


class WriteBody(BaseModel):
    path: str
    content: str


class CreateBody(BaseModel):
    path: str
    is_dir: bool = False


class RenameBody(BaseModel):
    path: str
    new_path: str


class CloneBody(BaseModel):
    repo: str


class PushBody(BaseModel):
    path: str = ""
    message: str = "SUD IDE update"


class RunBody(BaseModel):
    command: str
    timeout: int = 300


class FlutterStartBody(BaseModel):
    path: str = ""
    port: int = FLUTTER_PORT


@app.get("/")
async def root():
    return {"service": "SUD IDE", "version": VERSION, "status": "ok"}


@app.get("/status")
async def status():
    return {
        "service": "SUD IDE",
        "version": VERSION,
        "status": "ok",
        "token": bool(load_token()),
        "workspace": str(WORKSPACE),
        "host": socket.gethostname(),
        "flutter_running": _flutter_proc is not None and _flutter_proc.poll() is None,
        "flutter_project": _flutter_project,
    }


@app.post("/fs/list")
async def fs_list(body: PathBody):
    p = safe_path(body.path)
    if not p.is_dir():
        raise fail(404, "Not a directory", "المجلد غير موجود")
    entries = []
    with os.scandir(p) as it:
        for e in it:
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                size = 0 if is_dir else e.stat().st_size
            except OSError:
                continue
            entries.append({"name": e.name, "is_dir": is_dir, "size": size})
    entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {"path": rel_of(p), "entries": entries}


@app.post("/fs/read")
async def fs_read(body: PathBody):
    p = safe_path(body.path)
    if not p.is_file():
        raise fail(404, "File not found", "الملف غير موجود")
    if p.stat().st_size > MAX_READ_BYTES:
        raise fail(413, "File too large", "الملف أكبر من 2 ميجابايت")
    try:
        content = p.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise fail(415, "Binary file", "الملف ثنائي")
    return {"path": rel_of(p), "content": content}


@app.post("/fs/write")
async def fs_write(body: WriteBody):
    p = safe_path(body.path)
    if p.is_dir():
        raise fail(400, "Path is a directory", "المسار مجلد")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body.content, encoding="utf-8")
    return {"ok": True}


@app.post("/fs/create")
async def fs_create(body: CreateBody):
    p = safe_path(body.path)
    if p == WORKSPACE:
        raise fail(400, "Invalid name", "اسم غير صالح")
    if p.exists():
        raise fail(409, "Already exists", "الاسم موجود")
    if body.is_dir:
        p.mkdir(parents=True)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    return {"ok": True, "path": rel_of(p)}


@app.post("/fs/delete")
async def fs_delete(body: PathBody):
    p = safe_path(body.path)
    if p == WORKSPACE:
        raise fail(400, "Cannot delete workspace", "لا يمكن حذف مساحة العمل")
    if not p.exists():
        raise fail(404, "Not found", "غير موجود")
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()
    return {"ok": True}


@app.post("/fs/rename")
async def fs_rename(body: RenameBody):
    src = safe_path(body.path)
    dst = safe_path(body.new_path)
    if src == WORKSPACE or dst == WORKSPACE:
        raise fail(400, "Invalid path", "مسار صالح")
    if not src.exists():
        raise fail(404, "Not found", "غير موجود")
    if dst.exists():
        raise fail(409, "Already exists", "الاسم موجود")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    return {"ok": True}


@app.get("/preview")
@app.get("/preview/{rel:path}")
async def preview(request: Request, rel: str = ""):
    p = safe_path(rel)
    if p.is_dir():
        if not request.url.path.endswith("/"):
            return RedirectResponse(url=request.url.path + "/")
        p = p / "index.html"
    if not p.is_file():
        raise fail(404, "Not found", "الملف غير موجود")
    media = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
    return FileResponse(p, media_type=media)


@app.post("/run")
async def run_command(body: RunBody):
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", body.command,
            cwd=str(WORKSPACE),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=body.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise fail(504, "Timeout", "الأمر أخذ وقتاً طويلاً")
        return {
            "stdout": stdout.decode("utf-8", "replace"),
            "stderr": stderr.decode("utf-8", "replace"),
            "returncode": proc.returncode,
        }
    except FileNotFoundError:
        raise fail(500, "bash not found", "bash غير مثبت")


@app.post("/flutter/start")
async def flutter_start(body: FlutterStartBody):
    global _flutter_proc, _flutter_project

    if _flutter_proc is not None and _flutter_proc.poll() is None:
        return {
            "ok": True,
            "already_running": True,
            "pid": _flutter_proc.pid,
            "project": _flutter_project,
            "port": FLUTTER_PORT,
            "url": "/flutter/",
        }

    proj = safe_path(body.path)
    if not (proj / "pubspec.yaml").exists():
        raise fail(400, "Not a Flutter project", "اختَر مجلد يحتوي pubspec.yaml")

    cmd = [
        "flutter", "run",
        "-d", "web-server",
        "--web-hostname", "0.0.0.0",
        "--web-port", str(body.port),
    ]
    _flutter_proc = subprocess.Popen(
        cmd,
        cwd=str(proj),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    _flutter_project = rel_of(proj)

    for _ in range(30):
        await asyncio.sleep(1)
        if _flutter_proc.poll() is not None:
            raise fail(500, "Flutter exited early", "افتح الطرفية وشوف الخطأ")
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"http://127.0.0.1:{body.port}/")
                if r.status_code < 500:
                    return {
                        "ok": True,
                        "pid": _flutter_proc.pid,
                        "project": _flutter_project,
                        "port": body.port,
                        "url": "/flutter/",
                    }
        except Exception:
            pass

    return {
        "ok": True,
        "warning": "Flutter started but server not ready yet - wait a few seconds",
        "pid": _flutter_proc.pid,
        "project": _flutter_project,
        "port": body.port,
        "url": "/flutter/",
    }


@app.post("/flutter/stop")
async def flutter_stop():
    global _flutter_proc, _flutter_project
    if _flutter_proc is None or _flutter_proc.poll() is not None:
        return {"ok": True, "already_stopped": True}
    try:
        os.killpg(os.getpgid(_flutter_proc.pid), signal.SIGTERM)
    except Exception:
        try:
            _flutter_proc.terminate()
        except Exception:
            pass
    try:
        _flutter_proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(os.getpgid(_flutter_proc.pid), signal.SIGKILL)
        except Exception:
            pass
    _flutter_proc = None
    _flutter_project = None
    return {"ok": True, "stopped": True}


@app.get("/flutter/status")
async def flutter_status():
    running = _flutter_proc is not None and _flutter_proc.poll() is None
    return {
        "running": running,
        "pid": _flutter_proc.pid if running else None,
        "project": _flutter_project,
        "port": FLUTTER_PORT,
        "url": "/flutter/",
    }


@app.api_route(
    "/flutter/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def flutter_proxy(request: Request, path: str = ""):
    target = f"http://127.0.0.1:{FLUTTER_PORT}/{path}"
    if request.url.query:
        target += f"?{request.url.query}"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            body = await request.body()
            headers = {
                k: v for k, v in request.headers.items()
                if k.lower() not in ("host", "content-length", "connection")
            }
            r = await client.request(
                method=request.method,
                url=target,
                headers=headers,
                content=body,
            )
            safe_headers = {
                k: v for k, v in r.headers.items()
                if k.lower() not in (
                    "content-encoding", "transfer-encoding", "connection",
                    "content-length", "content-security-policy",
                )
            }
            return Response(
                content=r.content,
                status_code=r.status_code,
                headers=safe_headers,
                media_type=r.headers.get("content-type"),
            )
    except httpx.ConnectError:
        return JSONResponse(
            status_code=503,
            content={
                "detail": "Flutter مش شغال. POST /flutter/start أولاً.",
                "hint": "استخدم /flutter/start مع path المشروع",
            },
        )
    except httpx.HTTPError as e:
        return JSONResponse(
            status_code=502,
            content={"detail": f"Proxy error: {e}"},
        )


ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)


def display_cwd(p: Path) -> str:
    try:
        r = p.relative_to(WORKSPACE).as_posix()
        return "~" if r in ("", ".") else f"~/{r}"
    except ValueError:
        return str(p)


def try_cd(cmd: str, cur: Path):
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return None
    if not parts or parts[0] != "cd" or len(parts) > 2:
        return None
    target = os.path.expandvars(parts[1]) if len(parts) == 2 else "~"
    if target == "~":
        new = WORKSPACE
    elif target.startswith("~/"):
        new = (WORKSPACE / target[2:]).resolve()
    else:
        new = (cur / target).resolve()
    return (new,) if new.is_dir() else (None,)


def kill_group(p, sig):
    try:
        os.killpg(os.getpgid(p.pid), sig)
    except Exception:
        pass


async def stop_process(p):
    kill_group(p, signal.SIGINT)
    await asyncio.sleep(3)
    if p.returncode is None:
        kill_group(p, signal.SIGKILL)


@app.websocket("/terminal")
async def terminal(ws: WebSocket):
    origin = ws.headers.get("origin")
    if not is_allowed_origin(origin):
        await ws.close(code=1008)
        return
    await ws.accept()

    cwd = WORKSPACE
    proc = None
    shell = shutil.which("bash") or shutil.which("sh") or "/bin/sh"
    env = {**os.environ, "TERM": "dumb", "PYTHONUNBUFFERED": "1", "NO_COLOR": "1"}

    async def send(obj):
        try:
            await ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            pass

    async def pump(p):
        try:
            while True:
                chunk = await p.stdout.read(2048)
                if not chunk:
                    break
                text = ANSI_RE.sub("", chunk.decode("utf-8", "replace"))
                await send({"type": "out", "data": text})
        finally:
            code = await p.wait()
            await send({"type": "exit", "code": code, "cwd": display_cwd(cwd)})

    try:
        await send({"type": "ready", "cwd": display_cwd(cwd)})
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            kind = msg.get("type")

            if kind == "run":
                if proc is not None and proc.returncode is None:
                    await send({"type": "out", "data": "[يوجد أمر قيد التشغيل]\n"})
                    continue
                cmd = (msg.get("cmd") or "").strip()
                if not cmd:
                    await send({"type": "exit", "code": 0, "cwd": display_cwd(cwd)})
                    continue
                rel = msg.get("cwd")
                if rel is not None:
                    try:
                        cand = safe_path(rel)
                        if cand.is_dir():
                            cwd = cand
                    except HTTPException:
                        pass
                cd = try_cd(cmd, cwd)
                if cd is not None:
                    if cd[0] is None:
                        await send({"type": "out", "data": "cd: المجلد غير موجود\n"})
                        await send({"type": "exit", "code": 1, "cwd": display_cwd(cwd)})
                    else:
                        cwd = cd[0]
                        await send({"type": "exit", "code": 0, "cwd": display_cwd(cwd)})
                    continue
                try:
                    proc = await asyncio.create_subprocess_exec(
                        shell, "-c", cmd,
                        cwd=str(cwd),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        env=env,
                        start_new_session=True,
                    )
                except Exception as e:
                    await send({"type": "out", "data": f"{e}\n"})
                    await send({"type": "exit", "code": 127, "cwd": display_cwd(cwd)})
                    continue
                asyncio.create_task(pump(proc))

            elif kind == "stdin":
                if proc is not None and proc.returncode is None and proc.stdin:
                    try:
                        proc.stdin.write((msg.get("data") or "").encode("utf-8"))
                        await proc.stdin.drain()
                    except Exception:
                        pass

            elif kind == "kill":
                if proc is not None and proc.returncode is None:
                    asyncio.create_task(stop_process(proc))
    except WebSocketDisconnect:
        pass
    finally:
        if proc is not None and proc.returncode is None:
            kill_group(proc, signal.SIGKILL)


def hint_for_status(code: int, message: str) -> str:
    low = (message or "").lower()
    if code == 401:
        return "التوكن غير صالح"
    if code == 403:
        if "scope" in low or "permission" in low:
            return "الصلاحيات ناقصة"
        return "ممنوع"
    if code == 404:
        return "غير موجود"
    if code == 429:
        return "تعديت الحد"
    return "خطأ من GitHub"


def require_token() -> str:
    token = load_token()
    if not token:
        raise fail(400, "GitHub token not configured", "أضف GITHUB_TOKEN في Environment Variables")
    return token


async def github_get(path: str, token: str):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "SudIDE/3.4",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(f"{GITHUB_API}{path}", headers=headers)
    except httpx.TimeoutException:
        raise fail(504, "Timeout", "انتهت مهلة GitHub")
    except httpx.HTTPError as e:
        raise fail(502, str(e), "تعذر الوصول إلى GitHub")
    data = r.json() if r.content else {}
    if r.status_code >= 400:
        message = str(data.get("message", "")) if isinstance(data, dict) else ""
        raise fail(r.status_code, message or "GitHub error", hint_for_status(r.status_code, message))
    return data


def git_auth_args(token: str) -> list:
    b = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraHeader=Authorization: Basic {b}"]


async def run_git(args: list, cwd: Path, timeout: int = 300) -> tuple:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        p = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except FileNotFoundError:
        raise fail(500, "git is not installed", "ثبّت git")
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise fail(504, "git timeout", "انتهت مهلة git")
    return p.returncode, out.decode("utf-8", "replace").strip()


@app.post("/github/repos")
async def github_repos():
    token = require_token()
    data = await github_get("/user/repos?per_page=100&sort=updated", token)
    return {
        "repos": [
            {
                "full_name": r.get("full_name"),
                "description": r.get("description"),
                "private": r.get("private", False),
                "language": r.get("language"),
            }
            for r in data
        ]
    }


@app.post("/github/clone")
async def github_clone(body: CloneBody):
    token = require_token()
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", body.repo):
        raise fail(422, "Invalid repo name", "owner/repo مطلوب")
    dest = WORKSPACE / body.repo.split("/")[1]
    if dest.exists():
        raise fail(409, "Folder exists", "المجلد موجود")
    code, out = await run_git(
        [*git_auth_args(token), "clone", f"https://github.com/{body.repo}.git", str(dest)],
        WORKSPACE,
    )
    if code != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise fail(502, out[-400:] or "clone failed", "فشل التنزيل")
    return {"ok": True, "path": rel_of(dest)}


@app.post("/github/push")
async def github_push(body: PushBody):
    token = require_token()
    repo_dir = safe_path(body.path)
    if not (repo_dir / ".git").exists():
        raise fail(400, "Not a git repo", "ليس مستودع git")
    ident = ["-c", "user.name=SUD IDE", "-c", "user.email=sudide@local"]
    await run_git(["add", "-A"], repo_dir)
    await run_git([*ident, "commit", "-m", body.message or "SUD IDE update"], repo_dir)
    code, out = await run_git([*git_auth_args(token), "push"], repo_dir)
    if code != 0:
        raise fail(502, out[-400:] or "push failed", "فشل الرفع")
    return {"ok": True, "output": out[-400:]}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
