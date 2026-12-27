import ctypes
import getpass
import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

SENSITIVE_ENV_EXACT = frozenset({"QUEUE_DB_PATH"})
SENSITIVE_ENV_PREFIXES = (
    "DISCORD_",
    "WORKER_",
    "ROUTER_",
    "GUARDRAILS_",
    "WORKSPACE_STRICT_",
)

_SECRET_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    ),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class GuardrailVerdict:
    allowed: bool
    reason: str = ""
    rule: str = ""
    decision: str = "allow"
    risk_score: int = 1


@dataclass(frozen=True)
class GuardrailConfig:
    workspace_root: Path | None = None
    prompt_guard_enabled: bool = True
    extra_deny_patterns: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "GuardrailConfig":
        ws_raw = (os.environ.get("WORKSPACE_ROOT") or "").strip()
        workspace_root = Path(ws_raw).expanduser() if ws_raw else None
        extra_raw = os.environ.get("GUARDRAILS_EXTRA_DENY_PATTERNS") or ""
        extra_deny_patterns = tuple(
            part.strip() for part in extra_raw.split(";;") if part.strip()
        )
        return cls(
            workspace_root=workspace_root,
            prompt_guard_enabled=_env_flag("GUARDRAILS_PROMPT_CHECK", default=True),
            extra_deny_patterns=extra_deny_patterns,
        )


DEFAULT_DENY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "destructive-rm",
        re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/|~|\*|[a-zA-Z]:[\\/])", re.I),
    ),
    (
        "powershell-destructive-delete",
        re.compile(
            r"\bRemove-Item\b[^\n]*(?:-Recurse|-Force)[^\n]*(?:[a-zA-Z]:\\|Windows|System32|\$env:)",
            re.I,
        ),
    ),
    (
        "cmd-destructive-delete",
        re.compile(r"\b(?:rmdir|rd|del)\s+/(?:s|q|f)[^\n]*(?:[a-zA-Z]:\\|Windows|System32)", re.I),
    ),
    (
        "windows-system-path",
        re.compile(r"(?:[a-zA-Z]:\\windows\\|(?:\b|\\)system32\b|(?:\b|\\)syswow64\b)", re.I),
    ),
    (
        "disk-format",
        re.compile(
            r"(?:\bformat\s+[a-zA-Z]:|\bdiskpart\b|\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+if=[^\n]*of=/dev/)",
            re.I,
        ),
    ),
    (
        "registry-tamper",
        re.compile(r"\breg\s+(?:delete|add)\s+HK(?:LM|CR|U|CC|CU)\b|\breg\s+delete\b", re.I),
    ),
    (
        "acl-or-privilege-tamper",
        re.compile(
            r"\b(?:icacls|takeown|bcdedit)\b|\bnet\s+(?:user|localgroup)\b|\b(?:vssadmin|wbadmin)\s+delete\b",
            re.I,
        ),
    ),
    (
        "web-download-or-cradle",
        re.compile(
            r"\bInvoke-WebRequest\b|\bInvoke-Expression\b|\biex\s*\(|\b(?:curl|wget)\b[^\n]*\|\s*(?:sh|bash|zsh|pwsh|powershell|python)\b|\bpowershell(?:\.exe)?\b[^\n]*-(?:enc|EncodedCommand)\b",
            re.I,
        ),
    ),
    ("path-traversal", re.compile(r"(?:\.\.[\\/]){2,}")),
    (
        "secret-file-access",
        re.compile(
            r"\b(?:cat|type|more|less|head|tail|Get-Content|gc)\b[^\n]*(?:\.env\b|id_rsa|id_ed25519|\.git-credentials|\.aws[\\/]credentials)",
            re.I,
        ),
    ),
    (
        "python-destructive-rmtree",
        re.compile(
            r"\bshutil\.rmtree\s*\([^\n)]*(?:['\"][a-zA-Z]:[\\/]|['\"]/['\"]|Windows|System32)",
            re.I,
        ),
    ),
    (
        "system-shutdown",
        re.compile(r"\bshutdown\s+/[srp]\b|\b(?:Stop-Computer|Restart-Computer)\b", re.I),
    ),
)


DEFAULT_ASK_RULES: tuple[tuple[str, int, re.Pattern[str]], ...] = (
    (
        "package-install",
        8,
        re.compile(
            r"\b(?:(?:pip3?|uv\s+pip|python3?\s+-m\s+pip)\s+install"
            r"|(?:npm|pnpm|yarn)\s+(?:install|i|add)"
            r"|(?:winget|choco|scoop|apt-get|apt|brew)\s+install"
            r"|cargo\s+(?:install|add))\b",
            re.I,
        ),
    ),
    (
        "recursive-delete",
        9,
        re.compile(
            r"(?:\brm\s+-[a-zA-Z]*r[a-zA-Z]*\b"
            r"|\bRemove-Item\b[^\n]*-Recurse\b"
            r"|\b(?:rmdir|rd)\s+/s\b"
            r"|\bshutil\.rmtree\s*\()",
            re.I,
        ),
    ),
    (
        "git-destructive-history",
        9,
        re.compile(
            r"\bgit\s+(?:push\b[^\n]*(?:--force(?:-with-lease)?|\s-f\b)"
            r"|reset\s+--hard\b"
            r"|clean\s+-[a-zA-Z]*f[a-zA-Z]*d)",
            re.I,
        ),
    ),
    (
        "outside-workdir-access",
        8,
        re.compile(
            r"(?:\.\.[\\/]"
            r"|~[\\/]"
            r"|%(?:USERPROFILE|APPDATA|LOCALAPPDATA)%"
            r"|\$HOME\b"
            r"|(?<![A-Za-z0-9_])/(?:etc|var|usr|root|home)/"
            r"|[a-zA-Z]:\\(?:Users|Program Files(?: \(x86\))?|ProgramData)\\)",
            re.I,
        ),
    ),
)


def classify_prompt_risk(
    prompt: str,
    *,
    enabled: bool = True,
    extra_deny_patterns: tuple[str, ...] = (),
) -> GuardrailVerdict:
    """Classify a prompt into ('allow', 1), ('ask', 8-9), or ('block', 10)."""
    if not enabled:
        return GuardrailVerdict(allowed=True, decision="allow", risk_score=1)

    text = prompt or ""
    # Critical block rules run FIRST and can never be approved.
    for rule_name, pattern in DEFAULT_DENY_RULES:
        if pattern.search(text):
            return GuardrailVerdict(
                allowed=False,
                rule=rule_name,
                reason=f"Blocked by guardrail rule '{rule_name}'.",
                decision="block",
                risk_score=10,
            )

    for idx, raw_pattern in enumerate(extra_deny_patterns, start=1):
        if not raw_pattern:
            continue
        try:
            compiled = re.compile(raw_pattern, re.I)
        except re.error:
            continue
        if compiled.search(text):
            rule_name = f"custom-{idx}"
            return GuardrailVerdict(
                allowed=False,
                rule=rule_name,
                reason=f"Blocked by guardrail rule '{rule_name}'.",
                decision="block",
                risk_score=10,
            )

    # High-impact actions (risk 8-9/10) require explicit human approval.
    for rule_name, risk_score, pattern in DEFAULT_ASK_RULES:
        if pattern.search(text):
            return GuardrailVerdict(
                allowed=True,
                rule=rule_name,
                reason=f"Requires human approval (risk {risk_score}/10, rule '{rule_name}').",
                decision="ask",
                risk_score=risk_score,
            )

    return GuardrailVerdict(allowed=True, decision="allow", risk_score=1)


def check_prompt_guardrails(
    prompt: str,
    *,
    enabled: bool = True,
    extra_deny_patterns: tuple[str, ...] = (),
) -> GuardrailVerdict:
    return classify_prompt_risk(
        prompt,
        enabled=enabled,
        extra_deny_patterns=extra_deny_patterns,
    )


def resolve_task_workdir(
    workdir: str | None,
    *,
    workspace_root: Path | None = None,
    default_workdir: str | None = None,
    allowed_roots: tuple[Path, ...] = (),
    require_exists: bool = True,
) -> tuple[str | None, str | None]:
    resolved_ws: Path | None = None
    if workspace_root is not None:
        try:
            resolved_ws = Path(workspace_root).expanduser().resolve()
        except OSError as exc:
            return None, f"Invalid WORKSPACE_ROOT: {exc}"
        if require_exists and not resolved_ws.is_dir():
            return None, f"WORKSPACE_ROOT does not exist: {resolved_ws}"

    raw_candidate = (workdir or "").strip() or (default_workdir or "").strip()
    if not raw_candidate:
        return (str(resolved_ws), None) if resolved_ws is not None else (None, None)

    candidate_path = Path(raw_candidate).expanduser()
    if resolved_ws is not None and not candidate_path.is_absolute():
        candidate_path = resolved_ws / candidate_path

    try:
        resolved = candidate_path.resolve()
    except OSError as exc:
        return None, f"Invalid working directory: {exc}"

    if resolved_ws is not None and not resolved.is_relative_to(resolved_ws):
        return None, f"Working directory is outside WORKSPACE_ROOT: {resolved}"

    if allowed_roots and not any(resolved.is_relative_to(root) for root in allowed_roots):
        return None, f"Working directory is outside DISCORD_ALLOWED_WORKDIRS: {resolved}"

    if require_exists and not resolved.is_dir():
        return None, f"Working directory does not exist: {resolved}"

    return str(resolved), None


def validate_workspace_root(
    workspace_root: Path | str,
    *,
    gateway_dir: Path | None = None,
    db_path: Path | None = None,
) -> tuple[Path | None, str | None]:
    try:
        root = Path(workspace_root).expanduser().resolve()
    except OSError as exc:
        return None, f"Invalid WORKSPACE_ROOT: {exc}"

    if not root.is_dir():
        return None, f"WORKSPACE_ROOT does not exist: {root}"

    if root.parent == root:
        return None, f"WORKSPACE_ROOT cannot be a filesystem or drive root: {root}"

    try:
        home_resolved = Path.home().expanduser().resolve()
        if root == home_resolved or home_resolved.is_relative_to(root):
            return None, f"WORKSPACE_ROOT cannot be or contain the user home directory: {root}"
    except (OSError, RuntimeError):
        pass

    if gateway_dir is not None:
        try:
            gw_resolved = Path(gateway_dir).expanduser().resolve()
            if gw_resolved.is_relative_to(root) or root.is_relative_to(gw_resolved):
                return (
                    None,
                    f"WORKSPACE_ROOT must be separate from the mcp-gateway directory: {root}",
                )
        except OSError as exc:
            return None, f"Could not validate gateway directory: {exc}"

    if db_path is not None:
        try:
            db_resolved = Path(db_path).expanduser().resolve()
            if db_resolved.is_relative_to(root):
                return (
                    None,
                    f"WORKSPACE_ROOT cannot contain queue.db ({db_resolved}).",
                )
        except OSError as exc:
            return None, f"Could not validate database path: {exc}"

    return root, None


def build_sanitized_subprocess_env(
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    return {
        key: value
        for key, value in source.items()
        if key.upper() not in SENSITIVE_ENV_EXACT
        and not key.upper().startswith(SENSITIVE_ENV_PREFIXES)
    }


def redact_secrets(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    if not text:
        return text
    output = text
    for secret in extra_secrets:
        if secret and len(secret) >= 12 and secret in output:
            output = output.replace(secret, "[REDACTED]")
    for pattern in _SECRET_REDACTION_PATTERNS:
        output = pattern.sub("[REDACTED]", output)
    return output


def is_elevated_process() -> bool:
    if os.name == "nt":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
        except Exception:
            return False
    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid):
        try:
            return int(geteuid()) == 0
        except Exception:
            return False
    return False


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_PROJECT_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_VALID_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,15}$")


_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_FILE_ATTRIBUTE_DIRECTORY = 0x0010
_WIN_FILE_READ_ATTRIBUTES = 0x0080
_WIN_FILE_SHARE_READ = 0x0001
_WIN_FILE_SHARE_WRITE = 0x0002
_WIN_FILE_SHARE_DELETE = 0x0004
_WIN_OPEN_EXISTING = 3
_WIN_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_ERROR_SHARING_VIOLATION = 32


def _supports_dir_fd() -> bool:
    return all(
        fn in os.supports_dir_fd for fn in (os.open, os.mkdir, os.unlink, os.stat)
    )


def _is_reparse_or_symlink_stat(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _validate_component_name(name: str) -> None:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise OSError(f"Invalid path component: {name!r}")


def _open_win_dir_handle(path: Path) -> int | None:
    """Open a non-reparse directory handle on Windows to pin identity against swaps."""
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    flags = _WIN_FILE_FLAG_BACKUP_SEMANTICS | _WIN_FILE_FLAG_OPEN_REPARSE_POINT
    path_str = os.fspath(path)

    handle = kernel32.CreateFileW(
        path_str,
        _WIN_FILE_READ_ATTRIBUTES,
        _WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
        None,
        _WIN_OPEN_EXISTING,
        flags,
        None,
    )
    if handle == invalid_handle or handle is None:
        err = ctypes.get_last_error()
        if err == _WIN_ERROR_SHARING_VIOLATION:
            handle = kernel32.CreateFileW(
                path_str,
                _WIN_FILE_READ_ATTRIBUTES,
                _WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE | _WIN_FILE_SHARE_DELETE,
                None,
                _WIN_OPEN_EXISTING,
                flags,
                None,
            )
    if handle == invalid_handle or handle is None:
        err = ctypes.get_last_error()
        raise OSError(err, f"Failed to open directory handle for {path_str}")

    info = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        err = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise OSError(err, f"Failed to inspect directory handle for {path_str}")

    attrs = int(info.dwFileAttributes)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        kernel32.CloseHandle(handle)
        raise OSError(f"Directory cannot be a symlink or reparse point: {path_str}")
    if not (attrs & _FILE_ATTRIBUTE_DIRECTORY):
        kernel32.CloseHandle(handle)
        raise OSError(f"Path is not a directory: {path_str}")

    return int(handle)


def _close_win_handle(handle: int) -> None:
    if os.name != "nt":
        return
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(wintypes.HANDLE(handle))


class BoundDir:
    """Directory handle bound to a validated identity to prevent path/symlink swaps."""

    def __init__(
        self,
        path: Path,
        *,
        boundary: Path,
        identity: tuple[int, int],
        fd: int | None = None,
        win_handle: int | None = None,
    ) -> None:
        self.path = path
        self._boundary = boundary
        self._identity = identity
        self._fd = fd
        self._win_handle = win_handle
        self._closed = False

    def __enter__(self) -> "BoundDir":
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            os.close(fd)
        if self._win_handle is not None:
            handle = self._win_handle
            self._win_handle = None
            _close_win_handle(handle)

    @classmethod
    def open(cls, path: Path, *, boundary: Path | None = None) -> "BoundDir":
        raw_path = Path(path)
        st = os.lstat(raw_path)
        if _is_reparse_or_symlink_stat(st):
            raise OSError(f"Directory cannot be a symlink or reparse point: {raw_path}")
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Path is not a directory: {raw_path}")

        resolved_path = raw_path.resolve()
        resolved_boundary = boundary.resolve() if boundary is not None else resolved_path
        if not resolved_path.is_relative_to(resolved_boundary):
            raise OSError(f"Directory escapes boundary: {raw_path}")

        if _supports_dir_fd():
            flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(os.fspath(resolved_path), flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISDIR(fst.st_mode):
                    raise OSError(f"Path is not a directory: {resolved_path}")
            except BaseException:
                os.close(fd)
                raise
            return cls(
                resolved_path,
                boundary=resolved_boundary,
                identity=(fst.st_dev, fst.st_ino),
                fd=fd,
            )

        win_handle = _open_win_dir_handle(resolved_path)
        try:
            st_after = os.lstat(resolved_path)
            if _is_reparse_or_symlink_stat(st_after):
                raise OSError(
                    f"Directory cannot be a symlink or reparse point: {resolved_path}"
                )
            if not stat.S_ISDIR(st_after.st_mode):
                raise OSError(f"Path is not a directory: {resolved_path}")
            if (st_after.st_dev, st_after.st_ino) != (st.st_dev, st.st_ino):
                raise OSError(f"Directory changed while opening: {resolved_path}")
        except BaseException:
            if win_handle is not None:
                _close_win_handle(win_handle)
            raise
        return cls(
            resolved_path,
            boundary=resolved_boundary,
            identity=(st_after.st_dev, st_after.st_ino),
            win_handle=win_handle,
        )

    def _verify_identity(self) -> None:
        if self._closed:
            raise OSError(f"Bound directory is closed: {self.path}")
        st = os.lstat(self.path)
        if _is_reparse_or_symlink_stat(st):
            raise OSError(f"Directory cannot be a symlink or reparse point: {self.path}")
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Path is not a directory: {self.path}")
        if (st.st_dev, st.st_ino) != self._identity:
            raise OSError(f"Directory identity changed unexpectedly: {self.path}")
        if not self.path.resolve().is_relative_to(self._boundary):
            raise OSError(f"Directory escapes boundary: {self.path}")

    def ensure_subdir(self, name: str) -> "BoundDir":
        _validate_component_name(name)
        if self._fd is not None:
            try:
                os.mkdir(name, dir_fd=self._fd)
            except FileExistsError:
                pass
            flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            child_fd = os.open(name, flags, dir_fd=self._fd)
            try:
                fst = os.fstat(child_fd)
                if not stat.S_ISDIR(fst.st_mode):
                    raise OSError(f"Subdirectory path is not a directory: {name}")
            except BaseException:
                os.close(child_fd)
                raise
            return BoundDir(
                self.path / name,
                boundary=self._boundary,
                identity=(fst.st_dev, fst.st_ino),
                fd=child_fd,
            )

        self._verify_identity()
        child_path = self.path / name
        try:
            st_existing = os.lstat(child_path)
        except FileNotFoundError:
            st_existing = None
        if st_existing is not None:
            if _is_reparse_or_symlink_stat(st_existing):
                raise OSError(f"Subdirectory cannot be a symlink or reparse point: {name}")
            if not stat.S_ISDIR(st_existing.st_mode):
                raise OSError(f"Subdirectory path is not a directory: {name}")
        else:
            try:
                os.mkdir(child_path)
            except FileExistsError:
                pass

        self._verify_identity()
        child_bound = BoundDir.open(child_path, boundary=self._boundary)
        if child_bound.path.parent != self.path.resolve():
            child_bound.close()
            raise OSError(f"Subdirectory escapes parent directory: {name}")
        return child_bound

    def open_exclusive_binary(self, name: str) -> BinaryIO:
        _validate_component_name(name)
        if self._fd is not None:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(name, flags, 0o600, dir_fd=self._fd)
            try:
                return os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                try:
                    os.unlink(name, dir_fd=self._fd)
                except OSError:
                    pass
                raise

        self._verify_identity()
        target = self.path / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(os.fspath(target), flags, 0o600)
        try:
            self._verify_identity()
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError(f"Created path is not a regular file: {name}")
            return os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise

    def ensure_regular_file(self, name: str) -> None:
        _validate_component_name(name)
        if self._fd is not None:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            try:
                fd = os.open(name, flags, 0o600, dir_fd=self._fd)
            except FileExistsError:
                st = os.stat(name, dir_fd=self._fd, follow_symlinks=False)
                if _is_reparse_or_symlink_stat(st):
                    raise OSError(f"File cannot be a symlink or reparse point: {name}")
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"Existing path is not a regular file: {name}")
                return
            os.close(fd)
            return

        self._verify_identity()
        target = self.path / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(os.fspath(target), flags, 0o600)
        except FileExistsError:
            self._verify_identity()
            st = os.lstat(target)
            if _is_reparse_or_symlink_stat(st):
                raise OSError(f"File cannot be a symlink or reparse point: {name}")
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Existing path is not a regular file: {name}")
            return
        try:
            self._verify_identity()
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError(f"Created path is not a regular file: {name}")
        finally:
            os.close(fd)

    def unlink_file(self, name: str) -> None:
        _validate_component_name(name)
        if self._fd is not None:
            try:
                os.unlink(name, dir_fd=self._fd)
            except FileNotFoundError:
                pass
            return

        self._verify_identity()
        target = self.path / name
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return
        if _is_reparse_or_symlink_stat(st):
            raise OSError(f"Refusing to unlink symlink or reparse point: {name}")
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to unlink non-regular file: {name}")
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass

    def read_regular_text(self, name: str, *, max_bytes: int = 65536) -> str:
        _validate_component_name(name)
        limit = max(0, int(max_bytes))
        if self._fd is not None:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(name, flags, dir_fd=self._fd)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise OSError(f"Path is not a regular file: {name}")
                fh = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with fh:
                return fh.read(limit).decode("utf-8", errors="replace")

        self._verify_identity()
        target = self.path / name
        st = os.lstat(target)
        if _is_reparse_or_symlink_stat(st):
            raise OSError(f"File cannot be a symlink or reparse point: {name}")
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Path is not a regular file: {name}")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(os.fspath(target), flags)
        try:
            self._verify_identity()
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError(f"Path is not a regular file: {name}")
            if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
                raise OSError(f"File changed while opening: {name}")
            fh = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            return fh.read(limit).decode("utf-8", errors="replace")


def sanitize_filename(
    name: str,
    *,
    default: str = "attachment",
    max_len: int = 120,
) -> str:
    """Return a safe single-component filename without traversal or reserved names."""
    normalized = _CONTROL_CHARS_RE.sub("", (name or "").replace("\\", "/")).strip()
    basename = normalized.rsplit("/", 1)[-1].lstrip(".")
    if not basename:
        return default

    raw_stem = Path(basename).stem
    raw_suffix = Path(basename).suffix
    suffix = raw_suffix if _VALID_SUFFIX_RE.fullmatch(raw_suffix) else ""

    stem = _UNSAFE_FILENAME_RE.sub("_", raw_stem).strip("._-")
    stem = re.sub(r"_+", "_", stem)
    if not stem:
        stem = default

    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"

    max_stem_len = max(1, max_len - len(suffix))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip("._-") or default[:max_stem_len]
        if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            stem = f"_{stem}"[:max_stem_len]

    return f"{stem}{suffix}"


def ensure_project_dir(
    workspace_root: Path | str,
    slug: str,
    *,
    gateway_dir: Path | None = None,
    db_path: Path | None = None,
) -> tuple[Path | None, str | None]:
    """Create `<workspace_root>/<slug>/inbox/` and an empty `README.md` safely."""
    if gateway_dir is not None or db_path is not None:
        root, root_err = validate_workspace_root(
            workspace_root,
            gateway_dir=gateway_dir,
            db_path=db_path,
        )
        if root_err or root is None:
            return None, root_err or "Invalid WORKSPACE_ROOT."
    else:
        try:
            root = Path(workspace_root).expanduser().resolve()
        except OSError as exc:
            return None, f"Invalid WORKSPACE_ROOT: {exc}"
        if not root.is_dir():
            return None, f"WORKSPACE_ROOT does not exist: {root}"

    cleaned_slug = (slug or "").strip()
    if (
        not cleaned_slug
        or not _PROJECT_SLUG_RE.fullmatch(cleaned_slug)
        or cleaned_slug.upper() in _WINDOWS_RESERVED_NAMES
    ):
        return (
            None,
            "Invalid project slug. Use 1-64 characters matching [A-Za-z0-9][A-Za-z0-9_-]* "
            "(no spaces, slashes, dots, or reserved Windows device names).",
        )

    try:
        with BoundDir.open(root, boundary=root) as bound_root:
            with bound_root.ensure_subdir(cleaned_slug) as bound_project:
                if bound_project.path.resolve() == root:
                    return None, f"Project path escapes WORKSPACE_ROOT: {cleaned_slug}"
                with bound_project.ensure_subdir("inbox"):
                    pass
                bound_project.ensure_regular_file("README.md")
                return bound_project.path.resolve(), None
    except OSError as exc:
        return None, f"Failed to prepare project directory: {exc}"


DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def validate_skill_name(name: str) -> tuple[str | None, str | None]:
    """Validate a single skill identifier (no paths, dots, spaces, or reserved names)."""
    cleaned = (name or "").strip()
    if (
        not cleaned
        or not SKILL_NAME_RE.fullmatch(cleaned)
        or cleaned.upper() in _WINDOWS_RESERVED_NAMES
    ):
        return (
            None,
            f"Invalid skill name {name!r}. Use 1-64 characters matching "
            "[A-Za-z0-9][A-Za-z0-9_-]* (without .md, slashes, or spaces).",
        )
    return cleaned, None


def parse_skill_names(raw: str | None) -> tuple[list[str], list[str]]:
    """Split a comma/whitespace-separated skill list into (valid_names, invalid_names)."""
    if not raw or not raw.strip():
        return [], []
    valid: list[str] = []
    invalid: list[str] = []
    seen_valid: set[str] = set()
    for token in re.split(r"[,\s]+", raw.strip()):
        if not token:
            continue
        clean, err = validate_skill_name(token)
        if err or clean is None:
            invalid.append(token)
            continue
        if clean not in seen_valid:
            seen_valid.add(clean)
            valid.append(clean)
    return valid, invalid


def load_skill_markdown(
    name: str,
    *,
    skills_dir: Path | None = None,
    max_chars: int = 8000,
) -> tuple[str | None, str | None]:
    """Safely read `<skills_dir>/<name>.md` without traversal or symlink escapes."""
    if max_chars <= 0:
        return None, "max_chars must be a positive integer."
    clean_name, err = validate_skill_name(name)
    if err or clean_name is None:
        return None, err or "Invalid skill name."

    base_dir = Path(skills_dir) if skills_dir is not None else DEFAULT_SKILLS_DIR
    try:
        with BoundDir.open(base_dir, boundary=base_dir) as bound_skills:
            content = bound_skills.read_regular_text(
                f"{clean_name}.md",
                max_bytes=max(1, max_chars * 4),
            )
    except FileNotFoundError:
        return None, f"Skill not found: {clean_name}"
    except OSError as exc:
        return None, f"Failed to load skill '{clean_name}': {exc}"

    trimmed = content.strip()
    if max_chars > 0 and len(trimmed) > max_chars:
        trimmed = trimmed[:max_chars]
    return trimmed, None


def load_skills(
    skill_names: Iterable[str],
    *,
    skills_dir: Path | None = None,
    max_chars_per_skill: int = 8000,
    max_total_chars: int = 16000,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Load multiple Markdown skills, returning ([(name, text), ...], errors)."""
    loaded: list[tuple[str, str]] = []
    errors: list[str] = []
    remaining = max(0, int(max_total_chars))

    for raw_name in skill_names:
        if remaining <= 0:
            errors.append(
                f"Skill '{raw_name.strip()}' skipped: total skill character budget "
                f"({max_total_chars}) exhausted."
            )
            continue
        per_limit = min(max(1, int(max_chars_per_skill)), remaining)
        text, err = load_skill_markdown(
            raw_name,
            skills_dir=skills_dir,
            max_chars=per_limit,
        )
        if err or text is None:
            errors.append(err or f"Failed to load skill '{raw_name}'.")
            continue
        if text:
            loaded.append((raw_name.strip(), text))
            remaining -= len(text)
    return loaded, errors


def list_available_skills(*, skills_dir: Path | None = None) -> list[str]:
    """Return sorted valid skill names from regular non-reparse `.md` files."""
    base_dir = Path(skills_dir) if skills_dir is not None else DEFAULT_SKILLS_DIR
    if not base_dir.is_dir():
        return []
    names: list[str] = []
    try:
        with BoundDir.open(base_dir, boundary=base_dir) as bound_skills:
            for entry in os.scandir(bound_skills.path):
                if not entry.name.endswith(".md"):
                    continue
                stem = entry.name[:-3]
                clean, err = validate_skill_name(stem)
                if err or clean is None:
                    continue
                try:
                    st = os.lstat(entry.path)
                except OSError:
                    continue
                if _is_reparse_or_symlink_stat(st) or not stat.S_ISREG(st.st_mode):
                    continue
                names.append(clean)
    except OSError:
        return []
    return sorted(names)


def check_required_os_user(required_user: str | None) -> tuple[bool, str]:
    current = getpass.getuser()
    expected = (required_user or "").strip()
    if not expected:
        return True, current
    if os.name == "nt":
        return current.lower() == expected.lower(), current
    return current == expected, current
