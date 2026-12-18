"""Exercise an installed npm package without touching normal host settings."""

import argparse
import json
import os
import signal
import subprocess
import tempfile
import urllib.request
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def stop_fixture(pid, *, tree=False):
    """Stop only a PID owned by this fixture and wait for Windows file handles."""
    if os.name == "nt":
        import _winapi

        try:
            # hold the original process handle while terminating/waiting;
            # never stop processes by executable name or a wildcard.
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 1, False, pid)
        except OSError as error:
            if error.winerror == 87:  # process already exited
                return
            raise
        try:
            if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0:
                return
            if tree:
                tool = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/taskkill.exe"
                subprocess.run([str(tool), "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
            else:
                _winapi.TerminateProcess(handle, 1)
            if _winapi.WaitForSingleObject(handle, 10000) != _winapi.WAIT_OBJECT_0:
                raise TimeoutError("fixture process did not stop")
        finally:
            _winapi.CloseHandle(handle)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def cleanup_daemons(root):
    for file in (root / "state/native").glob("*/pid"):
        stop_fixture(int(file.read_text(encoding="utf-8")))


def remove_fixture(root):
    import shutil

    # Windows releases a stopped child's file handles asynchronously. Retry only
    # sharing violations inside the directory created by this fixture.
    deadline = time.monotonic() + 10
    while True:
        try:
            shutil.rmtree(root)
            return
        except OSError as error:
            if os.name != "nt" or error.winerror not in (32, 145) or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)

def main():
    p = argparse.ArgumentParser()
    p.add_argument("cli")
    p.add_argument("--node-entry", action="store_true")
    p.add_argument("--hosts", default="claude,codex,pi,dsh")
    a = p.parse_args()
    command = ["node", a.cli] if a.node_entry else [a.cli]
    folder = tempfile.mkdtemp(prefix="afu-package-check-")
    root = Path(folder)
    env = {**os.environ, "AFU_STATE_DIR": str(root / "state")}

    def run(*args):
        result = subprocess.run(
            [*command, *args], env=env, capture_output=True, text=True, timeout=240
        )
        if result.returncode:
            raise RuntimeError(f"command failed: {args[0]} (output omitted)")
        return json.loads(result.stdout)

    try:
        first = run("status", "--json")
        assert not first["sessions"]
        for host in a.hosts.split(","):
            config = (
                ["--config-dir", str(root / host)]
                if host in ("claude", "codex")
                else []
            )
            options = (
                ["--no-autostart", "--upstream", "http://127.0.0.1:9"] if config else []
            )
            assert run("install", host, *config, *options).get("installed")
            s = run("status", host, *config, "--json")["installations"][0]
            assert s["installed"]
            if config:
                assert s["healthy"] and s["running"]["build"] == first["disk"]["build"]
                assert run("upgrade", host, *config, *options)["upgraded"]
                upgraded=run("status",host,*config,"--json")["installations"][0]
                assert upgraded["healthy"] and upgraded["running"]["pid"] != s["running"]["pid"]
            run("remove", host, *config)
            assert not run("status", host, *config, "--json")["installations"][0][
                "installed"
            ]
        panel=subprocess.Popen([*command,'ui','--no-open'],env=env,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        try:
            with ThreadPoolExecutor(max_workers=1) as reader:
                pending = reader.submit(panel.stdout.readline)
                try:
                    line=pending.result(timeout=30).strip()
                except TimeoutError:
                    stop_fixture(panel.pid, tree=True)
                    raise TimeoutError("dashboard did not become ready") from None
            link=line.split(': ',1)[1]
            origin,token=link.split('#',1)
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            request=urllib.request.Request(origin+'api/snapshot',headers={'Authorization':'Bearer '+token})
            with opener.open(request,timeout=5) as response: assert json.load(response)['disk']['build']==first['disk']['build']
            with opener.open(origin,timeout=5) as response: assert 'app.js' in response.read().decode()
        finally:
            if os.name == "nt":
                stop_fixture(panel.pid, tree=True)
            elif panel.poll() is None:
                panel.terminate()
            panel.wait(timeout=10)
            panel.stdout.close()
        result = {"package": "passed", "hosts": a.hosts.split(","), "build": first["disk"]["build"]}
    finally:
        cleanup_daemons(root)
        remove_fixture(root)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
