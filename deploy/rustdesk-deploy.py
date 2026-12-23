#!/usr/bin/env python3
"""Shearer Technical official RustDesk download manager.
Run as root: install (private staging), status, publish-guided, update, rollback, fix-instructions.
publish-guided is opt-in: Macs require a configuration import after installation.
No RustDesk server, Nginx, or router configuration is changed.
"""
import base64
import fcntl
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from urllib.parse import quote

HOST = "shearertech.duckdns.org"
KEY = "aCGU1H16gIx8BTQRhku0XK6C6JjlHYoNUXmvDP8BP3Y="
WEB = Path("/var/www/support")
STATE = Path("/var/lib/rustdesk-client-update")
BIN = Path("/usr/local/bin/rustdesk-client-update")
UNITS = Path("/etc/systemd/system")
SERVICE = "rustdesk-client-update"
FILENAME = f"rustdesk-host={HOST},key={KEY},.exe"
CURRENT = WEB / "rustdesk-current"
OLD = WEB / FILENAME
INDEX = WEB / "index.html"
API = "https://api.github.com/repos/rustdesk/rustdesk/releases/latest"
PLATFORMS = {
    "windows-x64": ("x86_64.exe", FILENAME, "Windows — Intel / AMD (64-bit)"),
    "windows-arm64": ("aarch64.exe", FILENAME, "Windows — ARM64"),
    "mac-intel": ("x86_64.dmg", "RustDesk-Intel.dmg", "macOS — Intel"),
    "mac-apple": ("aarch64.dmg", "RustDesk-Apple-Silicon.dmg", "macOS — Apple Silicon"),
}
MARK = "<!-- rustdesk-client-update:start -->"
END = "<!-- rustdesk-client-update:end -->"
MAC_SETUP_OLD = "Install the downloaded RustDesk app in Applications and open it. In RustDesk, go to Settings, then Network, unlock the settings, and choose Import Server Config. Copy the configuration below first, then apply it. Approve only the macOS permissions needed for your support session."
MAC_SETUP = "Install the downloaded RustDesk app in Applications and open it. Click Copy server configuration below. In RustDesk, open Settings, then Network. Click Unlock Network Settings if shown, then click ID/Relay Server. In the upper-right corner of the dialog, click the clipboard (paste) icon (Import server config). Click OK, then return to the RustDesk home screen. Approve only the macOS permissions needed for your support session."

def run(*args, **kw):
    return subprocess.run(args, check=True, **kw)

def curl(url, *args):
    return run("curl", "--fail", "--silent", "--show-error", "--location",
               "--proto", "=https,http", "--proto-redir", "=https",
               "--connect-timeout", "15", "--max-time", "900",
               "--retry", "2", "--user-agent", "ShearerTech-RustDesk-Updater/1",
               *args, url, stdout=subprocess.PIPE).stdout

def atomic(path, data, mode=0o644):
    owner = path.stat() if path.is_file() and not path.is_symlink() else None
    fd, name = tempfile.mkstemp(prefix=".rd-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if owner and os.geteuid() == 0:
            os.chown(name, owner.st_uid, owner.st_gid)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def link(path, target):
    tmp = path.parent / (".rd-link-" + os.urandom(8).hex())
    try:
        tmp.symlink_to(target)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

def dump(path, value, mode=0o644):
    atomic(path, (json.dumps(value, indent=2) + "\n").encode(), mode)

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def check_format(path, platform):
    with path.open("rb") as f:
        if platform.startswith("windows"):
            if f.read(2) != b"MZ":
                raise ValueError("Not a Windows executable")
            f.seek(0x3c)
            off = struct.unpack("<I", f.read(4))[0]
            f.seek(off)
            if f.read(4) != b"PE\0\0":
                raise ValueError("Invalid PE signature")
            machine = struct.unpack("<H", f.read(2))[0]
            if machine != (0x8664 if platform == "windows-x64" else 0xaa64):
                raise ValueError("Wrong Windows processor architecture")
        else:
            f.seek(-512, os.SEEK_END)
            if f.read(4) != b"koly":
                raise ValueError("Invalid Apple UDIF disk image trailer")

def get_release():
    d = json.loads(curl(API, "-H", "Accept: application/vnd.github+json"))
    tag = d["tag_name"]
    if d.get("draft") or d.get("prerelease") or not re.fullmatch(r"\d+\.\d+\.\d+", tag):
        raise ValueError("Not an expected stable release: " + str(tag))
    assets = {}
    for platform, (suffix, _, _) in PLATFORMS.items():
        name = f"rustdesk-{tag}-{suffix}"
        matches = [a for a in d["assets"] if a["name"] == name]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous asset: " + name)
        a = matches[0]
        expected_url = f"https://github.com/rustdesk/rustdesk/releases/download/{tag}/{name}"
        if a["browser_download_url"] != expected_url or a.get("state") != "uploaded":
            raise ValueError("Unexpected source: " + name)
        digest = a.get("digest") or ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("Official GitHub SHA-256 missing: " + name)
        if not 1_000_000 < a["size"] < 500_000_000:
            raise ValueError("Unexpected asset size: " + name)
        assets[platform] = {"name": name, "url": expected_url,
                            "sha256": digest[7:], "size": a["size"]}
    return {"version": tag, "assets": assets}

def config_string():
    value = {"key": KEY, "host": HOST, "api": "", "relay": ""}
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")[::-1]

def validate_release(directory, meta):
    if json.loads((directory / "version.json").read_text()) != meta:
        raise ValueError("Release manifest does not match")
    for platform, a in meta["assets"].items():
        p = directory / platform / PLATFORMS[platform][1]
        if not p.is_file() or p.stat().st_size != a["size"] or sha(p) != a["sha256"]:
            raise ValueError("Stored installer failed size/hash verification: " + platform)
        check_format(p, platform)

def stage():
    meta = get_release()
    token = meta["version"] + "-" + hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()[:12]
    target = STATE / "releases" / token
    if target.exists():
        validate_release(target, meta)
        print("Already verified:", target, flush=True)
    else:
        tmp = Path(tempfile.mkdtemp(prefix="stage-", dir=STATE / "private"))
        try:
            for platform, a in meta["assets"].items():
                directory = tmp / platform
                directory.mkdir(mode=0o755)
                p = directory / PLATFORMS[platform][1]
                curl(a["url"], "--output", str(p))
                if p.stat().st_size != a["size"] or sha(p) != a["sha256"]:
                    raise ValueError("Download size/hash mismatch: " + platform)
                check_format(p, platform)
                p.chmod(0o644)
                print("Verified", platform, a["name"], flush=True)
            dump(tmp / "version.json", meta)
            validate_release(tmp, meta)
            # Release stays inaccessible via HTTP until the public symlink exists.
            tmp.chmod(0o755)
            tmp.rename(target)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
    dump(STATE / "staged.json", {"path": str(target)}, 0o600)
    return target, meta

def href(platform):
    return "/rustdesk-current/" + platform + "/" + quote(PLATFORMS[platform][1])

def section():
    buttons = "\n".join(
        f'<a href="{href(p)}" class="btn-download" data-rd-platform="{p}" download="{html.escape(name, quote=True)}">{html.escape(label)} — Download</a>'
        for p, (_, name, label) in PLATFORMS.items()
    )
    cfg = html.escape(config_string(), quote=True)
    return f'''{MARK}
<div id="rd-downloads" style="display:grid;gap:12px;margin:12px 0">
{buttons}
</div>
<p class="file-meta" id="rd-version">Official RustDesk stable release</p>
<p class="file-meta" id="rd-recommendation" aria-live="polite"></p>
<details style="margin:12px 0">
  <summary>Mac setup — one-time configuration required</summary>
  <p>Not sure which Mac download? Choose Apple menu → About This Mac. If it lists an Apple chip, choose Apple Silicon; if it lists an Intel processor, choose Intel.</p>
  <p>{MAC_SETUP}</p>
  <label for="rd-config">Server configuration (public)</label>
  <input id="rd-config" type="text" readonly value="{cfg}" style="width:100%;box-sizing:border-box">
  <button type="button" id="rd-copy">Copy server configuration</button>
  <p id="rd-copy-result" aria-live="polite"></p>
  <p>If import is unavailable, enter ID Server: {HOST} and Key: {KEY}. Leave API and Relay blank.</p>
</details>
<script>
(function() {{
  var field=document.getElementById("rd-config");
  document.getElementById("rd-copy").addEventListener("click",async function(){{
    field.select(); field.setSelectionRange(0,field.value.length);
    var out=document.getElementById("rd-copy-result");
    try {{await navigator.clipboard.writeText(field.value);out.textContent="Copied. Import this in RustDesk.";}}
    catch(e){{out.textContent="Configuration selected. Use Copy on your keyboard."}}
  }});
  fetch("/rustdesk-current/version.json",{{cache:"no-store"}}).then(r=>{{if(!r.ok)throw Error();return r.json();}}).then(d=>{{
    document.getElementById("rd-version").textContent="Official RustDesk "+d.version;
  }}).catch(()=>{{}});
  var ua=navigator.userAgentData;
  function recommend(p) {{
    var a=document.querySelector('[data-rd-platform="'+p+'"]');
    if(!a)return;
    a.style.outline="3px solid currentColor";
    document.getElementById("rd-recommendation").textContent="Recommended for this device: "+a.textContent;
  }}
  if(ua && ua.getHighEntropyValues) {{
    ua.getHighEntropyValues(["architecture","bitness","platform","wow64"]).then(v=>{{
      if(v.platform==="Windows" && v.bitness==="64" && !v.wow64) {{
        if(v.architecture==="arm")recommend("windows-arm64");
        else if(v.architecture==="x86")recommend("windows-x64");
      }}
      // Mac browsers often report Intel even on Apple Silicon. Do not guess.
    }}).catch(()=>{{}});
  }}
}})();
</script>
{END}'''

def page_update(original):
    if MARK in original:
        if original.count(MARK) != 1 or original.count(END) != 1:
            raise ValueError("Ambiguous managed website section")
        return re.sub(re.escape(MARK)+r".*?"+re.escape(END), lambda _: section(), original, count=1, flags=re.S)
    pattern = r'<a\b[^>]*\bhref=["\']'+re.escape(FILENAME)+r'["\'][^>]*>.*?</a>\s*<p\b[^>]*\bclass=["\']file-meta["\'][^>]*>.*?</p>'
    result, n = re.subn(pattern, lambda _: section(), original, flags=re.S|re.I)
    if n != 1:
        raise ValueError("Existing download anchor/footer not matched exactly; website unchanged")
    return result

def local_get(path, *args):
    return curl("http://127.0.0.1" + path, "--max-redirs", "0", "-H", "Host: support.shearertech.com", *args)

def http_check(directory, meta):
    got = json.loads(local_get("/rustdesk-current/version.json"))
    if got != meta:
        raise ValueError("Nginx served the wrong release manifest")
    for p in PLATFORMS:
        # Verify actual HTTP response bytes, not merely that a URL returns 200.
        data = local_get(href(p))
        a = meta["assets"][p]
        if len(data) != a["size"] or hashlib.sha256(data).hexdigest() != a["sha256"]:
            raise ValueError("Nginx served incorrect bytes for " + p)
    print("Verified all four downloads through local Nginx", flush=True)

def current_target():
    if CURRENT.is_symlink():
        p = CURRENT.resolve()
        if p.parent != STATE / "releases":
            raise ValueError("Unexpected public symlink target")
        return p
    if CURRENT.exists():
        raise ValueError("Public path already exists and is not a managed symlink")
    return None

def publish(target, meta):
    validate_release(target, meta)
    previous = current_target()
    if previous == target:
        print("Already published:", meta["version"], flush=True)
        return
    if previous:
        oldversion = json.loads((previous / "version.json").read_text())["version"]
        if tuple(map(int, meta["version"].split("."))) < tuple(map(int, oldversion.split("."))):
            raise ValueError("Refusing upstream version downgrade")
    original = INDEX.read_bytes()
    replacement = page_update(original.decode()).encode()
    original_mode = INDEX.stat().st_mode & 0o777
    initial = not (STATE / "original-index.html").exists()
    if initial:
        if OLD.is_symlink() or not OLD.is_file():
            raise ValueError("Expected original legacy EXE to be a regular file")
        atomic(STATE / "original-windows.exe", OLD.read_bytes(), 0o600)
        atomic(STATE / "original-index.html", original, 0o600)
    old_link = os.readlink(OLD) if OLD.is_symlink() else None
    if old_link and old_link != "rustdesk-current/windows-x64/" + FILENAME:
        raise ValueError("Unexpected legacy download symlink")
    try:
        link(CURRENT, target)
        http_check(target, meta)
        link(OLD, "rustdesk-current/windows-x64/" + FILENAME)
        atomic(INDEX, replacement, original_mode)
        served_page = local_get("/").decode()
        if MARK not in served_page or any(href(p) not in served_page for p in PLATFORMS):
            raise ValueError("Nginx did not return all four download links")
        oldbytes = local_get("/" + quote(FILENAME))
        if hashlib.sha256(oldbytes).hexdigest() != meta["assets"]["windows-x64"]["sha256"]:
            raise ValueError("Existing direct download link is not serving current client")
        dump(STATE / "previous.json", {"path": str(previous) if previous else None}, 0o600)
    except Exception:
        atomic(INDEX, original, original_mode)
        if old_link:
            link(OLD, old_link)
        else:
            atomic(OLD, (STATE / "original-windows.exe").read_bytes())
        if previous:
            link(CURRENT, previous)
        else:
            CURRENT.unlink(missing_ok=True)
        raise
    print("Published", meta["version"], flush=True)

def prune():
    keep = {current_target()}
    for n in ("staged.json", "previous.json"):
        p = STATE / n
        if p.exists():
            value = json.loads(p.read_text()).get("path")
            if value:
                keep.add(Path(value))
    for d in (STATE / "releases").iterdir():
        if d.is_dir() and not d.is_symlink() and d not in keep:
            shutil.rmtree(d)

def update():
    target, meta = stage()
    if (STATE / "guided-enabled").exists():
        publish(target, meta)
    else:
        print("STAGED ONLY: no website changes. Mac setup requires explicit approval.", flush=True)
    prune()

def rollback():
    if not (STATE / "previous.json").exists() or not current_target():
        raise ValueError("No published rollback available")
    previous = json.loads((STATE / "previous.json").read_text())["path"]
    active = current_target()
    (STATE / "guided-enabled").unlink(missing_ok=True)
    if previous:
        target = Path(previous)
        meta = json.loads((target / "version.json").read_text())
        validate_release(target, meta)
        link(CURRENT, target)
        try:
            http_check(target, meta)
        except Exception:
            link(CURRENT, active)
            raise
        dump(STATE / "previous.json", {"path": str(active)}, 0o600)
    else:
        # Preserve unrelated edits made after deployment by replacing only our block.
        page = INDEX.read_text()
        original = (STATE / "original-index.html").read_text()
        pattern = r'<a\b[^>]*\bhref=["\']'+re.escape(FILENAME)+r'["\'][^>]*>.*?</a>\s*<p\b[^>]*\bclass=["\']file-meta["\'][^>]*>.*?</p>'
        m = re.search(pattern, original, re.S|re.I)
        if not m or page.count(MARK) != 1 or page.count(END) != 1:
            raise ValueError("Cannot safely restore original download section")
        restored = re.sub(re.escape(MARK)+r".*?"+re.escape(END), lambda _: m.group(), page, count=1, flags=re.S)
        atomic(OLD, (STATE / "original-windows.exe").read_bytes())
        atomic(INDEX, restored.encode(), INDEX.stat().st_mode & 0o777)
        CURRENT.unlink()
    print("Rolled back; automatic publishing paused. Timer still stages updates.")

def fix_instructions():
    """Update only the Mac instructions and installed updater, under the normal lock."""
    if not current_target() or not INDEX.is_file() or not BIN.is_file():
        raise ValueError("Expected existing published RustDesk deployment")
    if INDEX.is_symlink() or BIN.is_symlink():
        raise ValueError("Unexpected symlink for website or updater")
    page = INDEX.read_bytes()
    script = BIN.read_bytes()
    replacement_script = Path(__file__).read_bytes()
    compile(replacement_script, str(BIN), "exec")
    if script != replacement_script and hashlib.sha256(script).hexdigest() != "5af2e6ad3b7103754cdb59b348a325dd3181fefb6583a02fea0cf5e78c809d90":
        raise ValueError("Installed updater differs from the known original; no changes made")
    original = page.decode()
    if original.count(MARK) != 1 or original.count(END) != 1 or any(href(p) not in original for p in PLATFORMS):
        raise ValueError("Expected managed website section with all four download links")
    before, rest = original.split(MARK, 1)
    block, after = rest.split(END, 1)
    if block.count(MAC_SETUP_OLD) == 1 and MAC_SETUP not in block:
        block = block.replace(MAC_SETUP_OLD, MAC_SETUP, 1)
    elif block.count(MAC_SETUP) != 1 or MAC_SETUP_OLD in block:
        raise ValueError("Unexpected Mac setup wording; no changes made")
    replacement_page = (before + MARK + block + END + after).encode()
    page_mode = INDEX.stat().st_mode & 0o777
    script_mode = BIN.stat().st_mode & 0o777
    backup = None
    changed = replacement_page != page or replacement_script != script
    if changed:
        backup = Path(tempfile.mkdtemp(prefix="instructions-backup-", dir=STATE / "private"))
        atomic(backup / "index.html", page, 0o600)
        atomic(backup / "rustdesk-client-update", script, 0o600)
    try:
        if replacement_script != script:
            atomic(BIN, replacement_script, script_mode)
        if replacement_page != page:
            atomic(INDEX, replacement_page, page_mode)
        served = local_get("/").decode()
        if MAC_SETUP not in served or MAC_SETUP_OLD in served or any(href(p) not in served for p in PLATFORMS):
            raise ValueError("Nginx verification failed: instructions or download links missing")
        if BIN.read_bytes() != replacement_script:
            raise ValueError("Updater verification failed")
    except Exception:
        if changed:
            atomic(BIN, script, script_mode)
            atomic(INDEX, page, page_mode)
        raise
    if backup:
        print("Backup saved:", backup, flush=True)
    print("Verified: Mac instructions corrected in live Nginx page and automatic updater.", flush=True)
    print("All four download links preserved. RustDesk services and timer unchanged.", flush=True)


def install():
    if not INDEX.is_file() or not OLD.is_file():
        raise ValueError("Expected support website/files are missing")
    if Path("/var/lib/rustdesk-server/id_ed25519.pub").read_text().strip() != KEY:
        raise ValueError("Server public key differs from the configured key")
    page_update(INDEX.read_text())  # fail before installs if HTML is unexpected
    atomic(BIN, Path(__file__).read_bytes(), 0o755)
    service = f"""[Unit]
Description=Stage or publish official RustDesk installers
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
ExecStart={BIN} update
UMask=0022
TimeoutStartSec=45min
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths={STATE} {WEB}
"""
    timer = f"""[Unit]
Description=Check stable RustDesk releases daily
[Timer]
OnCalendar=*-*-* 12:00:00 America/New_York
Persistent=true
Unit={SERVICE}.service
[Install]
WantedBy=timers.target
"""
    atomic(UNITS / (SERVICE+".service"), service.encode())
    atomic(UNITS / (SERVICE+".timer"), timer.encode())
    run("systemctl", "daemon-reload")
    # First run directly under the existing lock, before scheduling.
    update()
    run("systemctl", "enable", "--now", SERVICE+".timer")
    print("Daily timer enabled; inspect with systemctl list-timers", flush=True)

def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("install","update","publish-guided","status","rollback","fix-instructions"):
        raise SystemExit(__doc__)
    if os.geteuid() != 0:
        raise SystemExit("Run this command with sudo.")
    STATE.mkdir(mode=0o711, exist_ok=True)
    (STATE/"private").mkdir(mode=0o700, exist_ok=True)
    (STATE/"releases").mkdir(mode=0o711, exist_ok=True)
    with (STATE/"lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cmd = sys.argv[1]
        if cmd == "install":
            install()
        elif cmd == "update":
            update()
        elif cmd == "publish-guided":
            # Explicit acceptance of Mac guided import and initial clean-client testing.
            target = Path(json.loads((STATE/"staged.json").read_text())["path"])
            meta = json.loads((target/"version.json").read_text())
            publish(target, meta)
            atomic(STATE/"guided-enabled", b"yes\n", 0o600)
            prune()
            print("Automatic publication enabled for future verified stable releases.")
        elif cmd == "fix-instructions":
            fix_instructions()
        elif cmd == "rollback":
            rollback()
        else:
            print("Active:", current_target())
            print("Staged:", (STATE/"staged.json").read_text() if (STATE/"staged.json").exists() else "None")
            print("Automatic publication:", (STATE/"guided-enabled").exists())
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("ERROR:", e, file=sys.stderr, flush=True)
        sys.exit(1)
