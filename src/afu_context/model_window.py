"""Read declared model limits from the same provider; never infer from a model name."""
import asyncio
import hashlib
import json
import time
from urllib.parse import quote
from aiohttp import ClientTimeout


def declared_window(payload, model):
    rows = payload.get("data", payload.get("models", [payload])) if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        return None
    values = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("id", row.get("slug")) != model:
            continue
        for field in ("context_window", "context_window_size", "max_input_tokens"):
            value = row.get(field)
            if type(value) is int and 1 <= value <= 1_000_000_000:
                values.add(value)
    return values.pop() if len(values) == 1 else None


CATALOG_LIMIT = 4 * 1024 * 1024
# Headers the provider needs to answer its own model catalog for this account.
CATALOG_HEADERS = {"authorization", "x-api-key", "anthropic-version", "anthropic-beta",
                   "chatgpt-account-id", "openai-organization", "openai-project",
                   "version", "originator", "user-agent"}


class ModelWindows:
    def __init__(self, host_catalog=None, host_windows=None, host_session_windows=None):
        self.records = {}
        # Windows the host itself reported (Claude Code's status line input),
        # a callable returning {model id: window}; checked before the network.
        self.host_windows = host_windows
        # The same, per host session ({session tag: {"model", "window"}}): a
        # request is matched by its session id, whatever its model is named.
        self.host_session_windows = host_session_windows
        # Per session: the status line model last paired with a request model.
        self.pairs = {}
        # Model catalogs seen on the host's own /models calls through the
        # gateway (Codex fetches it at startup); keyed by model id.
        self.observed = {}
        self.client_version = None
        # The host's own cached copy of the provider catalog (Codex keeps
        # models_cache.json); read-only, used when the network catalog is slow.
        self.host_catalog = host_catalog
        self.host_catalog_mtime = None

    def load_host_catalog(self):
        # A callable is resolved on use: the install receipt naming the host
        # directory is written after the gateway has started.
        path = self.host_catalog() if callable(self.host_catalog) else self.host_catalog
        if path is None:
            return
        try:
            stat = path.stat()
            if stat.st_mtime_ns == self.host_catalog_mtime or stat.st_size > CATALOG_LIMIT:
                return
            self.host_catalog_mtime = stat.st_mtime_ns
            catalog = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return
        if isinstance(catalog, dict):
            version = catalog.get("client_version")
            if isinstance(version, str) and not self.client_version:
                self.observe_catalog({}, "client_version=" + version)
        self.observe_catalog(catalog)

    def observe_catalog(self, payload, query=""):
        """Remember windows from a catalog the host itself requested."""
        for part in query.split("&"):
            name, _, value = part.partition("=")
            if name == "client_version" and value and len(value) <= 40:
                self.client_version = value
        rows = payload.get("data", payload.get("models")) if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            model = row.get("id", row.get("slug"))
            window = declared_window({"models": [row]}, model) if isinstance(model, str) else None
            if window:
                if model not in self.observed and len(self.observed) >= 256:
                    self.observed.pop(next(iter(self.observed)))
                self.observed[model] = window

    def session_window(self, model, session):
        """The window the host showed for this session's current model, or None.

        The status line and the request may name one model differently
        ("x[1m]" and "x"), so names are not compared. What is checked is a
        switch: the request model is paired with the status line model the
        first time; if the request model then changes while the status line
        still shows the old one, the host has not refreshed it yet and the
        record is not used until it does.
        """
        if not session or not callable(self.host_session_windows):
            return None
        try:
            record = (self.host_session_windows() or {}).get(hashlib.sha256(session.encode()).hexdigest()[:16])
        except Exception:  # noqa: BLE001 -- a bad record never blocks chat.
            return None
        if not isinstance(record, dict) or type(record.get("window")) is not int or record["window"] <= 0:
            return None
        shown = record.get("model")
        paired = self.pairs.get(session)
        if paired is not None and paired[0] == shown and paired[1] != model:
            return None
        if paired != (shown, model):
            if session not in self.pairs and len(self.pairs) >= 256:
                self.pairs.pop(next(iter(self.pairs)))
            self.pairs[session] = (shown, model)
        return record["window"]

    def reported(self, model, session=""):
        window = self.session_window(model, session)
        if window:
            return window
        if not callable(self.host_windows):
            return None
        try:
            windows = self.host_windows() or {}
        except Exception:  # noqa: BLE001 -- a bad record never blocks chat.
            return None
        window = windows.get(model)
        if window is None:
            # Claude Code's status line names a model "opus[1m]", while the
            # request carries "opus" (the window rides on a beta header), or
            # the other way round. Match on the id without the bracket; if
            # several variants are recorded, the smallest window is the one
            # that never lets a request overflow.
            base = model.split("[", 1)[0]
            variants = [w for k, w in windows.items() if k.split("[", 1)[0] == base and type(w) is int and w > 0]
            window = min(variants) if variants else None
        return window if type(window) is int and window > 0 else None

    def known(self, model, session=""):
        """Window already known without any network request (catalog cache)."""
        reported = self.reported(model, session)
        if reported:
            return reported
        window = self.observed.get(model)
        if not window:
            self.load_host_catalog()
            window = self.observed.get(model)
        return window

    async def resolve(self, key, model, protocol, upstream, headers, client, session=""):
        # The host's own per-session report is read every time (a model
        # switch changes it); it is never cached with the lookups below.
        window = self.session_window(model, session)
        if window:
            return window
        previous = self.records.get(key)
        if previous and previous["expires"] > time.monotonic():
            return previous.get("context_window")
        window = self.reported(model)
        status = "host_reported"
        if not window:
            status = "provider_declared"
            window = self.observed.get(model)
        if not window:
            self.load_host_catalog()
            window = self.observed.get(model)
        if window:
            self.records[key] = {"context_window": window, "status": status, "expires": time.monotonic() + 300}
            return window
        try:
            # only the already configured provider receives its own auth;
            # no redirects or URLs taken from provider response bodies.
            path = "/v1/models/" + quote(model, safe="") if protocol == "messages" else "/models"
            if protocol != "messages" and self.client_version:
                # The ChatGPT Codex catalog answers only with the client version;
                # it is large and slow (~25s), which is fine off the chat path.
                path += "?client_version=" + quote(self.client_version, safe="")
            auth = {k:v for k,v in headers.items() if k.lower() in CATALOG_HEADERS}
            async with client.get(upstream+path, headers=auth, allow_redirects=False, timeout=ClientTimeout(total=60)) as response:
                if response.status == 200:
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        data.extend(chunk)
                        if len(data) > CATALOG_LIMIT:
                            raise ValueError("model catalog too large")
                    catalog = json.loads(data)
                    window = declared_window(catalog, model)
                    self.observe_catalog(catalog)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        if key not in self.records and len(self.records) >= 64:
            self.records.pop(next(iter(self.records)))
        self.records[key] = {"context_window":window,"status":"provider_declared" if window else "manual_window_required", "expires":time.monotonic()+(300 if window else 60)}
        return window
