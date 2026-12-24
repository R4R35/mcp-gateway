import ctypes
import getpass
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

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


def check_prompt_guardrails(
    prompt: str,
    *,
    enabled: bool = True,
    extra_deny_patterns: tuple[str, ...] = (),
) -> GuardrailVerdict:
    if not enabled:
        return GuardrailVerdict(allowed=True)

    text = prompt or ""
    for rule_name, pattern in DEFAULT_DENY_RULES:
        if pattern.search(text):
            return GuardrailVerdict(
                allowed=False,
                rule=rule_name,
                reason=f"Blocked by guardrail rule '{rule_name}'.",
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
            )

    return GuardrailVerdict(allowed=True)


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
        return default

    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"

    max_stem_len = max(1, max_len - len(suffix))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip("._-") or default[:max_stem_len]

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

    project_dir = root / cleaned_slug
    if project_dir.is_symlink():
        return None, f"Project path cannot be a symlink: {cleaned_slug}"

    try:
        resolved_project = project_dir.resolve()
    except OSError as exc:
        return None, f"Invalid project path: {exc}"

    if not resolved_project.is_relative_to(root) or resolved_project == root:
        return None, f"Project path escapes WORKSPACE_ROOT: {cleaned_slug}"

    try:
        resolved_project.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"Failed to create project directory: {exc}"

    inbox_dir = resolved_project / "inbox"
    if inbox_dir.is_symlink():
        return None, f"Project inbox cannot be a symlink: {cleaned_slug}/inbox"
    try:
        resolved_inbox = inbox_dir.resolve()
        if not resolved_inbox.is_relative_to(resolved_project):
            return None, f"Project inbox escapes project directory: {cleaned_slug}/inbox"
        resolved_inbox.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"Failed to create project inbox: {exc}"

    readme_path = resolved_project / "README.md"
    if readme_path.is_symlink():
        return None, f"Project README.md cannot be a symlink: {cleaned_slug}/README.md"
    try:
        resolved_readme = readme_path.resolve()
        if not resolved_readme.is_relative_to(resolved_project):
            return None, f"Project README.md escapes project directory: {cleaned_slug}/README.md"
        if not resolved_readme.exists():
            resolved_readme.write_text("", encoding="utf-8")
    except OSError as exc:
        return None, f"Failed to create project README.md: {exc}"

    return resolved_project, None


def check_required_os_user(required_user: str | None) -> tuple[bool, str]:
    current = getpass.getuser()
    expected = (required_user or "").strip()
    if not expected:
        return True, current
    if os.name == "nt":
        return current.lower() == expected.lower(), current
    return current == expected, current
