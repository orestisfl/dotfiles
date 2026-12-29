"""Root-owned files staged under ~/.local/share/root-staging.

Each staged file's path mirrors its install path (STAGING_DIR/etc/foo.conf →
/etc/foo.conf); this domain diffs the tree against `/` and installs the drift
(plus matching reload commands) in a single pkexec batch.

Installed files that start with MARKER but are no longer staged (deleted from
the source, or a per-host template that now renders empty) are removed in the
same batch.

"Staged" means managed by chezmoi and present: chezmoi leaves a file behind in
the staging tree when its source is deleted, and such a leftover must neither
be installed nor keep its /etc copy alive.
"""

from __future__ import annotations

import filecmp
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# Chezmoi-rendered tree of files that ship to root-owned destinations under /.
STAGING_DIR = Path.home() / ".local" / "share" / "root-staging"

# First line of every staged file that this domain may also delete.
MARKER = b"# Managed by chezmoi: ~/.local/share/root-staging"
# Where installed files are looked for when pruning.
PRUNE_ROOTS = (Path("/etc"),)
_UNIT_DIRS = (Path("/etc/systemd/system"), Path("/etc/systemd/user"))


@dataclass(frozen=True)
class _EtcReloadRule:
    prefix: str  # destination path prefix that triggers this reload
    command: str  # bash command appended to the pkexec batch
    label: str  # short tag for `human_summary` (no shell quoting)


# Reload commands run as root inside the etc pkexec batch (no extra prompt).
_ETC_RELOAD_RULES = (
    _EtcReloadRule("/etc/systemd/system/", "systemctl daemon-reload", "daemon-reload"),
    _EtcReloadRule(
        "/etc/tlp.d/",
        "systemctl try-reload-or-restart tlp.service",
        "tlp reload",
    ),
    _EtcReloadRule(
        "/etc/NetworkManager/conf.d/",
        "systemctl reload NetworkManager",
        "NetworkManager reload",
    ),
    # After daemon-reload (rules run in order), so docker.slice is loaded.
    _EtcReloadRule(
        "/etc/docker/", "systemctl try-restart docker.service", "docker restart"
    ),
    _EtcReloadRule("/etc/sysctl.d/", "sysctl --quiet --system", "sysctl"),
    _EtcReloadRule("/etc/tmpfiles.d/", "systemd-tmpfiles --create", "tmpfiles"),
    _EtcReloadRule(
        "/etc/systemd/zram-generator.conf",
        # Starts zram0 when first configured; a size change applies at boot.
        "systemctl daemon-reload && { systemctl start systemd-zram-setup@zram0.service || true; }",
        "zram",
    ),
)


def _etc_reloads(dests: list[Path]) -> list[_EtcReloadRule]:
    return [
        r for r in _ETC_RELOAD_RULES if any(str(d).startswith(r.prefix) for d in dests)
    ]


@dataclass
class EtcPlan:
    # (src under STAGING_DIR, dest under /). Order preserved (sorted by src).
    to_install: list[tuple[Path, Path]] = field(default_factory=list)
    # Installed files with MARKER that nothing stages any more.
    to_remove: list[Path] = field(default_factory=list)

    def has_actions(self) -> bool:
        return bool(self.to_install or self.to_remove)

    def is_empty(self) -> bool:
        return not self.has_actions()

    @property
    def action_count(self) -> int:
        return len(self.to_install) + len(self.to_remove)

    def clean_extras(self) -> list[str]:
        return []

    def warnings(self) -> list[str]:
        return []

    @property
    def _dests(self) -> list[Path]:
        return [dest for _, dest in self.to_install] + self.to_remove

    def shell_command(self) -> str:
        # One pkexec for the whole batch: a single polkit prompt.
        if not self.has_actions():
            return ""
        cmds = [
            f"install -Dm644 {shlex.quote(str(src))} {shlex.quote(str(dest))}"
            for src, dest in self.to_install
        ]
        for dest in self.to_remove:
            cmd = f"rm -f {shlex.quote(str(dest))}"
            # A unit's drop-in dir goes with its last file; any other dir (sysctl.d, tmpfiles.d...) may belong to a
            # package.
            if dest.parent.parent in _UNIT_DIRS and dest.parent.name.endswith(".d"):
                cmd += f" && rmdir --ignore-fail-on-non-empty {shlex.quote(str(dest.parent))}"
            cmds.append(cmd)
        cmds.extend(r.command for r in _etc_reloads(self._dests))
        return f"pkexec sh -c {shlex.quote(' && '.join(cmds))}"

    def human_summary(self) -> str:
        lines = [f"  ~ {dest}" for _, dest in self.to_install]
        lines.extend(f"  - {dest}" for dest in self.to_remove)
        labels = [r.label for r in _etc_reloads(self._dests)]
        if labels:
            lines.append(f"  (then: {', '.join(labels)})")
        return "\n".join(lines)


def _has_marker(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(len(MARKER)) == MARKER
    except OSError:
        return False


def _installed_managed() -> list[Path]:
    found = []
    for root in PRUNE_ROOTS:
        for dirpath, _dirs, files in os.walk(root, onerror=lambda _e: None):
            for name in files:
                path = Path(dirpath) / name
                if not path.is_symlink() and path.is_file() and _has_marker(path):
                    found.append(path)
    return sorted(found)


def _staged_sources() -> list[Path]:
    """Files under STAGING_DIR that chezmoi manages and has rendered.

    `chezmoi managed` also lists a template that renders empty on this host,
    whose target chezmoi removes: hence the is_file() check.
    """
    if not shutil.which("chezmoi"):
        raise SystemExit("sync etc: chezmoi not on PATH; cannot tell staged files")
    proc = subprocess.run(
        ["chezmoi", "managed", "--include=files", "--path-style=absolute"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        # Never guess: a wrong staged set would prune installed files.
        raise SystemExit(f"sync etc: chezmoi managed failed:\n{proc.stderr.strip()}")
    paths = (Path(line) for line in proc.stdout.splitlines())
    return sorted(p for p in paths if p.is_relative_to(STAGING_DIR) and p.is_file())


def compute_etc_plan() -> EtcPlan:
    plan = EtcPlan()
    if not STAGING_DIR.is_dir():
        # Without a staging tree, pruning would remove every managed file.
        return plan
    sources = _staged_sources()
    staged = {Path("/") / src.relative_to(STAGING_DIR) for src in sources}
    plan.to_remove = [dest for dest in _installed_managed() if dest not in staged]
    for src in sources:
        rel = src.relative_to(STAGING_DIR)
        dest = Path("/") / rel
        try:
            if dest.is_file() and filecmp.cmp(src, dest, shallow=False):
                continue
        except OSError:
            # Can't confirm equality (root-owned); assume drift and overwrite.
            pass
        plan.to_install.append((src, dest))
    return plan


def check() -> int:
    # No manifest to validate; report the staging dir state for visibility.
    if not STAGING_DIR.is_dir():
        print(f"sync etc: staging dir {STAGING_DIR} does not exist (nothing to do)")
        return 0
    n = sum(1 for p in STAGING_DIR.rglob("*") if p.is_file())
    print(f"sync etc: {n} staged file(s) under {STAGING_DIR}")
    return 0
