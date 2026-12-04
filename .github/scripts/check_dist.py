"""Check the built distributions before they are uploaded.

Usage: check_dist.py <dir with the mnemo-protocol dist> <dir with the mnemo-protocol-mcp dist>

Run by ci.yml on every pull request and by publish.yml on the exact files it
uploads. Fails unless:
  * each directory holds exactly one wheel and one sdist, of the same version;
  * the SDK wheel holds only mnemo_sdk/ and its metadata;
  * the companion wheel holds exactly its five metadata files, its one
    dependency is exactly mnemo-protocol[mcp]==<that version>, its one console
    script is the SDK's, and its licence file is the repository LICENSE;
  * the companion sdist holds only its licence, readme and metadata;
  * neither is marked "Private :: Do Not Upload".

It guards against mistakes in this repository. It is not a defence against a
compromised build tool.
"""

import email.parser
import glob
import sys
import tarfile
import zipfile


def one(pattern):
    found = glob.glob(pattern)
    if len(found) != 1:
        sys.exit(f"expected exactly one file matching {pattern}, found {found}")
    return found[0]


def clean(names):
    """No absolute path, no parent reference, no duplicate."""
    for name in names:
        if name.startswith("/") or ".." in name.split("/") or "\\" in name:
            sys.exit(f"unsafe path in archive: {name!r}")
    if len(set(names)) != len(names):
        sys.exit("duplicate file names in archive")


def metadata(archive, prefix):
    return email.parser.Parser().parsestr(archive.read(prefix + "METADATA").decode("utf-8"))


def entry_points(archive, prefix, names):
    if prefix + "entry_points.txt" not in names:
        return []
    text = archive.read(prefix + "entry_points.txt").decode("utf-8")
    return [line.strip() for line in text.splitlines() if line.strip()]


SCRIPT = ["[console_scripts]", "mnemo-protocol-mcp = mnemo_sdk.mcp:main"]


def main(sdk_dir, companion_dir):
    sdk_path = one(f"{sdk_dir}/mnemo_protocol-*.whl")
    version = sdk_path.rsplit("/", 1)[-1].split("-")[1]
    sdk = zipfile.ZipFile(sdk_path)
    names = sdk.namelist()
    clean(names)
    info = f"mnemo_protocol-{version}.dist-info/"
    bad = [n for n in names if not (n.startswith("mnemo_sdk/") or n.startswith(info))]
    if bad:
        sys.exit(f"unexpected files in the mnemo-protocol wheel: {bad}")
    sdk_meta = metadata(sdk, info)
    if (sdk_meta["Name"], sdk_meta["Version"]) != ("mnemo-protocol", version):
        sys.exit(f"the SDK wheel is not mnemo-protocol {version}")
    if entry_points(sdk, info, names) != SCRIPT:
        sys.exit(f"unexpected entry points in mnemo-protocol: {entry_points(sdk, info, names)}")
    one(f"{sdk_dir}/mnemo_protocol-{version}.tar.gz")

    companion = zipfile.ZipFile(one(f"{companion_dir}/mnemo_protocol_mcp-{version}-*.whl"))
    names = companion.namelist()
    clean(names)
    info = f"mnemo_protocol_mcp-{version}.dist-info/"
    allowed = {info + n for n in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE")}
    if set(names) != allowed:
        sys.exit(f"mnemo-protocol-mcp must hold exactly its five metadata files, found: {sorted(names)}")
    meta = metadata(companion, info)
    if (meta["Name"], meta["Version"]) != ("mnemo-protocol-mcp", version):
        sys.exit(f"mnemo-protocol-mcp must be version {version}: {meta['Name']} {meta['Version']}")
    requires = meta.get_all("Requires-Dist") or []
    if requires != [f"mnemo-protocol[mcp]=={version}"]:
        sys.exit(f"mnemo-protocol-mcp must depend on exactly mnemo-protocol[mcp]=={version}, found: {requires}")
    if entry_points(companion, info, names) != SCRIPT:
        sys.exit(f"unexpected entry points in mnemo-protocol-mcp: {entry_points(companion, info, names)}")
    if companion.read(info + "licenses/LICENSE") != open("LICENSE", "rb").read():
        sys.exit("the licence in mnemo-protocol-mcp differs from LICENSE")
    sdist = tarfile.open(one(f"{companion_dir}/mnemo_protocol_mcp-{version}.tar.gz"))
    top = f"mnemo_protocol_mcp-{version}/"
    members = sdist.getnames()
    clean(members)
    extra = sorted(set(members) - {top + n for n in ("LICENSE", "README.md", "pyproject.toml", "PKG-INFO", ".gitignore")}
                   - {top.rstrip("/")})
    if extra:
        sys.exit(f"the mnemo-protocol-mcp sdist must hold only its licence, readme and metadata, found: {extra}")

    for label, text in (("mnemo-protocol", sdk_meta), ("mnemo-protocol-mcp", meta)):
        if "Private :: Do Not Upload" in (text.get_all("Classifier") or []):
            sys.exit(f"{label} must not carry Private :: Do Not Upload")
    print(f"OK: mnemo-protocol {version} ({len(sdk.namelist())} files) and "
          f"mnemo-protocol-mcp {version} (metadata only, requires {requires[0]})")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
