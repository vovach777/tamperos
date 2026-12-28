"""`hx run --trace`: everything a later reader may need, written by the runner and not from memory.

HOME/trace/<session>/0001.json  one HTTP attempt: the request body as sent, the whole answer or the error, response headers, times.
HOME/trace/<session>/files/0001/  the workspace files that changed since the previous reply.
The Authorization header is never written."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

BIG = 2_000_000


class Trace:
    def __init__(self, home: Path, sid: str, ws: Path, info: dict):
        self.dir, self.ws, self.seen = home / "trace" / sid, ws, {}
        self.dir.mkdir(parents=True, exist_ok=True)
        self.n = len(list(self.dir.glob("[0-9]*.json")))
        (self.dir / f"run_{self.n:04d}.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), "utf-8")
        self.files()

    def wrap(self, transport):
        def call(url: str, headers: dict, body: dict, timeout: int) -> dict:
            self.n += 1
            rec = {"n": self.n, "url": url, "at": datetime.now(timezone.utc).isoformat(), "request": body}
            t = time.monotonic()
            try:
                data = transport(url, headers, body, timeout)
                rec["http"] = data.pop("_http", None)
                rec["response"] = data
                return data
            except urllib.error.HTTPError as e:
                text = e.read() if e.fp else b""
                rec["error"] = {"status": e.code, "headers": dict(e.headers or {}), "body": text[:20000].decode("utf-8", "replace") if e.code != 401 else "(left out: it may quote the key)"}
                raise urllib.error.HTTPError(url, e.code, e.msg, e.headers, io.BytesIO(text)) from None
            except Exception as e:
                rec["error"] = {"type": type(e).__name__, "text": str(e)[:2000]}
                raise
            finally:
                rec["seconds"] = round(time.monotonic() - t, 3)
                (self.dir / f"{self.n:04d}.json").write_text(json.dumps(rec, ensure_ascii=False), "utf-8")
        return call

    def files(self) -> None:
        """Keep the files that changed; deleted ones are named in _deleted.txt."""
        out, now = self.dir / "files" / f"{self.n:04d}", {}
        for p in sorted(self.ws.rglob("*")) if self.ws.exists() else []:
            rel = p.relative_to(self.ws)
            if not p.is_file() or p.is_symlink() or any(x.startswith(".") or x in ("__pycache__", "node_modules") for x in rel.parts) or p.stat().st_size > BIG:
                continue
            now[rel.as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
            if self.seen.get(rel.as_posix()) != now[rel.as_posix()]:
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, out / rel)
        gone = sorted(set(self.seen) - set(now))
        if gone:
            out.mkdir(parents=True, exist_ok=True)
            (out / "_deleted.txt").write_text("\n".join(gone) + "\n", "utf-8")
        self.seen = now
