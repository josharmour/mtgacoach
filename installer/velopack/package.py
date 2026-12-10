"""Build a native Velopack package for MTGA Coach Open."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STAGE = ROOT / "dist" / "managed"
RELEASES = ROOT / "dist" / "feed"
OUTPUT = ROOT / "dist" / "publish"


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def prepare_icon(rid: str) -> Path:
    if rid.startswith("win"):
        return ROOT / "mtga_coach.ico"
    png = ROOT / "assets/icon.png"
    if rid.startswith("linux"):
        return png
    icons = ROOT / "dist/CoachOpen.iconset"
    icons.mkdir(parents=True, exist_ok=True)
    for size in (16, 32, 128, 256, 512):
        for scale, suffix in ((1, ""), (2, "@2x")):
            run(
                "sips",
                "-z",
                size * scale,
                size * scale,
                png,
                "--out",
                icons / f"icon_{size}x{size}{suffix}.png",
                stdout=subprocess.DEVNULL,
            )
    icon = ROOT / "dist/CoachOpen.icns"
    run("iconutil", "-c", "icns", icons, "-o", icon)
    return icon


def make_per_user_mac_installer(pkg: Path) -> None:
    with tempfile.TemporaryDirectory(dir=pkg.parent) as temp:
        expanded = Path(temp) / "expanded"
        run("pkgutil", "--expand", pkg, expanded)
        distribution = expanded / "Distribution"
        xml = ET.parse(distribution)
        domains = xml.find("domains")
        if domains is not None:
            domains.set("enable_anywhere", "false")
            domains.set("enable_localSystem", "false")
            xml.write(distribution, encoding="utf-8", xml_declaration=True)
        (component,) = expanded.glob("*.pkg/PackageInfo")
        info = ET.parse(component)
        info.getroot().set("auth", "none")
        bundle_paths = (Path(b.attrib["path"]) for b in info.findall("bundle"))
        apps = [path for path in bundle_paths if path.parent == Path(".") and path.suffix == ".app"]
        app_path = apps[0]
        info.write(component, encoding="utf-8", xml_declaration=True)
        postinstall = component.parent / "Scripts/postinstall"
        postinstall.write_text(
            '#!/bin/sh\nif [ -z "${COMMAND_LINE_INSTALL:-}" ]; then\n'
            f'    VELOPACK_FIRSTRUN=1 /usr/bin/open "$2"/{shlex.quote(app_path.name)}\nfi\nexit 0\n'
        )
        output = Path(temp) / pkg.name
        run("pkgutil", "--flatten", expanded, output)
        output.replace(pkg)


_PRE_CANON = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "c": "rc", "rc": "rc"}
_PEP440_EQUIV_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:[._-]?(alpha|beta|rc|a|b|c)[._-]?(\d+))?$",
    re.IGNORECASE,
)


def normalize_pep440_version(raw: str | None) -> str:
    """Canonicalize SemVer2 and PEP 440 spellings (e.g. '5.0.0-alpha.1' == '5.0.0a1')."""
    text = str(raw or "").strip()
    match = _PEP440_EQUIV_RE.fullmatch(text)
    if not match:
        return text
    base = f"{int(match.group(1))}.{int(match.group(2))}.{int(match.group(3))}"
    if match.group(4) is not None:
        return f"{base}{_PRE_CANON[match.group(4).lower()]}{int(match.group(5))}"
    return base


def verify_wheel_version(wheel: Path, version: str) -> None:
    """Verify the built wheel's METADATA Version matches the SemVer2 release version."""
    with zipfile.ZipFile(wheel) as archive:
        metadata = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        wheel_version = BytesParser().parsebytes(archive.read(metadata))["Version"]
    if normalize_pep440_version(wheel_version) != normalize_pep440_version(version):
        raise RuntimeError(
            f"App version {wheel_version!r} and package version {version!r} differ; "
            "stamp the release version before building the wheel"
        )


def main() -> None:
    rid, version = sys.argv[1:3]
    channel = f"open-{rid}"
    if rid not in ("win-x64", "linux-x64", "osx-arm64"):
        raise ValueError(rid)

    for folder in (STAGE, RELEASES, OUTPUT):
        if folder.exists():
            shutil.rmtree(folder)
    RELEASES.mkdir(parents=True, exist_ok=True)
    STAGE.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)

    wheel = next((ROOT / "dist").glob("arenamcp-*.whl"))
    verify_wheel_version(wheel, version)
    run(
        "dotnet",
        "publish",
        ROOT / "installer/velopack/MTGACoachOpen.csproj",
        "-c",
        "Release",
        "-r",
        rid,
        "-o",
        STAGE,
    )
    if rid.startswith("win"):
        shutil.copyfile(ROOT / "mtga_coach.ico", STAGE / "mtga_coach.ico")

    runtime = STAGE / "runtime"
    target = ROOT / "dist" / "cpython"
    if target.exists():
        shutil.rmtree(target)
    run("uv", "python", "install", "3.11", "--no-bin", "--install-dir", target)
    portable = next(p for p in target.glob("cpython-*") if p.is_dir())
    shutil.copytree(portable, runtime, symlinks=True)
    exe = runtime / ("python.exe" if rid.startswith("win") else "bin/python3")
    run("uv", "pip", "install", "--break-system-packages", "--python", exe, str(wheel))

    (STAGE / "coach-release.json").write_text(
        json.dumps(
            {
                "channel": channel,
                "version": version,
                "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            }
        ),
        encoding="utf-8",
    )

    main_exe = "MTGACoachOpen.exe" if rid.startswith("win") else "MTGACoachOpen"
    run(exe, "-I", "-m", "arenamcp.desktop", "--version", cwd=STAGE)

    pack_args = [
        "vpk",
        "pack",
        "--packId",
        "MTGACoachOpen",
        "--packTitle",
        "MTGA Coach Open",
        "--packVersion",
        version,
        "--mainExe",
        main_exe,
        "--channel",
        channel,
        "--runtime",
        rid,
        "--packDir",
        STAGE,
        "--outputDir",
        RELEASES,
        "--icon",
        prepare_icon(rid),
    ]
    if not rid.startswith("linux"):
        pack_args.append("--noPortable")
    if rid.startswith("osx-"):
        pack_args.extend(["--instWelcome", ROOT / "installer/velopack/mac-welcome.txt"])
    run(*pack_args)
    if rid.startswith("osx-"):
        make_per_user_mac_installer(next(RELEASES.glob("*-Setup.pkg")))

    for path in RELEASES.iterdir():
        if path.suffix in {".nupkg", ".AppImage", ".exe", ".pkg"} or path.name == f"releases.{channel}.json":
            path.replace(OUTPUT / path.name)


if __name__ == "__main__":
    main()
