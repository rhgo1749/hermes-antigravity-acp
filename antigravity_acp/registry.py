from __future__ import annotations

import platform
from dataclasses import dataclass

VERSION = "1.5.2"
# Default runtime since issue #211 (v0.13.0 Plan B): the same first-party feed
# channel that advertises this standalone version also serves the newer
# ``antigravity`` CLI distribution, and the unified-CLI table below is now the
# default selection. The standalone table above survives as the explicit
# opt-out lane (installer/login driver/mux ``--runtime standalone`` or
# ``ACP_MUX_RUNTIME=standalone``), pinned byte-for-byte as before.
CLI_VERSION = "1.6.2"

# The SHA-256 digests below are the publisher digests published by Google's
# first-party Antigravity ACP update feed channel that advertises this
# version:
#   https://dl.google.com/agy-extensions/releases/acp/feed/v1/next/1.5.0/acp_next.json
# (fetched on 2026-11-18 and cross-checked digest-for-digest against the
# upstream ACP registry entry for antigravity-acp 1.5.2,
# agentclientprotocol/registry@e29b5bf3bfd8756db5d901690b43dc31e926ccd5;
# the feed's darwin-x86_64 target is intentionally not adopted here — this
# project's supported platform set is unchanged at five targets). Google
# publishes no detached checksum file for the archive URLs themselves; the
# feed JSON is the only first-party digest source. Google offered no digest
# feed for the formerly pinned 1.4.0, so pins only ever move to versions
# with verifiable first-party digests rather than pinning unverified bytes.
# Rotation policy: fetch the feed for the intended version and change
# VERSION and every digest together in one reviewed commit; never hand-edit
# a digest and never promote a locally computed hash to publisher status.


@dataclass(frozen=True)
class Distribution:
    url: str
    executable: str
    sha256: str
    args: tuple[str, ...] = ()


_DISTRIBUTIONS: dict[tuple[str, str], Distribution] = {
    ("linux", "x86_64"): Distribution(
        url=(
            "https://dl.google.com/agy-extensions/releases/linux/"
            f"agy-acp-server-{VERSION}-linux-x86_64.zip"
        ),
        executable="agy_acp_server.par",
        sha256=("99dd8612450805011619d7b8447ce374c289e00549d8557f36790e1dd6256852"),
        args=("--uid=",),
    ),
    ("linux", "aarch64"): Distribution(
        url=(
            "https://dl.google.com/agy-extensions/releases/linux/"
            f"agy-acp-server-{VERSION}-linux-arm64.zip"
        ),
        executable="agy_acp_server.par",
        sha256=("e729e05ef54ef0763e48900032466b47fa7c9939cde257f93ba49410ab577acb"),
        args=("--uid=",),
    ),
    ("darwin", "arm64"): Distribution(
        url=(
            "https://dl.google.com/agy-extensions/releases/macos/"
            f"agy-acp-server-{VERSION}-darwin-arm64.zip"
        ),
        executable="agy_acp_server.par",
        sha256=("123a16d5c40a8ac99e20f01a62b68dd860fd96b1c528dfb8eaa37ca8733d4845"),
    ),
    ("windows", "amd64"): Distribution(
        url=(
            "https://dl.google.com/agy-extensions/releases/windows/"
            f"agy-acp-server-{VERSION}-windows-x86_64.zip"
        ),
        executable="agy_acp_server.exe",
        sha256=("5cbadd4f4df698572473d8890fc26ec2dc1724501f06e3a963941daec2bd21d6"),
    ),
    ("windows", "arm64"): Distribution(
        url=(
            "https://dl.google.com/agy-extensions/releases/windows/"
            f"agy-acp-server-{VERSION}-windows-arm64.zip"
        ),
        executable="agy_acp_server.exe",
        sha256=("8a4b2ea8df2ffefae33309348752e9119d21a6d36090c0eb48631c2e8f5781ab"),
    ),
}


def resolve_distribution(system: str | None = None, machine: str | None = None) -> Distribution:
    return _resolve(_DISTRIBUTIONS, system, machine)


# Opt-in unified-CLI runtime table (issue #204). Same provenance rules as the
# standalone digests above: these are the publisher digests from Google's
# first-party ACP update feed channel that advertises this CLI version —
#   https://dl.google.com/agy-extensions/releases/acp/feed/v1/next/1.5.2/acp_next.json
# (sourced from the upstream ACP registry entry for antigravity-acp 1.6.2,
# agentclientprotocol/registry@606de07c92aa205a27284af2a1d8caa5aab7127b,
# fetched 2026-12-23 and cross-checked digest-for-digest against the five
# downloaded archives; next/1.5.2/acp_next.json still served 1.5.29). The
# feed's darwin-x86_64 target is intentionally not adopted here — this
# project's supported platform set stays at five targets, exactly as for the
# standalone table. Linux/macOS distribute ``.tar.gz`` archives holding a
# single ``antigravity`` binary (no companion harness file); Windows
# distributes raw ``.exe`` binaries. Every distribution carries the ACP
# launch args from the feed's own command contract. Since issue #211
# (v0.13.0 Plan B) this table is selected by DEFAULT (installer/login driver/mux
# ``--runtime cli``, or a mux declaration left unset/empty); the explicit
# standalone opt-out never reads it.
_CLI_BASE_URL = "https://storage.googleapis.com/antigravity-public/antigravity-cli/1.6.2-5702762789470208"
_CLI_ARGS = ("acp", "--process-per-session")

_CLI_DISTRIBUTIONS: dict[tuple[str, str], Distribution] = {
    ("linux", "x86_64"): Distribution(
        url=f"{_CLI_BASE_URL}/linux-x64/cli_linux_x64.tar.gz",
        executable="antigravity",
        sha256=("5d27b2b25f8a142815bf412d9a0bbde5e0cba4839f04616e6032f142b190736a"),
        args=_CLI_ARGS,
    ),
    ("linux", "aarch64"): Distribution(
        url=f"{_CLI_BASE_URL}/linux-arm/cli_linux_arm64.tar.gz",
        executable="antigravity",
        sha256=("857296f25ea145a2f435690a67bb9b5ffabcf1d6d9841be3d03a3a0cd0b25a69"),
        args=_CLI_ARGS,
    ),
    ("darwin", "arm64"): Distribution(
        url=f"{_CLI_BASE_URL}/darwin-arm/cli_mac_arm64.tar.gz",
        executable="antigravity",
        sha256=("4efcdc73c64d8b4021f0eab2b448da902fad8d7398c632fc32de66964e82e59a"),
        args=_CLI_ARGS,
    ),
    ("windows", "amd64"): Distribution(
        url=f"{_CLI_BASE_URL}/windows-x64/cli_windows_x64.exe",
        executable="cli_windows_x64.exe",
        sha256=("3f01a04dff7563f0d88090016de55a3efcbc30fce91b129b0e74565474eb1054"),
        args=_CLI_ARGS,
    ),
    ("windows", "arm64"): Distribution(
        url=f"{_CLI_BASE_URL}/windows-arm/cli_windows_arm64.exe",
        executable="cli_windows_arm64.exe",
        sha256=("ca742caff430143c711c7d8742351ec5a40683a6160f6b9649d47fb36ccc8e3e"),
        args=_CLI_ARGS,
    ),
}


def resolve_cli_distribution(system: str | None = None, machine: str | None = None) -> Distribution:
    """The opt-in unified-CLI distribution for this platform (issue #204)."""
    return _resolve(_CLI_DISTRIBUTIONS, system, machine)


def _canonical_platform(system: str | None, machine: str | None) -> tuple[str, str]:
    sys_name = (system or platform.system()).strip().lower()
    mach_name = (machine or platform.machine()).strip().lower()
    aliases = {
        "x86-64": "amd64" if sys_name == "windows" else "x86_64",
        "x64": "amd64" if sys_name == "windows" else "x86_64",
        "x86_64": "amd64" if sys_name == "windows" else "x86_64",
        "amd64": "amd64" if sys_name == "windows" else "x86_64",
        "aarch64": "arm64" if sys_name in {"darwin", "windows"} else "aarch64",
        "arm64": "arm64" if sys_name in {"darwin", "windows"} else "aarch64",
    }
    return sys_name, aliases.get(mach_name, mach_name)


def _resolve(
    table: dict[tuple[str, str], Distribution], system: str | None, machine: str | None
) -> Distribution:
    sys_name, mach_name = _canonical_platform(system, machine)
    try:
        return table[(sys_name, mach_name)]
    except KeyError as exc:
        supported = ", ".join(f"{s}/{m}" for s, m in sorted(table))
        raise RuntimeError(f"Unsupported platform {sys_name}/{mach_name}. Supported: {supported}") from exc
