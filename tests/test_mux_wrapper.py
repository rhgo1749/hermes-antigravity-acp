"""Guards for the portable Antigravity ACP mux launcher."""

from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "antigravity-acp-mux"


def test_wrapper_has_no_machine_specific_home_paths() -> None:
    source = WRAPPER.read_text(encoding="utf-8")
    assert "/home/" not in source
    assert "command -v antigravity-acp-official" in source
    assert '"$self_dir/antigravity-acp-mux.py"' in source


def test_wrapper_shell_syntax() -> None:
    completed = subprocess.run(
        ["sh", "-n", str(WRAPPER)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def _run_wrapper_resolution(
    tmp_path,
    *,
    create_launchers: tuple[str, ...],
    on_path: bool,
    extra_env: dict[str, str],
) -> tuple[int, str, str]:
    import shutil

    self_dir = tmp_path / "self"
    self_dir.mkdir(parents=True)
    wrapper = self_dir / "antigravity-acp-mux"
    shutil.copy2(WRAPPER, wrapper)
    wrapper.chmod(0o755)
    (self_dir / "antigravity-acp-mux.py").write_text(
        "import os, sys\nprint(os.environ.get('ACP_MUX_PAR', ''))\n",
        encoding="utf-8",
    )
    path_dir = tmp_path / "path-bin"
    path_dir.mkdir()
    target_dir = path_dir if on_path else self_dir
    for name in create_launchers:
        launcher = target_dir / name
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755)

    env = {"PATH": f"{path_dir}:/usr/bin:/bin", "PYTHON": shutil.which("python3") or "python3"}
    env.update(extra_env)
    completed = subprocess.run(
        [str(wrapper)],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    return completed.returncode, completed.stdout.strip(), completed.stderr.strip()


def test_wrapper_resolves_cli_by_default_and_standalone_on_optout(tmp_path) -> None:
    rc, out, err = _run_wrapper_resolution(
        tmp_path / "cli_path",
        create_launchers=("antigravity-acp-cli",),
        on_path=True,
        extra_env={},
    )
    assert rc == 0, err
    assert out.endswith("/path-bin/antigravity-acp-cli")

    rc, out, err = _run_wrapper_resolution(
        tmp_path / "standalone_path",
        create_launchers=("antigravity-acp-official",),
        on_path=True,
        extra_env={"ACP_MUX_RUNTIME": "standalone"},
    )
    assert rc == 0, err
    assert out.endswith("/path-bin/antigravity-acp-official")

    rc, out, err = _run_wrapper_resolution(
        tmp_path / "cli_self_dir",
        create_launchers=("antigravity-acp-cli",),
        on_path=False,
        extra_env={},
    )
    assert rc == 0, err
    assert out.endswith("/self/antigravity-acp-cli")

    rc, _out, err = _run_wrapper_resolution(
        tmp_path / "cli_missing_not_standalone",
        create_launchers=("antigravity-acp-official",),
        on_path=True,
        extra_env={"ACP_MUX_RUNTIME": "cli"},
    )
    assert rc == 2
    assert "antigravity-acp-cli" in err
