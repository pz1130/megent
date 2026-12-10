"""Parse pasted MCP JSON configs, extract secrets, pin npx/uvx/pipx versions, and hold short-lived PasteBook entries."""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from megent.harness.limits import (
    PASTE_RANDOM_ARG_MIN,
    PASTE_RANDOM_PATH_MIN,
    PASTE_TTL_S,
    RUNTIME_SEARCH,
)
from megent.net.fetch import Cred, FetchRefused, Policy, SafeFetch

SECRET_WORDS = (
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "auth",
    "bearer",
    "credential",
    "密钥",
    "令牌",
    "密码",
    "凭证",
)
TOKEN_PREFIXES = (
    "sk-",
    "ghp_",
    "gho_",
    "ghs_",
    "github_pat_",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "xox",
    "AKIA",
    "glpat-",
    "AIza",
)
URL_SECRET_PARAMS = frozenset({
    "key",
    "token",
    "secret",
    "sig",
    "signature",
    "access_token",
    "password",
    "api_key",
    "apikey",
    "auth",
    "client_secret",
})
CONTAINER_COMMANDS = frozenset({"docker", "podman", "container", "nerdctl", "orb", "colima", "finch"})

_SECRET_REF_RE = re.compile(r"\$\{secret:([A-Za-z0-9_.-]+)\}")
_BASE64_LONG_RE = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


@dataclass
class Secret:
    ref: str
    where: str  # 'env' | 'header' | 'arg' | 'url'
    value: str
    label: str


@dataclass
class PastedItem:
    name: str
    kind: str  # 'npm' | 'pypi' | 'command' | 'remote'
    package: str | None = None
    version: str | None = None
    bin: str | None = None
    argv: list[str] = field(default_factory=list)
    env_names: list[str] = field(default_factory=list)
    url: str | None = None
    remote_type: str | None = None
    header_names: list[str] = field(default_factory=list)
    secrets: list[Secret] = field(default_factory=list)
    refused: tuple[str, dict[str, Any]] | None = None
    warnings: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "package": self.package,
            "version": self.version,
            "bin": self.bin,
            "argv": list(self.argv),
            "env_names": list(self.env_names),
            "url": self.url,
            "remote_type": self.remote_type,
            "header_names": list(self.header_names),
            "secrets": [
                {"ref": s.ref, "where": s.where, "label": s.label, "masked": "••••"}
                for s in self.secrets
            ],
            "refused": {"key": self.refused[0], "params": self.refused[1]} if self.refused else None,
            "warnings": list(self.warnings),
        }


def default_which(name: str) -> str | None:
    home = Path.home()
    search_dirs: list[Path] = []
    for root in RUNTIME_SEARCH:
        search_dirs.append(home / root[2:] if root.startswith("~/") else Path(root))
    search_dirs.extend([Path("/usr/bin"), Path("/bin")])
    for d in search_dirs:
        cand = d / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def looks_random(s: str, min_len: int) -> bool:
    if len(s) < min_len:
        return False
    if any(ch.isspace() for ch in s):
        return False
    if s[0] in ("-", "/", "."):
        return False
    if "/" in s:
        return False
    has_lower = any("a" <= ch <= "z" for ch in s)
    has_upper = any("A" <= ch <= "Z" for ch in s)
    has_digit = any("0" <= ch <= "9" for ch in s)
    if (int(has_lower) + int(has_upper) + int(has_digit)) < 2:
        return False
    counts = Counter(s)
    n = len(s)
    entropy = -sum((c / n) * math.log2(c / n) for c in counts.values())
    return entropy >= 3.5


def substitute(text: str, values: Mapping[str, str]) -> str:
    def _repl(m: re.Match[str]) -> str:
        ref = m.group(1)
        if ref not in values:
            raise KeyError(ref)
        return str(values[ref])

    return _SECRET_REF_RE.sub(_repl, text)


def extract_url_secrets(url: str, *, start: int = 1) -> tuple[str, list[Secret]]:
    parts = urllib.parse.urlsplit(url)
    idx = start
    found: list[Secret] = []

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if userinfo:
            ref = f"ARG_{idx}"
            idx += 1
            found.append(Secret(ref=ref, where="url", value=userinfo, label="网址里的账号密码"))
            netloc = f"${{secret:{ref}}}@{hostport}"

    if parts.path:
        segs = parts.path.split("/")
        new_segs: list[str] = []
        for seg in segs:
            if seg and looks_random(seg, PASTE_RANDOM_PATH_MIN):
                ref = f"ARG_{idx}"
                idx += 1
                found.append(Secret(ref=ref, where="url", value=seg, label="网址路径里的随机串"))
                new_segs.append(f"${{secret:{ref}}}")
            else:
                new_segs.append(seg)
        new_path = "/".join(new_segs)
    else:
        new_path = ""

    if parts.query:
        q_parts = parts.query.split("&")
        new_q: list[str] = []
        for qp in q_parts:
            if "=" in qp:
                k, v = qp.split("=", 1)
                if k.lower() in URL_SECRET_PARAMS and v:
                    ref = f"ARG_{idx}"
                    idx += 1
                    found.append(Secret(ref=ref, where="url", value=v, label=f"网址里的 {k}"))
                    new_q.append(f"{k}=${{secret:{ref}}}")
                    continue
            new_q.append(qp)
        new_query = "&".join(new_q)
    else:
        new_query = ""

    out = f"{parts.scheme}://{netloc}{new_path}"
    if new_query:
        out += f"?{new_query}"
    if parts.fragment:
        out += f"#{parts.fragment}"
    return out, found


def _has_embedded_secret(arg: str) -> bool:
    candidates = [arg]
    if "=" in arg:
        _, val = arg.split("=", 1)
        candidates.append(val)
        if _BASE64_LONG_RE.fullmatch(val):
            return True
    for c in candidates:
        stripped = c.lstrip()
        if stripped.startswith(("{", "[")) and any(w in stripped.lower() for w in SECRET_WORDS):
            return True
    for p in TOKEN_PREFIXES:
        pos = arg.find(p)
        if pos > 0:
            return True
    return False


def extract_arg_secrets(
    args: list[str], *, start: int = 1
) -> tuple[list[str], list[Secret], tuple[str, dict[str, Any]] | None]:
    idx = start
    out: list[str] = []
    found: list[Secret] = []
    i = 0
    while i < len(args):
        arg = args[i]
        # 1) --name=value where name contains SECRET_WORDS
        if arg.startswith("-") and "=" in arg:
            opt, val = arg.split("=", 1)
            opt_name = opt.lstrip("-").lower()
            if val and any(w in opt_name for w in SECRET_WORDS):
                ref = f"ARG_{idx}"
                idx += 1
                found.append(Secret(ref=ref, where="arg", value=val, label=f"第 {i + 1} 个参数"))
                out.append(f"{opt}=${{secret:{ref}}}")
                i += 1
                continue

        # 2) --name value or -k value
        if arg.startswith("-") and "=" not in arg and i + 1 < len(args):
            opt_name = arg.lstrip("-").lower()
            if arg == "-k" or any(w in opt_name for w in SECRET_WORDS):
                val = args[i + 1]
                ref = f"ARG_{idx}"
                idx += 1
                found.append(Secret(ref=ref, where="arg", value=val, label=f"第 {i + 2} 个参数"))
                out.append(arg)
                out.append(f"${{secret:{ref}}}")
                i += 2
                continue

        # 3) standalone token prefix or random-looking string
        if any(arg.startswith(p) for p in TOKEN_PREFIXES) or looks_random(arg, PASTE_RANDOM_ARG_MIN):
            ref = f"ARG_{idx}"
            idx += 1
            found.append(Secret(ref=ref, where="arg", value=arg, label=f"第 {i + 1} 个参数"))
            out.append(f"${{secret:{ref}}}")
            i += 1
            continue

        # 4) URL arg
        if arg.startswith(("http://", "https://")):
            new_url, url_secs = extract_url_secrets(arg, start=idx)
            idx += len(url_secs)
            found.extend(url_secs)
            out.append(new_url)
            i += 1
            continue

        # 5) embedded secret refusal
        if _has_embedded_secret(arg):
            return out, found, ("connector.embedded_secret_refused", {"n": i + 1})

        out.append(arg)
        i += 1
    return out, found, None


def _split_npm_spec(spec: str) -> tuple[str, str | None]:
    if spec.startswith("@"):
        idx = spec.find("@", 1)
        if idx != -1:
            return spec[:idx], spec[idx + 1 :] or None
        return spec, None
    if "@" in spec:
        pkg, ver = spec.split("@", 1)
        return pkg, ver or None
    return spec, None


def _split_pypi_spec(spec: str) -> tuple[str, str | None]:
    if "==" in spec:
        pkg, ver = spec.split("==", 1)
        return pkg, ver or None
    if "@" in spec:
        pkg, ver = spec.split("@", 1)
        return pkg, ver or None
    return spec, None


def _parse_npx(raw_args: list[str]) -> tuple[str | None, str | None, str | None, list[str]]:
    args = list(raw_args)
    pkg_spec: str | None = None
    bin_name: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-y", "--yes", "--quiet", "-q"):
            i += 1
            continue
        if a in ("-p", "--package") and i + 1 < len(args):
            pkg_spec = args[i + 1]
            i += 2
            continue
        if a.startswith("--package="):
            pkg_spec = a.split("=", 1)[1]
            i += 1
            continue
        if pkg_spec is not None and bin_name is None and not a.startswith("-"):
            bin_name = a
            rest = args[i + 1 :]
            break
        if pkg_spec is None and not a.startswith("-"):
            pkg_spec = a
            rest = args[i + 1 :]
            break
        rest.append(a)
        i += 1
    if not pkg_spec:
        return None, None, None, rest
    pkg, ver = _split_npm_spec(pkg_spec)
    return pkg, ver, bin_name, rest


def _parse_uvx(raw_args: list[str], *, spec_flags: tuple[str, ...] = ("--from",)) -> tuple[str | None, str | None, str | None, list[str]]:
    args = list(raw_args)
    pkg_spec: str | None = None
    bin_name: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        matched_flag = False
        for flag in spec_flags:
            if a == flag and i + 1 < len(args):
                pkg_spec = args[i + 1]
                i += 2
                matched_flag = True
                break
            if a.startswith(f"{flag}="):
                pkg_spec = a.split("=", 1)[1]
                i += 1
                matched_flag = True
                break
        if matched_flag:
            continue
        if pkg_spec is not None and bin_name is None and not a.startswith("-"):
            bin_name = a
            rest = args[i + 1 :]
            break
        if pkg_spec is None and not a.startswith("-"):
            pkg_spec = a
            rest = args[i + 1 :]
            break
        rest.append(a)
        i += 1
    if not pkg_spec:
        return None, None, None, rest
    pkg, ver = _split_pypi_spec(pkg_spec)
    return pkg, ver, bin_name, rest


def _parse_one(name: str, cfg: dict[str, Any], which: Callable[[str], str | None]) -> PastedItem:
    if "url" in cfg and "command" not in cfg:
        raw_url = str(cfg["url"]).strip()
        clean_url, url_secs = extract_url_secrets(raw_url, start=1)
        raw_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else {}
        h_names: list[str] = []
        h_secs: list[Secret] = []
        for k, v in raw_headers.items():
            ks = str(k)
            h_names.append(ks)
            h_secs.append(Secret(ref=ks, where="header", value=str(v), label=f"请求头 {ks}"))
        rtype_raw = str(cfg.get("type") or "http").lower()
        rtype = "sse" if rtype_raw == "sse" else "http"
        warnings = ["connector.unofficial_warning"]
        if url_secs:
            warnings.append("connector.args_secret_hint")
        return PastedItem(
            name=name,
            kind="remote",
            url=clean_url,
            remote_type=rtype,
            header_names=h_names,
            secrets=[*url_secs, *h_secs],
            warnings=warnings,
        )

    if "command" not in cfg:
        raise ValueError("看不懂这段配置")

    cmd = str(cfg["command"]).strip()
    raw_args = [str(a) for a in (cfg.get("args") or [])]
    raw_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}

    env_names: list[str] = []
    env_secs: list[Secret] = []
    for k, v in raw_env.items():
        ks = str(k)
        env_names.append(ks)
        env_secs.append(Secret(ref=ks, where="env", value=str(v), label=f"环境变量 {ks}"))

    cmd_base = os.path.basename(cmd).lower()
    if cmd_base in ("cmd", "cmd.exe"):
        return PastedItem(name=name, kind="command", refused=("connector.windows_refused", {}))
    if cmd_base in CONTAINER_COMMANDS:
        return PastedItem(name=name, kind="command", refused=("connector.container_refused", {}))

    if cmd_base == "npx":
        pkg, ver, bin_name, rest = _parse_npx(raw_args)
        if not pkg:
            return PastedItem(name=name, kind="npm", refused=("connector.probe_failed", {"why": "npx 缺少包名"}))
        clean_args, arg_secs, refused = extract_arg_secrets(rest, start=1)
        warnings = ["connector.unofficial_warning"]
        if arg_secs:
            warnings.append("connector.args_secret_hint")
        return PastedItem(
            name=name,
            kind="npm",
            package=pkg,
            version=ver,
            bin=bin_name,
            argv=clean_args,
            env_names=env_names,
            secrets=[*env_secs, *arg_secs],
            refused=refused,
            warnings=warnings,
        )

    if cmd_base == "uvx" or (cmd_base == "pipx" and raw_args and raw_args[0] == "run"):
        sub_args = raw_args[1:] if cmd_base == "pipx" else raw_args
        flags = ("--spec", "--from") if cmd_base == "pipx" else ("--from",)
        pkg, ver, bin_name, rest = _parse_uvx(sub_args, spec_flags=flags)
        if not pkg:
            return PastedItem(name=name, kind="pypi", refused=("connector.probe_failed", {"why": f"{cmd_base} 缺少包名"}))
        clean_args, arg_secs, refused = extract_arg_secrets(rest, start=1)
        warnings = ["connector.unofficial_warning"]
        if arg_secs:
            warnings.append("connector.args_secret_hint")
        return PastedItem(
            name=name,
            kind="pypi",
            package=pkg,
            version=ver,
            bin=bin_name,
            argv=clean_args,
            env_names=env_names,
            secrets=[*env_secs, *arg_secs],
            refused=refused,
            warnings=warnings,
        )

    # Plain command
    abs_cmd: str | None = None
    if os.path.isabs(cmd) and os.path.isfile(cmd) and os.access(cmd, os.X_OK):
        abs_cmd = cmd
    else:
        abs_cmd = which(cmd) or which(cmd_base)
    if not abs_cmd:
        return PastedItem(
            name=name,
            kind="command",
            refused=("connector.probe_failed", {"why": f"找不到命令 {cmd}"}),
        )
    clean_args, arg_secs, refused = extract_arg_secrets(raw_args, start=1)
    warnings = ["connector.command_unmanaged", "connector.unofficial_warning"]
    if arg_secs:
        warnings.append("connector.args_secret_hint")
    return PastedItem(
        name=name,
        kind="command",
        argv=[abs_cmd, *clean_args],
        env_names=env_names,
        secrets=[*env_secs, *arg_secs],
        refused=refused,
        warnings=warnings,
    )


parse_one = _parse_one


def parse_paste(text: str, *, which: Callable[[str], str | None] = default_which) -> list[PastedItem]:
    try:
        data = json.loads(text)
    except Exception as exc:
        raise ValueError("看不懂这段配置") from exc
    if not isinstance(data, dict):
        raise ValueError("看不懂这段配置")

    if isinstance(data.get("mcpServers"), dict) and data["mcpServers"]:
        items: list[PastedItem] = []
        for k, v in data["mcpServers"].items():
            if not isinstance(v, dict):
                raise ValueError("看不懂这段配置")
            items.append(_parse_one(str(k), v, which))
        return items

    if "command" in data:
        cmd_name = str(data.get("name") or os.path.basename(str(data["command"])) or "connector")
        return [_parse_one(cmd_name, data, which)]

    if "url" in data:
        host = urllib.parse.urlsplit(str(data["url"])).hostname or "remote"
        return [_parse_one(str(data.get("name") or host), data, which)]

    raise ValueError("看不懂这段配置")


async def resolve_versions(items: list[PastedItem], fetch: SafeFetch) -> None:
    for item in items:
        if item.refused is not None:
            continue
        if item.kind not in ("npm", "pypi") or not item.package:
            continue
        if item.version and item.version != "latest":
            continue
        if item.kind == "npm":
            url = f"https://registry.npmjs.org/{urllib.parse.quote(item.package, safe='@/')}/latest"
        else:
            url = f"https://pypi.org/pypi/{urllib.parse.quote(item.package, safe='')}/json"
        try:
            resp = await fetch.request("GET", url, policy=Policy(Cred.NONE))
            if resp.status != 200:
                item.refused = ("connector.probe_failed", {"why": f"查不到 {item.package} 的版本（HTTP {resp.status}）"})
                continue
            data = json.loads(resp.body.decode("utf-8"))
            ver = data.get("version") if item.kind == "npm" else (data.get("info") or {}).get("version")
            if not ver:
                item.refused = ("connector.probe_failed", {"why": f"查不到 {item.package} 的版本"})
                continue
            item.version = str(ver)
        except (FetchRefused, Exception) as exc:
            item.refused = ("connector.probe_failed", {"why": str(exc)[:200]})


class PasteBook:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._entries: dict[str, tuple[list[PastedItem], float]] = {}

    def put(self, items: list[PastedItem]) -> str:
        pid = f"p_{secrets.token_hex(8)}"
        self._entries[pid] = (items, self._clock() + PASTE_TTL_S)
        return pid

    def get(self, paste_id: str) -> list[PastedItem]:
        entry = self._entries.get(paste_id)
        if entry is None:
            raise KeyError(paste_id)
        items, deadline = entry
        if self._clock() > deadline:
            self._entries.pop(paste_id, None)
            raise KeyError(paste_id)
        return items

    def drop(self, paste_id: str) -> None:
        self._entries.pop(paste_id, None)
