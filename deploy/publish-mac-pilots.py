#!/usr/bin/env python3
"""Publish the two verified RustDesk 1.5.5 pilot packages without replacing the DMGs."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import sys

WEB = Path("/var/www/support")
STATE = Path("/var/lib/rustdesk-client-update")
INDEX = WEB / "index.html"
VERSION = "1.5.5"
TAG = "mac-setup-v1.5.5-pilot1"
REPO = "shearertechnical/shearer-technical-rustdesk"
DEST = WEB / ("rustdesk-mac-pilot-" + VERSION)
BEGIN = "<!-- rustdesk-mac-pilot:start -->"
END = "<!-- rustdesk-mac-pilot:end -->"
MANAGED_END = "<!-- rustdesk-client-update:end -->"
NAMES = ("RustDesk-Intel.pkg", "RustDesk-Apple-Silicon.pkg")

def curl(url, *args):
    return subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location",
        "--proto", "=https,http", "--proto-redir", "=https",
        "--connect-timeout", "20", "--max-time", "300", "--retry", "2",
        *args, url], check=True, stdout=subprocess.PIPE).stdout

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def atomic(path, contents, mode, owner=None):
    fd, name = tempfile.mkstemp(prefix=".rd-pilot-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(name, mode)
        if owner:
            os.chown(name, owner.st_uid, owner.st_gid)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)

def local(path, *args):
    return curl("http://127.0.0.1" + path, "--max-redirs", "0",
                "-H", "Host: support.shearertech.com", *args)

def release_assets():
    doc = json.loads(curl(f"https://api.github.com/repos/{REPO}/releases/tags/{TAG}"))
    if doc.get("tag_name") != TAG or doc.get("draft") or not doc.get("prerelease"):
        raise ValueError("Expected the verified Mac pilot prerelease")
    assets = {}
    for name in NAMES:
        matches = [a for a in doc["assets"] if a["name"] == name]
        if len(matches) != 1:
            raise ValueError(f"Missing verified package: {name}")
        a = matches[0]
        url = f"https://github.com/{REPO}/releases/download/{TAG}/{name}"
        digest = a.get("digest") or ""
        if (a.get("browser_download_url") != url or a.get("state") != "uploaded"
                or not re.fullmatch("sha256:[a-f0-9]{64}", digest)
                or not isinstance(a.get("size"), int) or not 0 < a["size"] < 500_000_000):
            raise ValueError(f"Invalid release asset metadata: {name}")
        assets[name] = (url, digest[7:], a["size"])
    return assets

def verify(path, digest, size):
    if not path.is_file() or path.is_symlink() or path.stat().st_size != size or sha(path) != digest:
        raise ValueError(f"Package verification failed: {path.name}")
    with path.open("rb") as f:
        if f.read(4) != b"xar!":
            raise ValueError(f"Not a macOS flat package: {path.name}")

def panel():
    return f'''{BEGIN}
<details id="rd-mac-pilot" hidden style="margin:12px 0">
  <summary>Mac automatic setup — experimental (unsigned installer)</summary>
  <p>For new installations only. These pilot installers use the official RustDesk {VERSION} application and attempt to configure our private server automatically. macOS may block an unsigned installer. If you see a warning or cannot install, use the official DMG above instead. Connection and first-launch behavior still need testing.</p>
  <div style="display:grid;gap:12px;margin:12px 0">
    <a href="/{DEST.name}/{NAMES[0]}" class="btn-download" download>Mac Intel — Automatic setup pilot</a>
    <a href="/{DEST.name}/{NAMES[1]}" class="btn-download" download>Mac Apple Silicon — Automatic setup pilot</a>
  </div>
</details>
<script>
fetch("/rustdesk-current/version.json",{{cache:"no-store"}}).then(r=>{{if(!r.ok)throw Error();return r.json();}}).then(d=>{{
  if(d.version==="{VERSION}") document.getElementById("rd-mac-pilot").hidden=false;
}}).catch(()=>{{}});
</script>
{END}'''

def main():
    if os.geteuid() != 0:
        raise ValueError("Run with sudo")
    if not INDEX.is_file() or INDEX.is_symlink() or not (STATE / "private").is_dir():
        raise ValueError("Expected existing RustDesk deployment")
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if json.loads(local("/rustdesk-current/version.json"))["version"] != VERSION:
            raise ValueError("Current stable version differs from the pilot; leave official downloads unchanged")
        original = INDEX.read_bytes()
        text = original.decode()
        if text.count(MANAGED_END) != 1:
            raise ValueError("Managed download section missing or ambiguous")
        if BEGIN in text or END in text:
            if text.count(BEGIN) != 1 or text.count(END) != 1:
                raise ValueError("Ambiguous pilot section")
            text = re.sub(re.escape(BEGIN)+r".*?"+re.escape(END), lambda _: panel(), text, count=1, flags=re.S)
        else:
            text = text.replace(MANAGED_END, MANAGED_END+"\n"+panel(), 1)
        assets = release_assets()
        mode = INDEX.stat().st_mode & 0o777
        owner = INDEX.stat()
        backup = Path(tempfile.mkdtemp(prefix="mac-pilot-backup-", dir=STATE/"private"))
        atomic(backup/"index.html", original, 0o600)
        created = False
        modified = False
        stage = Path(tempfile.mkdtemp(prefix=".mac-pilot-stage-", dir=WEB.parent))
        try:
            if DEST.exists() or DEST.is_symlink():
                if not DEST.is_dir() or DEST.is_symlink():
                    raise ValueError("Unexpected existing publication directory")
                for name, (_, digest, size) in assets.items():
                    verify(DEST/name, digest, size)
            else:
                for name, (url, digest, size) in assets.items():
                    curl(url, "--output", str(stage/name))
                    verify(stage/name, digest, size)
                    (stage/name).chmod(0o644)
                stage.chmod(0o755)
                os.rename(stage, DEST)
                created = True
            for name, (_, digest, size) in assets.items():
                with tempfile.TemporaryDirectory(dir=STATE/"private") as td:
                    p = Path(td)/name
                    local(f"/{DEST.name}/{name}", "--output", str(p))
                    verify(p, digest, size)
            if text.encode() != original:
                atomic(INDEX, text.encode(), mode, owner)
                modified = True
            served = local("/").decode()
            if BEGIN not in served or not all(f"/{DEST.name}/{n}" in served for n in NAMES):
                raise ValueError("Published page did not verify")
            print("Verified both unsigned Mac pilot packages and their Nginx download links.")
            print("Original DMGs, updater and RustDesk services were not modified.")
            print("Pilot links hide automatically when the stable release changes.")
            print("Backup:", backup)
        except Exception:
            if modified:
                atomic(INDEX, original, mode, owner)
            if created:
                shutil.rmtree(DEST)
            raise
        finally:
            if stage.exists():
                shutil.rmtree(stage)
if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"Download or verification unavailable; website unchanged or restored. {e}")
    except Exception as e:
        sys.exit(f"ERROR: {e}")
