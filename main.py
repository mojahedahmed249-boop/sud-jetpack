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

VERSION = "4.0.0"
GITHUB_API = "https://api.github.com"
MAX_READ_BYTES = 5 * 1024 * 1024
FLUTTER_PORT = 8080

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_USER = "mojahedahmed249-boop"
GITHUB_REPO = "sud-jetpack"
AUTO_SYNC = True

WORKSPACE = Path(os.environ.get("SUDIDE_WORKSPACE", str(Path.home() / "sudide-workspace"))).expanduser().resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="SUD IDE", version=VERSION)

_flutter_proc: Optional[subprocess.Popen] = None
_flutter_project: Optional[str] = None
_sync_lock = asyncio.Lock()


def is_allowed_host(host: str) -> bool:
    return (host in ("127.0.0.1", "localhost", "0.0.0.0") or host == socket.gethostname()
            or host.endswith(".onrender.com") or host.endswith(".app.github.dev"))


def is_allowed_origin(origin: Optional[str]) -> bool:
    if not origin:
        return True
    return any(x in origin for x in ("127.0.0.1", "localhost", ".onrender.com", ".app.github.dev"))


@app.middleware("http")
async def guard(request: Request, call_next):
    host = request.headers.get("host", "").split(":")[0]
    origin = request.headers.get("origin")
    if not is_allowed_host(host) or not is_allowed_origin(origin):
        return JSONResponse(status_code=403, content={"detail": {"message": "Forbidden", "status": 403}})
    return await call_next(request)


def fail(status: int, message: str, hint: str = "") -> HTTPException:
    return HTTPException(status_code=status, detail={"message": message, "hint": hint, "status": status})


def safe_path(rel: str) -> Path:
    rel = (rel or "").strip().lstrip("/")
    p = (WORKSPACE / rel).resolve()
    if p != WORKSPACE and WORKSPACE not in p.parents:
        raise fail(400, "Path outside workspace", "المسار خارج مساحة العمل")
    return p


def rel_of(p: Path) -> str:
    r = p.relative_to(WORKSPACE).as_posix()
    return "" if r == "." else r


def gh_headers():
    return {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json", "User-Agent": "SUD-IDE/4.0"}


async def gh_put_file(rel_path: str, content: str):
    if not AUTO_SYNC or not GITHUB_TOKEN:
        return
    async with _sync_lock:
        try:
            url = f"{GITHUB_API}/repos/{GITHUB_USER}/{GITHUB_REPO}/contents/{rel_path}"
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(url, headers=gh_headers())
                sha = r.json().get("sha") if r.status_code == 200 else None
                payload = {"message": f"auto-sync: {rel_path}", "content": base64.b64encode(content.encode()).decode()}
                if sha:
                    payload["sha"] = sha
                await client.put(url, headers=gh_headers(), json=payload)
        except Exception:
            pass


async def gh_pull_all():
    if not GITHUB_TOKEN:
        return
    try:
        url = f"{GITHUB_API}/repos/{GITHUB_USER}/{GITHUB_REPO}/git/trees/main?recursive=1"
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(url, headers=gh_headers())
            if r.status_code != 200:
                return
            for item in r.json().get("tree", []):
                if item["type"] != "blob":
                    continue
                path = item["path"]
                if path in ("main.py", "Dockerfile", "requirements.txt"):
                    continue
                raw_url = f"https://raw.githubusercontent.com/{GITHUB_USER}/{GITHUB_REPO}/main/{path}"
                rr = await client.get(raw_url)
                if rr.status_code == 200:
                    dest = WORKSPACE / path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(rr.text, encoding="utf-8")
    except Exception:
        pass


@app.on_event("startup")
async def on_startup():
    await gh_pull_all()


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


class RunBody(BaseModel):
    command: str
    timeout: int = 300


class FlutterStartBody(BaseModel):
    path: str = ""
    port: int = FLUTTER_PORT


@app.get("/status")
async def status():
    return {
        "service": "SUD IDE",
        "version": VERSION,
        "status": "ok",
        "token": bool(GITHUB_TOKEN),
        "auto_sync": AUTO_SYNC,
        "workspace": str(WORKSPACE),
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
            if e.name.startswith("."):
                continue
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
        raise fail(413, "File too large", "الملف أكبر من 5 ميجابايت")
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
    asyncio.create_task(gh_put_file(rel_of(p), body.content))
    return {"ok": True, "auto_saved": AUTO_SYNC}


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
    return FileResponse(p, media_type=media, headers={"Cache-Control": "no-store"})


@app.post("/run")
async def run_command(body: RunBody):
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
    return {"stdout": stdout.decode("utf-8", "replace"), "stderr": stderr.decode("utf-8", "replace"), "returncode": proc.returncode}


@app.post("/flutter/start")
async def flutter_start(body: FlutterStartBody):
    global _flutter_proc, _flutter_project
    if _flutter_proc is not None and _flutter_proc.poll() is None:
        return {"ok": True, "already_running": True, "pid": _flutter_proc.pid, "project": _flutter_project, "port": FLUTTER_PORT, "url": "/flutter/"}
    proj = safe_path(body.path)
    if not (proj / "pubspec.yaml").exists():
        raise fail(400, "Not a Flutter project", "اختَر مجلد يحتوي pubspec.yaml")
    if not (proj / "web").exists():
        p_fix = await asyncio.create_subprocess_exec("flutter", "create", ".", cwd=str(proj), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        await p_fix.communicate()
    cmd = ["flutter", "run", "-d", "web-server", "--web-hostname", "0.0.0.0", "--web-port", str(body.port)]
    _flutter_proc = subprocess.Popen(cmd, cwd=str(proj), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, start_new_session=True)
    _flutter_project = rel_of(proj)
    return {"ok": True, "pid": _flutter_proc.pid, "project": _flutter_project, "port": body.port, "url": "/flutter/", "message": "Flutter starting in background..."}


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
    _flutter_proc = None
    _flutter_project = None
    return {"ok": True, "stopped": True}


@app.get("/flutter/status")
async def flutter_status():
    running = _flutter_proc is not None and _flutter_proc.poll() is None
    return {"running": running, "pid": _flutter_proc.pid if running else None, "project": _flutter_project, "port": FLUTTER_PORT, "url": "/flutter/"}


@app.api_route("/flutter/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def flutter_proxy(request: Request, path: str = ""):
    target = f"http://127.0.0.1:{FLUTTER_PORT}/{path}"
    if request.url.query:
        target += f"?{request.url.query}"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            body = await request.body()
            headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length", "connection")}
            r = await client.request(method=request.method, url=target, headers=headers, content=body)
            return Response(content=r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))
    except httpx.ConnectError:
        return JSONResponse(status_code=503, content={"detail": "Flutter مش شغال بعد"})
    except httpx.HTTPError as e:
        return JSONResponse(status_code=502, content={"detail": f"Proxy error: {e}"})


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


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
                await send({"type": "out", "data": ANSI_RE.sub("", chunk.decode("utf-8", "replace"))})
        finally:
            code = await p.wait()
            await send({"type": "exit", "code": code, "cwd": cwd.name or "~"})

    try:
        await send({"type": "ready", "cwd": "~"})
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if msg.get("type") == "run":
                if proc is not None and proc.returncode is None:
                    await send({"type": "out", "data": "[يوجد أمر قيد التشغيل]\n"})
                    continue
                cmd = (msg.get("cmd") or "").strip()
                if not cmd:
                    await send({"type": "exit", "code": 0, "cwd": "~"})
                    continue
                proc = await asyncio.create_subprocess_exec(shell, "-c", cmd, cwd=str(cwd), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env, start_new_session=True)
                asyncio.create_task(pump(proc))
    except WebSocketDisconnect:
        pass
    finally:
        if proc and proc.returncode is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
