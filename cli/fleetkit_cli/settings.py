"""Runner settings: where the estate repo is (a working tree, or a git URL the
server keeps a mirror of), where state and work dirs go, and the environment
Pulumi and Colmena run with. Read once from the environment (and the command
line); nothing here is read from the model.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path


class SettingsError(Exception):
    pass


def _read_secret(name: str) -> str | None:
    """NAME or NAME_FILE from the environment."""
    if os.environ.get(name):
        return os.environ[name]
    path = os.environ.get(f"{name}_FILE")
    if path:
        return Path(path).read_text().strip()
    return None


def _read_secret_if_there(name: str) -> str | None:
    """The file NAME names, "" while it does not exist; None when NAME is unset."""
    path = os.environ.get(name)
    if not path:
        return None
    try:
        return Path(path).read_text().strip()
    except FileNotFoundError:
        return ""


@dataclass
class GitSettings:
    url: str
    branch: str = "main"
    poll: int = 0  # seconds between fetches; 0 = only on a webhook or request
    deploy_on_push: list[str] = field(default_factory=list)  # estates
    push_mode: str = "deploy"  # or "preview": plan every push, apply on request
    trigger: str = "push"  # or "pr": deploy merged pull requests only; "verified": runs.py
    github_token: str | None = None  # statuses and comments on pull requests
    # FLEETKIT_GITHUB_TOKEN_FILE, read again for every request: a file a minter
    # rewrites (GitHub App installation tokens live one hour).
    github_token_file: str | None = None
    github_api: str = "https://api.github.com"
    public_url: str | None = None  # links from GitHub back to jobs
    # PRs into these branches are previewed too (the deploy branch always is),
    # e.g. unstable when stable is the deploy branch.
    preview_branches: list[str] = field(default_factory=list)
    webhook_secret: str | None = None
    keep: int = 5  # checkouts kept


@dataclass
class Settings:
    flake: Path | None
    state_dir: Path
    # None: the stack's backend declares passphraseRef (backends.env_for decrypts it).
    passphrase: str | None = None
    # A fallback for stacks whose Pulumi.nix names no backend.
    backend_url: str | None = None
    stack: str = "main"
    # FLEETKIT_SECRET_ROOTS. Where a stack's sops files are looked up is
    # render.secret_roots: the checkout, what its flake declares, then these.
    extra_secret_roots: list[Path] = field(default_factory=list)
    colmena: str = "colmena"
    nix: str = "nix"
    sops: str = "sops"
    pulumi_home: Path | None = None
    git: GitSettings | None = None
    prove: bool = False  # FLEETKIT_PROVE: every switch is proven (prove.py), whatever the request says
    promote: bool = False  # FLEETKIT_PROMOTE: likewise staged first and promoted (promote.py)

    def at(self, flake: Path) -> "Settings":
        """The same settings, on another checkout of the estate repo."""
        return replace(self, flake=flake)

    @classmethod
    def from_env(cls, flake: str | None = None, state_dir: str | None = None,
                 repo: str | None = None) -> "Settings":
        repo = repo or os.environ.get("FLEETKIT_REPO")
        flake_path: Path | None = None
        if not repo:
            flake_path = Path(flake or os.environ.get("FLEETKIT_FLAKE") or os.getcwd()).resolve()
            if not (flake_path / "flake.nix").is_file():
                raise SettingsError(f"{flake_path} has no flake.nix; pass --flake, set FLEETKIT_FLAKE "
                                    "or FLEETKIT_REPO")
        passphrase = _read_secret("PULUMI_CONFIG_PASSPHRASE")
        default_sd = (flake_path / ".fleet" / "fleetkit") if flake_path else Path("/var/lib/fleetkit")
        sd = Path(state_dir or os.environ.get("FLEETKIT_STATE_DIR") or default_sd)
        roots = [Path(p) for p in os.environ.get("FLEETKIT_SECRET_ROOTS", "").split(":") if p]
        home = os.environ.get("PULUMI_HOME")
        git = None
        if repo:
            git = GitSettings(
                url=repo,
                branch=os.environ.get("FLEETKIT_BRANCH", "main"),
                poll=int(os.environ.get("FLEETKIT_POLL", "0")),
                deploy_on_push=[e for e in os.environ.get("FLEETKIT_DEPLOY_ON_PUSH", "").split(",") if e],
                webhook_secret=_read_secret("FLEETKIT_WEBHOOK_SECRET"),
                push_mode=os.environ.get("FLEETKIT_PUSH_MODE", "deploy"),
                trigger=os.environ.get("FLEETKIT_TRIGGER", "push"),
                # A minted token file may not exist yet at boot (INFRA-1124): start
                # anyway, GitHub._token reads it again for every request.
                github_token=os.environ.get("FLEETKIT_GITHUB_TOKEN") or _read_secret_if_there(
                    "FLEETKIT_GITHUB_TOKEN_FILE"),
                github_token_file=None if os.environ.get("FLEETKIT_GITHUB_TOKEN")
                else os.environ.get("FLEETKIT_GITHUB_TOKEN_FILE") or None,
                github_api=os.environ.get("FLEETKIT_GITHUB_API", "https://api.github.com"),
                public_url=os.environ.get("FLEETKIT_PUBLIC_URL") or None,
                preview_branches=[b for b in os.environ.get("FLEETKIT_PREVIEW_BRANCHES", "").split(",") if b],
            )
            if git.trigger not in ("push", "pr", "verified"):
                raise SettingsError(f"FLEETKIT_TRIGGER is {git.trigger!r}; push, pr or verified")
            if git.push_mode not in ("deploy", "preview"):
                raise SettingsError(f"FLEETKIT_PUSH_MODE is {git.push_mode!r}; deploy or preview")
        return cls(
            flake=flake_path,
            state_dir=sd.resolve(),
            passphrase=passphrase,
            backend_url=os.environ.get("PULUMI_BACKEND_URL") or None,
            stack=os.environ.get("FLEETKIT_STACK", "main"),
            extra_secret_roots=roots,
            colmena=os.environ.get("FLEETKIT_COLMENA", "colmena"),
            nix=os.environ.get("FLEETKIT_NIX", "nix"),
            sops=os.environ.get("FLEETKIT_SOPS", "sops"),
            pulumi_home=Path(home) if home else None,
            git=git,
            prove=os.environ.get("FLEETKIT_PROVE", "") in ("1", "true"),
            promote=os.environ.get("FLEETKIT_PROMOTE", "") in ("1", "true"),
        )

    def base_env(self) -> dict[str, str]:
        env = {"PULUMI_SKIP_UPDATE_CHECK": "1"}
        if self.passphrase is not None:
            env["PULUMI_CONFIG_PASSPHRASE"] = self.passphrase
        for k in ("SOPS_AGE_KEY_FILE", "SOPS_AGE_KEY"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        return env
