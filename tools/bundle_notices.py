"""Licence texts and a third-party notices file for a staged Tauon bundle."""

from __future__ import annotations

import email.message
import email.parser
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
# GPL-3.0 is Tauon's own LICENSE; many packages ship no licence text
COMMON_LICENCES = ("gpl-2.0.txt", "lgpl-2.1.txt", "lgpl-3.0.txt")
LICENCE_FILE_PATTERN = re.compile(r"^(licen[cs]e|copying|notice|unlicense|copyright)", re.IGNORECASE)
MINGW_PREFIX_PATTERN = re.compile(r"^mingw-w64-(?:clang-|ucrt-)?(?:x86_64|i686|aarch64)-")
# A Homebrew keg: <prefix>/Cellar/<formula>/<version>/
KEG_PATTERN = re.compile(r"^(.*/Cellar/([^/]+)/([^/]+))/")


def path_key(path: str | os.PathLike[str]) -> str:
	return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def warn(message: str) -> None:
	print(f"warning: {message}", file=sys.stderr)


@dataclass
class Msys2Package:
	name: str
	base: str
	version: str
	licence: str
	url: str
	licence_files: list[str] = field(default_factory=list)

	@property
	def display_name(self) -> str:
		return MINGW_PREFIX_PATTERN.sub("", self.name)

	@property
	def source_url(self) -> str:
		repository = "mingw" if self.name.startswith("mingw-w64-") else "msys"
		return f"https://repo.msys2.org/{repository}/sources/{self.base}-{self.version}.src.tar.zst"


def msys2_root() -> Path | None:
	prefix = Path(sys.base_prefix).resolve()
	for directory in (prefix, *prefix.parents):
		if (directory / "var" / "lib" / "pacman" / "local").is_dir():
			return directory
	return None


def pacman_fields(path: Path) -> dict[str, list[str]]:
	fields: dict[str, list[str]] = {}
	key = None
	for line in path.read_text(encoding="utf-8").splitlines():
		if len(line) > 2 and line.startswith("%") and line.endswith("%"):
			key = line.strip("%")
			fields[key] = []
		elif not line:
			key = None
		elif key is not None:
			fields[key].append(line)
	return fields


def msys2_owners(root: Path) -> dict[str, Msys2Package]:
	"""Every file pacman installed under root, keyed by path_key, with its package."""
	owners: dict[str, Msys2Package] = {}
	for entry in sorted((root / "var" / "lib" / "pacman" / "local").iterdir()):
		if not (entry / "desc").is_file() or not (entry / "files").is_file():
			continue
		desc = pacman_fields(entry / "desc")

		def first(key: str, default: str, desc: dict[str, list[str]] = desc) -> str:
			# A field can be present with no value, such as an empty %URL%
			return next(iter(desc.get(key, [])), default)

		name = first("NAME", entry.name)
		package = Msys2Package(
			name=name,
			base=first("BASE", name),
			version=first("VERSION", ""),
			licence=" AND ".join(value.removeprefix("spdx:") for value in desc.get("LICENSE", [])) or "unknown",
			url=first("URL", ""),
		)
		for relative in pacman_fields(entry / "files").get("FILES", []):
			if relative.endswith("/"):
				continue
			if "/share/licenses/" in f"/{relative}":
				package.licence_files.append(relative)
			owners[path_key(root / relative)] = package
	return owners


def copy_licence(source: Path, destination: Path) -> None:
	destination.parent.mkdir(parents=True, exist_ok=True)
	shutil.copy2(source, destination)


def msys2_section(bundled_sources: set[str], licences_root: Path, notices_root: Path) -> list[str]:
	root = msys2_root()
	if root is None:
		warn("no MSYS2 pacman database found; bundled libraries are not attributed")
		return []
	owners = msys2_owners(root)
	root_key = path_key(root)
	packages: dict[str, Msys2Package] = {}
	unowned: list[str] = []
	for source in sorted(bundled_sources):
		package = owners.get(source)
		if package is not None:
			packages[package.name] = package
		elif source.startswith(root_key + os.sep):
			unowned.append(source)
	if unowned:
		shown = ", ".join(unowned[:10])
		warn(f"{len(unowned)} bundled files from MSYS2 belong to no package, e.g. {shown}")

	lines = [
		"Libraries and runtime files from MSYS2",
		"======================================",
		"",
		"These were copied from MSYS2 packages. Each entry gives the package's",
		"declared licence, the licence files it installed (copied below",
		f"{relative_text(licences_root / 'msys2', notices_root)}), and its source package.",
		f"Texts of the GPL and LGPL versions are in {relative_text(licences_root / 'common', notices_root)}",
		"and LICENSE.txt, for packages that install none.",
		"",
	]
	for package in sorted(packages.values(), key=lambda item: item.display_name.lower()):
		copied: list[str] = []
		for relative in package.licence_files:
			after = relative.split("/share/licenses/", 1)[1]
			destination = licences_root / "msys2" / after
			copy_licence(root / relative, destination)
			copied.append(relative_text(destination, notices_root))
		lines += [
			f"{package.display_name} {package.version}",
			f"  Licence: {package.licence}",
		]
		if package.url:
			lines.append(f"  Project: {package.url}")
		lines.append(f"  Source:  {package.source_url}")
		if copied:
			lines += [f"  Text:    {path}" for path in copied]
		else:
			lines.append("  Text:    none installed; see the source package")
		lines.append("")
	return lines


def homebrew_sbom(keg: Path, formula: str) -> dict:
	"""The source archive entry of the keg's SBOM, which Homebrew writes for what it installed."""
	try:
		packages = json.loads((keg / "sbom.spdx.json").read_text(encoding="utf-8")).get("packages", [])
	except (OSError, ValueError):
		return {}
	archives = [package for package in packages if package.get("SPDXID", "").startswith("SPDXRef-Archive-")]
	for package in archives:
		if package.get("name") == formula:
			return package
	return archives[0] if archives else {}


def homebrew_licence_files(keg: Path) -> list[tuple[Path, Path]]:
	"""Licence files in a keg, each with the path to keep below the formula's folder."""
	found: list[tuple[Path, Path]] = [
		(path, Path(path.name))
		for path in sorted(keg.iterdir())
		if path.is_file() and LICENCE_FILE_PATTERN.match(path.name)
	]
	for folder, every_file in ((keg / "share" / "licenses", True), (keg / "share" / "doc", False)):
		if folder.is_dir():
			found.extend(
				(path, path.relative_to(folder))
				for path in sorted(folder.rglob("*"))
				if path.is_file() and (every_file or LICENCE_FILE_PATTERN.match(path.name))
			)
	return found


def homebrew_section(bundled_sources: set[str], licences_root: Path, notices_root: Path) -> list[str]:
	kegs: dict[str, tuple[str, str]] = {}
	for source in bundled_sources:
		match = KEG_PATTERN.match(source)
		if match is not None:
			kegs[match.group(1)] = (match.group(2), match.group(3))
	if not kegs:
		warn("no bundled files came from Homebrew; bundled libraries are not attributed")
		return []

	lines = [
		"Libraries and programs from Homebrew",
		"====================================",
		"",
		"These were copied from Homebrew packages, which Homebrew builds from the",
		"source archive given with the patches in its formula. Each entry gives the",
		"declared licence and the licence files the package installed (copied",
		f"below {relative_text(licences_root / 'homebrew', notices_root)}). Texts of the GPL and LGPL versions",
		f"are in {relative_text(licences_root / 'common', notices_root)} and LICENSE.txt.",
		"",
	]
	for keg_path, (formula, version) in sorted(kegs.items(), key=lambda item: item[1][0].lower()):
		keg = Path(keg_path)
		sbom = homebrew_sbom(keg, formula)
		licence = next(
			(
				value
				for value in (sbom.get("licenseConcluded"), sbom.get("licenseDeclared"))
				if value and value != "NOASSERTION"
			),
			"see licence files",
		)
		lines += [f"{formula} {version}", f"  Licence: {licence}"]
		download = sbom.get("downloadLocation")
		if download and download != "NOASSERTION":
			lines.append(f"  Source:  {download}")
			checksums = [
				f"           {checksum['algorithm'].lower()} {checksum['checksumValue']}"
				for checksum in sbom.get("checksums", [])
				if checksum.get("checksumValue")
			]
			# A git source has no archive checksum; its formula pins the revision
			lines += checksums or ["           at the revision its formula pins"]
		lines.append(f"  Formula: https://formulae.brew.sh/formula/{formula}")
		copied: list[str] = []
		seen_texts: set[bytes] = set()
		for source, relative in homebrew_licence_files(keg):
			text = source.read_bytes()
			if text in seen_texts:
				continue
			seen_texts.add(text)
			destination = licences_root / "homebrew" / formula / relative
			copy_licence(source, destination)
			copied.append(relative_text(destination, notices_root))
		if copied:
			lines += [f"  Text:    {path}" for path in copied]
		else:
			lines.append("  Text:    none installed; see the source archive")
		lines.append("")
	return lines


def projectm_section(projectm: Path, licences_root: Path, notices_root: Path) -> list[str]:
	"""A projectM built from source, with the licence files its build put in share/licenses/projectm."""
	prefix = projectm.resolve().parent.parent
	commit = os.environ.get("PROJECTM_COMMIT")
	lines = [
		"projectM",
		"========",
		"",
		f"Library: {projectm.name}, built from source",
		"Licence: LGPL-2.1, with vendored code under its own licences",
		f"Source:  https://github.com/projectM-visualizer/projectm/tree/{commit or 'master'}",
	]
	if commit is None:
		warn("PROJECTM_COMMIT is not set; the notices name projectM's master branch")
	licence_folder = prefix / "share" / "licenses" / "projectm"
	copied: list[str] = []
	if licence_folder.is_dir():
		for source in sorted(path for path in licence_folder.rglob("*") if path.is_file()):
			destination = licences_root / "projectm" / source.relative_to(licence_folder)
			copy_licence(source, destination)
			copied.append(relative_text(destination, notices_root))
	if copied:
		lines += [f"Text:    {path}" for path in copied]
	else:
		warn(f"no projectM licence files in {licence_folder}")
		lines.append(f"Text:    {relative_text(licences_root / 'common' / 'lgpl-2.1.txt', notices_root)}")
	return lines


def unattributed_sources(bundled_sources: set[str]) -> None:
	"""Warn about copied files from outside the repository, the venv and Homebrew."""
	known = tuple(path_key(os.path.realpath(path)) + os.sep for path in (REPO_ROOT, sys.prefix))
	unknown = sorted(
		source
		for source in bundled_sources
		if not source.startswith(known)
		and KEG_PATTERN.match(source) is None
		# Fontconfig's config, installed outside its keg; its library is listed
		and "/etc/fonts/" not in source
	)
	if unknown:
		warn(f"{len(unknown)} bundled files have no notice, e.g. {', '.join(unknown[:10])}")


def relative_text(path: Path, notices_root: Path) -> str:
	return Path(os.path.relpath(path, notices_root)).as_posix()


def python_section(site_packages: Path, notices_root: Path) -> list[str]:
	lines = [
		"Python packages",
		"===============",
		"",
		"Licence files are kept in each package's metadata folder.",
		"",
	]
	parser = email.parser.BytesParser()
	for info in sorted(
		[*site_packages.glob("*.dist-info"), *site_packages.glob("*.egg-info")],
		key=lambda path: path.name.lower(),
	):
		metadata_path = info / "METADATA" if info.suffix == ".dist-info" else info / "PKG-INFO"
		if not metadata_path.is_file():
			continue
		with metadata_path.open("rb") as file_handle:
			metadata = parser.parse(file_handle, headersonly=True)
		name = metadata.get("Name", info.stem)
		if name.lower() == "tauon":
			continue
		licence = python_licence(metadata)
		files = sorted(path for path in info.rglob("*") if path.is_file() and LICENCE_FILE_PATTERN.match(path.name))
		lines += [f"{name} {metadata.get('Version', '')}", f"  Licence: {licence}"]
		if metadata.get("Home-page"):
			lines.append(f"  Project: {metadata.get('Home-page')}")
		if files:
			lines += [f"  Text:    {relative_text(path, notices_root)}" for path in files]
		else:
			lines.append("  Text:    none in the package metadata")
		lines.append("")
	return lines


def python_licence(metadata: email.message.Message) -> str:
	expression = metadata.get("License-Expression")
	if expression:
		return expression
	classifiers = [
		value.rsplit("::", 1)[1].strip()
		for value in metadata.get_all("Classifier", [])
		if value.startswith("License ::") and value.count("::") > 1
	]
	if classifiers:
		return ", ".join(classifiers)
	# Some packages put the whole text here
	value = (metadata.get("License") or "").strip().splitlines()
	if value and len(value[0]) <= 80:
		return value[0]
	return "see licence files"


def rust_section(manifest: Path, binary_name: str, licences_root: Path, notices_root: Path) -> list[str]:
	cargo = shutil.which("cargo")
	if cargo is None:
		warn(f"cargo not found; crates linked into {binary_name} are not attributed")
		return []
	result = subprocess.run(
		[cargo, "metadata", "--format-version", "1", "--locked", "--manifest-path", str(manifest)],
		check=False,
		capture_output=True,
		text=True,
	)
	if result.returncode != 0:
		warn(f"cargo metadata failed; crates linked into {binary_name} are not attributed: {result.stderr.strip()}")
		return []
	data = json.loads(result.stdout)
	packages = {package["id"]: package for package in data["packages"]}
	nodes = {node["id"]: node for node in data["resolve"]["nodes"]}
	# Normal dependencies only: build scripts and tests aren't linked in
	root = data["resolve"]["root"]
	linked: set[str] = set()
	pending = [root]
	while pending:
		for dependency in nodes[pending.pop()]["deps"]:
			if any(kind["kind"] is None for kind in dependency["dep_kinds"]) and dependency["pkg"] not in linked:
				linked.add(dependency["pkg"])
				pending.append(dependency["pkg"])

	lines = [
		f"Rust crates in {binary_name}",
		"=" * len(f"Rust crates in {binary_name}"),
		"",
		f"{binary_name} is part of Tauon. It statically links these crates,",
		"listed from its Cargo.lock for every target platform.",
		"",
	]
	for package in sorted((packages[package_id] for package_id in linked), key=lambda item: item["name"]):
		label = f"{package['name']}-{package['version']}"
		crate_root = Path(package["manifest_path"]).parent
		copied: list[str] = []
		for source in sorted(crate_root.iterdir()):
			if source.is_file() and LICENCE_FILE_PATTERN.match(source.name):
				destination = licences_root / "rust" / label / source.name
				copy_licence(source, destination)
				copied.append(relative_text(destination, notices_root))
		lines += [f"{package['name']} {package['version']}", f"  Licence: {package.get('license') or 'see licence files'}"]
		if package.get("repository"):
			lines.append(f"  Source:  {package['repository']}")
		if copied:
			lines += [f"  Text:    {path}" for path in copied]
		else:
			lines.append("  Text:    none in the crate")
		lines.append("")
	return lines


def ffmpeg_section(ffmpeg: Path, notices_root: Path) -> list[str]:
	lines = ["FFmpeg", "======", ""]
	try:
		output = subprocess.run(
			[str(ffmpeg), "-hide_banner", "-version"], check=False, capture_output=True, text=True, timeout=60
		).stdout
	except (OSError, subprocess.TimeoutExpired):
		output = ""
	lines += [line for line in output.splitlines() if line.startswith(("ffmpeg version", "configuration:"))]
	if output:
		lines.append("")
	lines.append(f"Program: {relative_text(ffmpeg, notices_root)}")
	licence = ffmpeg.with_name("ffmpeg-LICENSE.txt")
	if licence.is_file():
		lines.append(f"Licence: {relative_text(licence, notices_root)}")
	lines += ["Source:  https://ffmpeg.org/download.html", ""]
	return lines


def fonts_section(fonts: Path, notices_root: Path) -> list[str]:
	font_files = sorted(path.name for path in fonts.glob("*") if path.suffix.lower() in {".ttf", ".otf"})
	if not font_files:
		return []
	licences = sorted(path for path in fonts.iterdir() if path.is_file() and LICENCE_FILE_PATTERN.match(path.name))
	if not licences:
		warn("bundled fonts have no licence files beside them")
	lines = ["Fonts", "=====", ""]
	lines += [f"  {name}" for name in font_files]
	lines.append("")
	lines += [f"Licence: {relative_text(path, notices_root)}" for path in licences]
	lines += ["Source:  https://notofonts.github.io", ""]
	return lines


def write_notices(
	*,
	platform_name: str,
	version: str,
	notices_root: Path,
	licences_root: Path,
	tauon_package: Path,
	bundled_sources: set[str],
	projectm: Path | None = None,
) -> None:
	copy_licence(REPO_ROOT / "LICENSE", notices_root / "LICENSE.txt")
	if platform_name in {"windows", "macos"}:
		for name in COMMON_LICENCES:
			copy_licence(REPO_ROOT / "extra" / "licenses" / name, licences_root / "common" / name)

	lines = [
		f"Tauon {version}",
		"Copyright (C) Taiko2k and the Tauon contributors",
		"",
		"Tauon is free software under the GNU General Public License, version 3",
		"or later; see LICENSE.txt. It comes with absolutely no warranty.",
		f"Source: https://github.com/Taiko2k/Tauon/tree/v{version}",
		"",
		"This bundle also contains the third-party software listed below, each",
		"under its own licence.",
	]
	sections: list[list[str]] = []
	executable_suffix = ".exe" if platform_name == "windows" else ""
	ffmpeg = tauon_package / f"ffmpeg{executable_suffix}"
	if ffmpeg.is_file():
		sections.append(ffmpeg_section(ffmpeg, notices_root))
	solver_name = f"lrclib-solver{executable_suffix}"
	if (tauon_package / solver_name).is_file():
		manifest = REPO_ROOT / "src" / "lrclib-solver" / "Cargo.toml"
		sections.append(rust_section(manifest, solver_name, licences_root, notices_root))
	sections.append(fonts_section(tauon_package / "fonts", notices_root))
	if platform_name == "windows":
		sections.append(msys2_section(bundled_sources, licences_root, notices_root))
	elif platform_name == "macos":
		if projectm is not None:
			sections.append(projectm_section(projectm, licences_root, notices_root))
		sections.append(homebrew_section(bundled_sources, licences_root, notices_root))
		unattributed_sources(bundled_sources)
	else:
		warn(f"shared libraries in the {platform_name} bundle are not attributed yet")
	sections.append(python_section(tauon_package.parent, notices_root))
	for section in sections:
		while section and not section[-1]:
			section.pop()
		if section:
			lines += ["", "", *section]

	text = "\n".join(lines).rstrip() + "\n"
	newline = "\r\n" if platform_name == "windows" else "\n"
	(notices_root / "THIRD-PARTY-NOTICES.txt").write_text(text, encoding="utf-8", newline=newline)
