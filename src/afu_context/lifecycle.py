"""Conservative POSIX client leases and retired native gateway cleanup."""
import asyncio
import hashlib
import os
import subprocess
import time
from pathlib import Path


def process_identity(pid):
    if os.name != 'posix' or type(pid) is not int or pid <= 0:
        return None
    try:
        # fixed ps arguments; PID never enters a shell command.
        # lstart is locale-formatted; hooks and launchd run with different locales.
        env = {**os.environ, 'LC_ALL': 'C', 'LANG': 'C'}
        value = subprocess.check_output(['ps','-p',str(pid),'-o','ppid=','-o','lstart=','-o','comm='],text=True,timeout=2,env=env).strip().split(None, 6)
        if len(value) < 7:
            return None
        return {'pid':pid,'ppid':int(value[0]),'birth':' '.join(value[1:6]),'name':Path(value[6]).name}
    except subprocess.CalledProcessError:
        return False  # Confirmed absent, unlike permission/read errors.
    except (OSError,ValueError,subprocess.TimeoutExpired):
        return None


def register_hook_client(root):
    from .native_install import atomic, write
    pid = os.getppid()
    for _ in range(12):
        identity = process_identity(pid)
        if not identity:
            break
        if identity['name'].lower() in ('claude','codex'):
            file = root/'leases'/(hashlib.sha256(f"{pid}:{identity['birth']}".encode()).hexdigest()+'.json')
            write(file, identity)
            return
        pid = identity['ppid']
        if pid <= 1:
            break
    atomic(root/'untracked-client','client ancestry unavailable; retain gateway\n')


UNTRACKED_GRACE_SECONDS = 3600


def lease_state(root):
    from .native_install import read
    untracked = root/'untracked-client'
    if untracked.exists():
        # A request no tracked client accounted for. The client that sent it
        # keeps the gateway while it is plausibly still running; once nothing
        # has used the gateway for the grace period, it no longer blocks
        # retirement (otherwise an old generation never exits).
        try:
            if time.time() - untracked.stat().st_mtime < UNTRACKED_GRACE_SECONDS:
                return 'unknown'
        except OSError:
            return 'unknown'
    records = list((root/'leases').glob('*.json'))
    if not records:
        # A hook records a lease before its session starts, and any request
        # from an untracked client leaves untracked-client. Neither means no
        # client ever used this generation (for example one replaced by an
        # upgrade right after install); it holds nobody once retired.
        return 'released'
    for file in records:
        try:
            previous = read(file)
            current = process_identity(previous['pid'])
            if current is None:
                return 'unknown'
            if current and current['birth'] == previous['birth']:
                return 'active'
            if current and not str(previous.get('birth', '')).isascii():
                return 'unknown'  # Recorded by an older release under a non-C locale.
        except (OSError,ValueError,KeyError,TypeError):
            return 'unknown'
    return 'released'


class GatewayLifecycle:
    def __init__(self, root, stop, idle_seconds=300):
        self.root,self.stop,self.idle_seconds=root,stop,idle_seconds
        self.active=0
        self.last_activity=time.monotonic()
        self.proxy=None
        self.client_state=lease_state(root)
        self.lease_revision=None

    def refresh_clients(self):
        try:
            revision=(self.root/'leases').stat().st_mtime_ns
        except OSError:
            revision=0
        if revision!=self.lease_revision:
            self.client_state=lease_state(self.root)
            self.lease_revision=revision
        # A host hook may record a proxy this gateway was not started with.
        try:
            network=(self.root/'network-env.json').stat().st_mtime_ns
        except OSError:
            network=0
        if network!=getattr(self,'network_revision',None):
            from .native_install import apply_network
            apply_network(self.root)
            self.network_revision=network

    def health(self):
        return {'lifecycle_protocol':1,'active_requests':self.active,
                'summary_jobs':len(self.proxy.jobs) if self.proxy else 0,
                'client_lease':self.client_state,
                'retired':(self.root/'retired').exists()}

    def can_retire(self):
        return ((self.root/'retired').exists() and not (self.root/'upgrade-pending.json').exists()
                and self.active == 0 and not self.proxy.jobs
                and time.monotonic()-self.last_activity >= self.idle_seconds
                and lease_state(self.root)=='released')

    async def retire(self):
        from .native_install import lock
        if not self.can_retire():
            return False
        # Hooks hold the same lock while registering a lease and starting.
        # Never signal a PID read from a stale pidfile.
        try:
            with lock(self.root,'lifecycle.lock',blocking=False):
                return self.retire_locked()
        except BlockingIOError:
            return False

    def retire_locked(self):
        from .native_install import atomic
        from .native_service import disable
        if not self.can_retire():
            return False
        try:
            disable(self.root)
        except (OSError,ValueError,subprocess.SubprocessError):
            return False
        atomic(self.root/'retirement-complete','all tracked clients exited\n')
        self.stop.set()
        return True

    async def watch(self):
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(),10)
            except asyncio.TimeoutError:
                self.client_state = await asyncio.to_thread(lease_state,self.root)
                await self.retire()
