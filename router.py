import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import guardrails

DEFAULT_TIER_MODELS: dict[str, str] = {
    "simple": "gemini-4-hydrogen-low",
    "medium": "gemini-4-carbon-medium",
    "hard": "gemini-4-neon-high",
    "orchestrator": "gemini-pro-orchestrator-neon",
}

MODEL_ALIASES: dict[str, str] = {
    "hydrogen": "gemini-4-hydrogen-low",
    "helium": "gemini-helium-medium",
    "carbon": "gemini-4-carbon-medium",
    "neon": "gemini-4-neon-high",
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator-carbon": "gemini-pro-orchestrator",
    "sonnet": "claude-sonnet-5-5-medium",
    "opus": "claude-opus-5-5-high",
}

VALID_TIERS: tuple[str, ...] = ("simple", "medium", "hard", "orchestrator")

ORCHESTRATOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(refactor(?:eaza|ing)?|redesign|rearchitect|re-architect|architect(?:ure|ura)?)\b",
        re.I,
    ),
    re.compile(
        r"\b(multi[- ]?file|across (?:all )?(?:files|modules|the repo|the codebase)|repo[- ]?wide|codebase[- ]?wide|end[- ]?to[- ]?end|e2e)\b",
        re.I,
    ),
    re.compile(
        r"\b(migrat(?:e|ion|eaza)|upgrade all|full[- ]?stack|new service|scaffold|mvp|feature from scratch|from scratch)\b",
        re.I,
    ),
    re.compile(
        r"\b(toate fisierele|toate fișierele|in tot proiectul|în tot proiectul|tot repo-?ul|de la zero|cu tot cu teste)\b",
        re.I,
    ),
    re.compile(
        r"\badd (?:unit |integration )?tests?\b",
        re.I,
    ),
)

_ORCH_IMPL_RE = re.compile(r"\bimplement(?:eaz[aă])?\b", re.I)
_ORCH_TEST_RE = re.compile(r"\b(?:tests?|teste)\b", re.I)
_ORCH_PLAN_RE = re.compile(r"\bplan(?:ific[aă])?\b", re.I)
_ORCH_ACTION_RE = re.compile(
    r"\b(refactor(?:eaz[aă]|ing)?|redesign|rearchitect|re-architect|clean ?up|cur[aă][tț]enie|"
    r"migrat(?:e|eaz[aă])|upgrade|scaffold|implement(?:eaz[aă])?|build|do|add|update|fix|"
    r"construie[sș]te|f[aă][- ]?mi|adaug[aă]|repar[aă])\b",
    re.I,
)

HARD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(race condition|deadlock|memory leak|thread[- ]?safe|concurren(?:t|cy)|mutex|semaphore|lock[- ]?free|atomic(?:s)?)\b",
        re.I,
    ),
    re.compile(
        r"\b(security audit|vulnerabilit(?:y|ies)|exploit|injection|xss|csrf|ssrf|privilege escalation|cve|hardening)\b",
        re.I,
    ),
    re.compile(
        r"\b(optimi[sz](?:e|ation|eaza)|profil(?:e|ing)|bottleneck|benchmark|big[- ]?o|time complexity|space complexity|algorithm(?:ic)?|dynamic programming|graph theory|np[- ]?hard)\b",
        re.I,
    ),
    re.compile(
        r"\b(debug(?:ging)?|root cause|traceback|stack ?trace|segfault|null pointer|undefined behavior|crash(?:es|ing)?|intermittent)\b",
        re.I,
    ),
    re.compile(
        r"\b(formal proof|prove that|theorem|mathematical proof|demonstrat(?:e|ie)|complexitate|concurenta|concurență|audit de securitate|cauza radacina|cauza rădăcină)\b",
        re.I,
    ),
    re.compile(
        r"\b(cnn|rnn|lstm|gru|gan|vae|dqn|ddqn|ppo|a2c|a3c|sac|td3|q[- ]?learning|reinforcement learning|deep learning|machine learning|neural net(?:work)?|re[tț]ea(?:ua)?\s+(?:neuronal[aă]|cnn|rnn|lstm|dqn)|transformer|attention mechanism|backprop(?:agation)?|gradient descent|pytorch|tensorflow|keras|jax|gymnasium|openai gym|stable[- ]?baselines|fine[- ]?tun(?:e|ing)|lora|qlora|rag pipeline|computer vision|opencv|yolo|diffusion model)\b",
        re.I,
    ),
    re.compile(
        r"\b(compiler|interpreter|bytecode|virtual machine|kernel|syscall|assembly|simd|cuda|triton|webassembly|wasm|distributed (?:system|key[- ]?value|consensus)|consensus|raft|paxos|sharding|load balancer|rate limiter|message broker)\b",
        re.I,
    ),
)

MEDIUM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(write (?:a |an )?(?:python |js |ts |go |rust |sql |bash |powershell )?(?:function|script|class|module|endpoint|api|query|test|parser|regex)|create (?:a |an )?(?:script|function|class|test|dockerfile|workflow))\b",
        re.I,
    ),
    re.compile(
        r"\b(scrie (?:o |un )?(?:functie|funcție|script|clasa|clasă|test|query|endpoint)|creeaza|creează|adauga|adaugă|modifica|modifică|actualizeaza|actualizează)\b",
        re.I,
    ),
    re.compile(
        r"\b(fix (?:this |the )?bug|repara|repară|code review|review (?:this|my)|compare|compară|compara|step[- ]?by[- ]?step|pas cu pas|detailed explanation|explica detaliat|explică detaliat)\b",
        re.I,
    ),
    re.compile(
        r"\b(dockerfile|docker-compose|github actions|ci/cd|sql|sqlite|postgres|fastapi|flask|django|react|typescript|discord\.py|async(?:io)?)\b",
        re.I,
    ),
    re.compile(
        r"\b(f[aă][- ]?mi\b|f[aă]\s+(?:un|o)\b|construie[sș]te(?:-mi)?\b|implementeaz[aă]\b|dezvolt[aă]\b|genereaz[aă]\b|antreneaz[aă]\b|ajut[aă]-?m[aă]\s+s[aă]\s+(?:fac|scriu|creez|rezolv|implementez))",
        re.I,
    ),
    re.compile(
        r"\b(make\s+me\b|build\s+(?:me\s+)?(?:a|an|the)\b|code\s+(?:me\s+)?(?:a|an)\b|implement\s+(?:a|an|the)\b|develop\s+(?:a|an)\b|train\s+(?:a|an)\b|cli\s+tool|rest\s+api|graphql|websocket|scraper|crawler|bot\b)",
        re.I,
    ),
)

SIMPLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(in one sentence|one[- ]?liner|briefly|short answer|tldr|tl;dr|quick question|just say|reply with|respond with|exactly:)\b",
        re.I,
    ),
    re.compile(
        r"\b(what (?:is|are)\b|what does [^?\n]{1,80} mean|define\b|translate\b|summarize in\b|format this\b|convert [^.\n]{1,80} to\b)",
        re.I,
    ),
    re.compile(
        r"\b(intr-o propozitie|într-o propoziție|pe scurt|pe rapid|ce este\b|ce inseamna|ce înseamnă|defineste|definește|traduce|tradu\b|raspunde cu|răspunde cu)\b",
        re.I,
    ),
    re.compile(
        r"\b(search (?:the )?(?:web|online|google|internet)|"
        r"check (?:https?://)?[\w.-]+\.(?:org|com|net|io|dev|ro|edu|gov)|"
        r"find (?:me )?(?:a |the )?(?:good |best )?(?:deal|deals|price|prices|offer|offers|link|url|docs|documentation|news|latest)|"
        r"best (?:deal|deals|price|prices)\b|"
        r"give me (?:the )?(?:link|url)|latest news\b|"
        r"who (?:is|was)\b|when (?:is|was|did)\b|where (?:is|can i find)\b|"
        r"caut[aă](?:-?mi)?\b|s[aă][- ]?(?:i?mi\s+)?cau[tț]i\b|un deal bun\b|cel mai bun pre[tț]\b|"
        r"g[aă]se[sș]te(?:-mi)? (?:link|url|pre[tț]|[sș]tiri|documenta[tț]i)|"
        r"d[aă]-?mi (?:un |ni[sș]te )?(?:link|url)|"
        r"care este\b|care sunt\b|unde g[aă]sesc\b|c[aâ]t cost[aă]\b|ultimele [sș]tiri\b)",
        re.I,
    ),
)

_FILE_EXT_RE = re.compile(
    r"\b[\w-]+\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|cs|cpp|cc|c|h|hpp|"
    r"rb|php|sh|ps1|bat|cmd|sql|json|ya?ml|toml|ini|cfg|env|md|txt|html|css|scss|"
    r"xml|csv|lock)\b",
    re.I,
)
_WORKDIR_CODE_SIGNAL_RE = re.compile(
    r"\b(edit|modify|update|change|patch|fix|refactor|rename|delete|remove|create|write|"
    r"add|implement|build|run|execute|test|lint|compile|commit|diff|inspect|open|"
    r"debug|migrate|scaffold|install|dockerfile|makefile|readme|"
    r"file|files|folder|directory|repo|repository|codebase|module|script|function|class|"
    r"tests?|endpoint|migration|schema|branch|pr|pull request|"
    r"editeaz[aă]|modific[aă]|actualizeaz[aă]|schimb[aă]|repar[aă]|refactoreaz[aă]|"
    r"redenume[sș]te|[sș]terge|creeaz[aă]|scrie|adaug[aă]|implementeaz[aă]|construie[sș]te|"
    r"ruleaz[aă]|testeaz[aă]|instaleaz[aă]|f[aă][- ]?mi|"
    r"fi[sș]ier(?:e|ul)?|cod(?:ul)?|proiect(?:ul)?|func[tț]i[ae]|clas[aă]|modul(?:ul)?|teste(?:le)?)\b",
    re.I,
)

_TRACEBACK_RE = re.compile(r"\b(traceback|exception|error:|errno|fatal:|panic:)\b", re.I)
_HARD_ACTION_RE = re.compile(
    r"\b(debug(?:ging)?|fix|repara|repară|audit|optimi[sz](?:e|ation|eaza)|profil(?:e|ing)|"
    r"traceback|stack ?trace|segfault|crash(?:es|ing)?|root cause|cauza r[aă]d[aă]cin[aă]|"
    r"prove|demonstrat(?:e|ie)|exploit|implement|solve|design|build|scrie|creeaz[aă]|"
    r"f[aă][- ]?mi|make me|train|antreneaz[aă]|construie[sș]te|genereaz[aă])\b",
    re.I,
)
_MED_ACTION_RE = re.compile(
    r"\b(write|create|build|make me|code me|implement|develop|train|fix|debug|review|"
    r"compare|step[- ]?by[- ]?step|detailed|add|update|modify|refactor|optimize|migrate|"
    r"deploy|containerize|scrie|creeaz[aă]|adaug[aă]|modific[aă]|actualizeaz[aă]|repar[aă]|"
    r"compar[aă]|pas cu pas|explic[aă] detaliat|f[aă][- ]?mi|f[aă]\s+(?:un|o)|"
    r"construie[sș]te|implementeaz[aă]|dezvolt[aă]|genereaz[aă]|antreneaz[aă]|"
    r"ajut[aă]-?m[aă])\b",
    re.I,
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class RouterConfig:
    enabled: bool = True
    model_simple: str = DEFAULT_TIER_MODELS["simple"]
    model_medium: str = DEFAULT_TIER_MODELS["medium"]
    model_hard: str = DEFAULT_TIER_MODELS["hard"]
    model_orchestrator: str = DEFAULT_TIER_MODELS["orchestrator"]
    llm_fallback: bool = False
    classifier_model: str = DEFAULT_TIER_MODELS["simple"]
    classifier_timeout: int = 20

    @classmethod
    def from_env(cls) -> "RouterConfig":
        timeout_raw = (os.environ.get("ROUTER_CLASSIFIER_TIMEOUT") or "20").strip()
        try:
            classifier_timeout = max(5, int(timeout_raw))
        except ValueError:
            classifier_timeout = 20

        return cls(
            enabled=_env_flag("WORKER_SMART_ROUTER", default=True),
            model_simple=(os.environ.get("ROUTER_MODEL_SIMPLE") or "").strip()
            or DEFAULT_TIER_MODELS["simple"],
            model_medium=(os.environ.get("ROUTER_MODEL_MEDIUM") or "").strip()
            or DEFAULT_TIER_MODELS["medium"],
            model_hard=(os.environ.get("ROUTER_MODEL_HARD") or "").strip()
            or DEFAULT_TIER_MODELS["hard"],
            model_orchestrator=(os.environ.get("ROUTER_MODEL_ORCHESTRATOR") or "").strip()
            or DEFAULT_TIER_MODELS["orchestrator"],
            llm_fallback=_env_flag("ROUTER_LLM_FALLBACK", default=False),
            classifier_model=(os.environ.get("ROUTER_CLASSIFIER_MODEL") or "").strip()
            or DEFAULT_TIER_MODELS["simple"],
            classifier_timeout=classifier_timeout,
        )

    def model_for_tier(self, tier: str) -> str:
        mapping = {
            "simple": self.model_simple,
            "medium": self.model_medium,
            "hard": self.model_hard,
            "orchestrator": self.model_orchestrator,
        }
        return mapping.get(tier, self.model_medium)


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    model: str | None
    reason: str
    confidence: str = "high"
    used_llm: bool = False


def resolve_model_alias(model: str | None) -> tuple[str | None, str | None]:
    cleaned = (model or "").strip()
    if not cleaned:
        return None, None
    key = cleaned.lower()
    if key == "auto":
        return "auto", "auto"
    if key in MODEL_ALIASES:
        return MODEL_ALIASES[key], f"alias:{key}"
    return cleaned, "explicit"


def _has_ordered_pair(
    text: str,
    first: re.Pattern[str],
    second: re.Pattern[str],
) -> bool:
    match_first = first.search(text)
    if match_first is None:
        return False
    return second.search(text, match_first.end()) is not None


def _count_hits(patterns: tuple[re.Pattern[str], ...], text: str) -> int:
    return sum(1 for pat in patterns if pat.search(text))


def classify_heuristic(prompt: str, workdir: str | None = None) -> tuple[str, str, str]:
    text = (prompt or "").strip()
    char_len = len(text)
    line_count = text.count("\n") + 1 if text else 0
    has_code_fence = "```" in text
    has_workdir = bool((workdir or "").strip())
    has_file_ref = bool(_FILE_EXT_RE.search(text))
    has_workdir_code_signal = has_workdir and (
        has_file_ref or bool(_WORKDIR_CODE_SIGNAL_RE.search(text))
    )
    lower = text.lower()

    orch_hits = _count_hits(ORCHESTRATOR_PATTERNS, text)
    if _has_ordered_pair(text, _ORCH_IMPL_RE, _ORCH_TEST_RE):
        orch_hits += 1
    if _has_ordered_pair(text, _ORCH_PLAN_RE, _ORCH_IMPL_RE):
        orch_hits += 1
    hard_hits = _count_hits(HARD_PATTERNS, text)
    med_hits = _count_hits(MEDIUM_PATTERNS, text)
    simple_hits = _count_hits(SIMPLE_PATTERNS, text)

    # Very short, explicit simple Q&A prompts (e.g. "Explain in one sentence what a mutex is.").
    if (
        simple_hits >= 1
        and char_len < 220
        and not has_code_fence
        and not (has_workdir and has_file_ref)
        and (med_hits == 0 or (char_len < 160 and not _MED_ACTION_RE.search(text)))
        and (orch_hits == 0 or (char_len < 160 and not _ORCH_ACTION_RE.search(text)))
        and (hard_hits == 0 or (char_len < 160 and not _HARD_ACTION_RE.search(text)))
    ):
        return "simple", "high", "short Q&A"

    # Multi-file / architecture / end-to-end tasks -> orchestrator.
    if orch_hits >= 1:
        conf = "high" if (orch_hits >= 2 or has_workdir) else "medium"
        parts = ["architecture/multi-file"]
        if has_workdir:
            parts.append("workdir")
        return "orchestrator", conf, ", ".join(parts)

    # Deep debugging, concurrency, security, algorithms -> hard (Neon).
    has_trace = has_code_fence and bool(_TRACEBACK_RE.search(lower))
    if hard_hits >= 1 or has_trace:
        conf = "high" if (hard_hits >= 2 or char_len >= 240 or has_trace) else "medium"
        detail = "stack trace/error" if has_trace and hard_hits == 0 else "complex reasoning/debug"
        return "hard", conf, detail

    # Standard coding, scripts, tests, reviews, longer prompts -> medium (Carbon).
    if med_hits >= 1 or has_code_fence or has_workdir_code_signal or char_len >= 260 or line_count >= 8:
        conf = "high" if (med_hits >= 2 or has_code_fence) else "medium"
        reasons: list[str] = []
        if med_hits >= 1:
            reasons.append("coding/task")
        if has_code_fence:
            reasons.append("code block")
        if has_workdir_code_signal:
            reasons.append("workdir+code")
        if not reasons:
            reasons.append(f"long prompt ({char_len} chars)")
        return "medium", conf, ", ".join(reasons)

    # Very short general prompts -> simple (Hydrogen); longer unrecognized prompts
    # fall back to medium (low confidence) to avoid undershooting complex tasks.
    if simple_hits >= 1 or char_len <= 80:
        conf = "high" if (simple_hits >= 1 or char_len <= 60) else "low"
        detail = "short Q&A" if simple_hits >= 1 else "short general prompt"
        return "simple", conf, detail

    return "medium", "low", "ambiguous general prompt"


def _extract_json_object(text: str) -> dict | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            stripped = "\n".join(lines[1:-1]).strip()

    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, RecursionError):
        pass

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(stripped[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, RecursionError):
            return None
    return None


def classify_with_llm(
    prompt: str,
    agy_bin: str,
    config: RouterConfig,
) -> tuple[str, str] | None:
    snippet = prompt[:1500].strip()
    classifier_prompt = (
        "Classify the following task into exactly one tier:\n"
        "- simple: quick factual Q&A, translation, short summary, definition.\n"
        "- medium: single-file coding, writing a function/script/test, bug fix, code review.\n"
        "- hard: deep debugging, concurrency, security audit, algorithm/optimization, math proof.\n"
        "- orchestrator: multi-file refactor, architecture redesign, migration, end-to-end build.\n\n"
        'Reply with ONLY a JSON object: {"tier": "<tier>", "reason": "<short reason>"}.\n\n'
        f"Task:\n{snippet}"
    )

    cmd = [
        agy_bin,
        "--no-server",
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--model",
        config.classifier_model,
        "--print-timeout",
        f"{config.classifier_timeout}s",
        f"--print={classifier_prompt}",
    ]

    try:
        proc = subprocess.run(
            cmd,
            env=guardrails.build_sanitized_subprocess_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=config.classifier_timeout + 5,
            check=False,
        )
    except Exception:
        return None

    outer = _extract_json_object(proc.stdout or "")
    if not outer:
        return None
    inner_text = outer.get("response")
    if not isinstance(inner_text, str):
        return None
    inner = _extract_json_object(inner_text)
    if not inner:
        return None

    tier = str(inner.get("tier") or "").strip().lower()
    if tier not in VALID_TIERS:
        return None
    reason = str(inner.get("reason") or "llm classification").strip()[:80]
    return tier, reason


def infer_task_lane(
    prompt: str,
    *,
    workdir: str | None = None,
    requested_model: str | None = None,
    source: str | None = None,
) -> str:
    """Classify a task into 'fast' or 'heavy' lane with zero token cost."""
    if (source or "").strip().lower() == "compact":
        return "fast"

    req_model, _ = resolve_model_alias(requested_model)
    if req_model and req_model != "auto":
        lowered = req_model.lower()
        if any(tok in lowered for tok in ("orchestrator", "neon", "opus")):
            return "heavy"
        return "fast"

    tier, _, _ = classify_heuristic(prompt, workdir=workdir)
    return "heavy" if tier in ("hard", "orchestrator") else "fast"


def route_task(
    prompt: str,
    *,
    workdir: str | None = None,
    requested_model: str | None = None,
    worker_model: str | None = None,
    router_config: RouterConfig | None = None,
    agy_bin: str | None = None,
) -> RouteDecision:
    cfg = router_config or RouterConfig.from_env()

    req_model, req_reason = resolve_model_alias(requested_model)
    if req_model and req_model != "auto":
        return RouteDecision(
            tier="explicit",
            model=req_model,
            reason=req_reason or "explicit",
            confidence="high",
            used_llm=False,
        )

    should_auto_route = req_model == "auto"
    if not should_auto_route:
        wrk_model, wrk_reason = resolve_model_alias(worker_model)
        if wrk_model and wrk_model != "auto":
            return RouteDecision(
                tier="explicit",
                model=wrk_model,
                reason=f"worker:{wrk_reason}",
                confidence="high",
                used_llm=False,
            )
        should_auto_route = (wrk_model == "auto") or cfg.enabled

    if not should_auto_route:
        return RouteDecision(
            tier="default",
            model=None,
            reason="cli-default",
            confidence="high",
            used_llm=False,
        )

    tier, confidence, detail = classify_heuristic(prompt, workdir=workdir)
    used_llm = False

    if cfg.llm_fallback and confidence == "low" and agy_bin:
        llm_result = classify_with_llm(prompt, agy_bin, cfg)
        if llm_result is not None:
            tier, detail = llm_result
            confidence = "medium"
            used_llm = True

    model_id = cfg.model_for_tier(tier)
    tag = f"auto:{tier}:llm" if used_llm else f"auto:{tier}"
    return RouteDecision(
        tier=tier,
        model=model_id,
        reason=f"{tag} ({detail})",
        confidence=confidence,
        used_llm=used_llm,
    )


def _cli(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(
        description="Preview Smart Model Router decision for a prompt (0 tokens spent)."
    )
    parser.add_argument("prompt", help="Prompt text to classify.")
    parser.add_argument("--workdir", default=None, help="Optional working directory.")
    parser.add_argument("--model", default=None, help="Optional requested model or alias.")
    parser.add_argument("--json", action="store_true", help="Output decision as JSON.")
    args = parser.parse_args(argv)

    cfg = RouterConfig.from_env()
    decision = route_task(
        args.prompt,
        workdir=args.workdir,
        requested_model=args.model,
        router_config=cfg,
    )

    if args.json:
        print(
            json.dumps(
                {
                    "tier": decision.tier,
                    "model": decision.model,
                    "reason": decision.reason,
                    "confidence": decision.confidence,
                    "used_llm": decision.used_llm,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(
            f"tier={decision.tier} | model={decision.model or '<default>'} | "
            f"confidence={decision.confidence} | reason={decision.reason}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
