"""Publish successful PickupCard Build artifacts to CurseForge."""

import argparse
from dataclasses import dataclass
from hashlib import file_digest
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import tomllib
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile


PROJECT = 1705550
AUTHOR_API = "https://minecraft.curseforge.com/api"
PUBLIC_SITE = "https://www.curseforge.com"
PUBLIC_FILES = f"{PUBLIC_SITE}/api/v1/mods/{PROJECT}/files"
DEPENDENCIES = {
    "fabric-api": ("fabric-api", 306612),
    "forgeconfigapiport": ("forge-config-api-port", 547434),
}
BUILT_IN = {"minecraft", "java", "fabricloader", "forge", "neoforge"}


@dataclass(frozen=True)
class Publication:
    path: Path
    sha256: str
    payload: dict


def github_bytes(repo, endpoint, *options):
    command = ["gh", "api", f"repos/{repo}/{endpoint}", *options]
    for delay in (1, 3, None):
        try:
            # The CLI can include a short-lived artifact download URL in its errors.
            return subprocess.check_output(command, stderr=subprocess.PIPE, timeout=60)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            if delay is None:
                raise ValueError(f"Could not read GitHub endpoint {endpoint}") from error
            sleep(delay)


def github_json(repo, endpoint, *options):
    return json.loads(github_bytes(repo, endpoint, *options))


def source_file(repo, commit, path):
    return github_bytes(
        repo, f"contents/{path}?ref={commit}", "-H", "Accept: application/vnd.github.raw+json"
    ).decode("utf-8")


def properties(source):
    return dict(line.split("=", 1) for line in source.splitlines()
                if line and not line.startswith("#") and "=" in line)


def store_changelog(source, version):
    match = re.search(rf"(?m)^## {re.escape(version)}[ \t]*$", source)
    if not match:
        raise ValueError(f"RELEASE_NOTES.md has no section for {version}")
    section = re.split(r"(?m)^## ", source[match.end():], maxsplit=1)[0]
    languages = re.split(r"(?m)^-{3,}[ \t]*$", section, maxsplit=1)
    if len(languages) != 2 or not languages[1].strip():
        raise ValueError(f"Missing English store changelog for {version}")
    return languages[1].strip()


def select_artifacts(artifacts, targets):
    selected = {}
    for target in targets:
        name = f"pickupcard-{target}"
        matches = [item for item in artifacts if item["name"] == name and not item["expired"]]
        if len(matches) != 1:
            raise ValueError(f"Expected one active CI artifact named {name}, found {len(matches)}")
        selected[target] = matches[0]
    return selected


def artifact_file_bytes(repo, artifact, filename):
    archive = BytesIO(github_bytes(repo, f"actions/artifacts/{artifact['id']}/zip"))
    digest = file_digest(archive, "sha256").hexdigest()
    if artifact.get("digest") != f"sha256:{digest}":
        raise ValueError(f"GitHub artifact digest mismatch for {artifact['name']}")
    with ZipFile(archive) as zipped:
        if zipped.namelist() != [filename]:
            raise ValueError(f"Expected only {filename} in {artifact['name']}")
        return zipped.read(filename)


def descriptor_requirements(jar, loader, version, minecraft, filename):
    if loader == "Fabric":
        descriptor = json.loads(jar.read("fabric.mod.json"))
        if (descriptor["id"], descriptor["version"], descriptor["environment"]) != (
            "pickupcard", version, "client"
        ):
            raise ValueError(f"Fabric mod identity or environment mismatch in {filename}")
        runtime = descriptor["depends"]
        loader_id = "fabricloader"
        required = set(runtime)
        minecraft_range = runtime["minecraft"]
    else:
        entry = "mods.toml" if loader == "Forge" else "neoforge.mods.toml"
        descriptor = tomllib.loads(jar.read(f"META-INF/{entry}").decode("utf-8"))
        if not any(mod["modId"] == "pickupcard" and mod["version"] == version
                   for mod in descriptor["mods"]):
            raise ValueError(f"Mod identity mismatch in {filename}")
        runtime = {dep["modId"]: dep for dep in descriptor["dependencies"]["pickupcard"]}
        loader_id = loader.lower()
        required = {name for name, dep in runtime.items()
                    if dep.get("mandatory") is True or dep.get("type") == "required"}
        minecraft_range = runtime["minecraft"]["versionRange"]
    if loader_id not in required or minecraft not in re.findall(r"\d+(?:\.\d+)+", minecraft_range):
        raise ValueError(f"Loader or Minecraft version mismatch in {filename}")
    return required - BUILT_IN


def upload_payload(path, target, row, version, commit, changelog):
    loader, minecraft = row["loader"], row["minecraft"]
    with ZipFile(path) as jar:
        stamp = properties(jar.read("pickupcard-build.properties").decode("utf-8"))
        expected = {"version": version[1:], "target": target, "minecraft": minecraft,
                    "loader": loader, "git_dirty": "false"}
        revision = stamp.get("git_commit", "")
        if (any(stamp.get(key) != value for key, value in expected.items())
                or len(revision) < 7 or not commit.startswith(revision)):
            raise ValueError(f"Build stamp mismatch in {path.name}")
        required = descriptor_requirements(jar, loader, version[1:], minecraft, path.name)
    relations = []
    for name in sorted(required):
        if name not in DEPENDENCIES:
            raise ValueError(f"{path.name} has unmapped required dependency {name}")
        slug, project = DEPENDENCIES[name]
        relations.append({"slug": slug, "projectID": project, "type": "requiredDependency"})
    payload = {
        "displayName": f"{loader}-{version}",
        "releaseType": "release",
        "gameVersionNames": [minecraft, loader, "Client"],
        "changelogType": "markdown",
        "changelog": changelog,
    }
    if relations:
        payload["relations"] = {"projects": relations}
    return payload


def build_plan(repo, run_id, version, target, directory):
    run = github_json(repo, f"actions/runs/{run_id}")
    if (run["path"] != ".github/workflows/build.yml" or run["conclusion"] != "success"
            or run["event"] not in ("push", "workflow_dispatch")
            or run["head_repository"]["full_name"] != repo):
        raise ValueError(f"Run {run_id} must be a successful PickupCard Build push or manual run")
    commit = run["head_sha"]
    config = properties(source_file(repo, commit, "gradle.properties"))
    if config["mod_version"] != version[1:] or config["curseforge_project_id"] != str(PROJECT):
        raise ValueError(f"Version or CurseForge project mismatch in build {run_id}")
    matrix = json.loads(source_file(repo, commit, "versions/targets.json"))
    targets = {key: row for key, row in matrix.items()
               if isinstance(row, dict) and row.get("buildable") and target in ("all", key)}
    if not targets:
        raise ValueError(f"No publishable targets match {target!r} in build {run_id}")
    notes = source_file(repo, commit, "RELEASE_NOTES.md")
    changelog = store_changelog(notes, version)
    pages = github_json(repo, f"actions/runs/{run_id}/artifacts?per_page=100", "--paginate", "--slurp")
    selected = select_artifacts([item for page in pages for item in page["artifacts"]], targets)
    report(f"Source build {run_id} ({commit}), CurseForge project {PROJECT}")
    plans = []
    for key, row in targets.items():
        path = directory / f"pickupcard-{row['loader']}-{row['minecraft']}-{version[1:]}.jar"
        path.write_bytes(artifact_file_bytes(repo, selected[key], path.name))
        with path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        payload = upload_payload(path, key, row, version, commit, changelog)
        plans.append(Publication(path, digest, payload))
    return plans


def version_ids(names, types, versions):
    categories = {item["id"]: item["slug"] for item in types}
    minecraft, _, *environment = names
    minecraft_type = "minecraft-" + "-".join(minecraft.split(".")[:2])
    slugs = [minecraft_type, "modloader", *("environment" for _ in environment)]
    ids = []
    for name, slug in zip(names, slugs, strict=True):
        matches = [item["id"] for item in versions
                   if item["name"] == name and categories.get(item["gameVersionTypeID"]) == slug]
        if len(matches) != 1:
            raise ValueError(f"CurseForge version category {slug!r} has no unique match for {name!r}")
        ids.append(matches[0])
    return ids


def fetch_json(url, token=None):
    request = Request(url, headers={"User-Agent": "PickupCard-CurseForge-Publisher/1.0"})
    if token:
        request.add_unredirected_header("X-Api-Token", token)
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def public_files():
    page = 0
    seen = 0
    while True:
        response = fetch_json(f"{PUBLIC_FILES}?pageIndex={page}&pageSize=50")
        records = response["data"]
        yield from records
        page += 1
        seen += len(records)
        if not records or seen >= response["pagination"]["totalCount"]:
            return


class UploadRejected(ValueError):
    """CurseForge rejected the request without accepting the file."""


def upload(project, path, payload, token):
    # Keep the credential out of process arguments and restrict the POST to the author endpoint.
    curl_config = f"header = {json.dumps('X-Api-Token: ' + token)}\n"
    metadata_file = path.parent / "curseforge-metadata.json"
    metadata_file.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    result = subprocess.run([
        "curl", "--silent", "--show-error", "--max-time", "120",
        "--config", "-", "--write-out", "\n%{http_code}",
        "--form", f'metadata=<"{metadata_file}";type=application/json',
        "--form", f'file=@"{path}";type=application/java-archive',
        f"{AUTHOR_API}/projects/{project}/upload-file",
    ], input=curl_config, encoding="utf-8", capture_output=True, check=False)
    if result.returncode:
        raise ValueError(f"Upload result unknown for {path.name}. Check CurseForge before retrying (curl {result.returncode})")
    body, _, status = result.stdout.rpartition("\n")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = {}
    if status not in {"200", "201"} or not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] <= 0:
        error = data.get("errorMessage", "") if isinstance(data, dict) else ""
        message = f"CurseForge upload failed for {path.name} (HTTP {status}) {error}"
        if status.isdigit() and int(status) in {400, 401, 403, 404, 413, 415, 422}:
            raise UploadRejected(message.replace(token, "[redacted]"))
        raise ValueError((message + ". Check the upload status before retrying.").replace(token, "[redacted]"))
    return data["id"]


def report(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            print(message, file=output)


def save_receipt(receipt, submitted):
    update = receipt.with_suffix(".tmp")
    update.write_text(json.dumps(submitted, indent=2) + "\n", encoding="utf-8")
    update.replace(receipt)


def verify_public(plan, record):
    payload = plan.payload
    file_id = record["id"]
    if (record["fileName"] != plan.path.name or record["displayName"] != payload["displayName"]
            or record["releaseType"] != 1
            or set(record["gameVersions"]) != set(payload["gameVersionNames"])):
        raise ValueError(f"Public CurseForge file {file_id} has different metadata for {plan.path.name}")
    relations = fetch_json(f"{PUBLIC_FILES}/{file_id}/dependencies")["data"]
    required = {entry["id"] for entry in relations if entry["type"] == "RequiredDependency"}
    expected = {entry["projectID"] for entry in payload.get("relations", {}).get("projects", [])}
    if required != expected:
        raise ValueError(f"Public CurseForge file {file_id} has different required dependencies")
    with urlopen(f"{PUBLIC_FILES}/{file_id}/download", timeout=60) as response:
        if file_digest(response, "sha256").hexdigest() != plan.sha256:
            raise ValueError(f"Public CurseForge file {file_id} has different bytes")


def file_link(plan, file_id):
    return f"[{plan.path.name}]({PUBLIC_SITE}/minecraft/mc-mods/pickupcard/files/{file_id})"


def recover_receipt(repo, version, receipt):
    name = f"curseforge-submissions-{version}"
    pages = github_json(repo, f"actions/artifacts?name={name}&per_page=100", "--paginate", "--slurp")
    artifacts = [item for page in pages for item in page["artifacts"] if not item["expired"]]
    if artifacts:
        latest = max(artifacts, key=lambda item: (item["created_at"], item["id"]))
        receipt.write_bytes(artifact_file_bytes(repo, latest, "curseforge-submissions.json"))
        report(f"Recovered submission receipt from GitHub artifact {latest['id']}")


def publish(plans, token, receipt, wait_seconds=180):
    submitted = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
    save_receipt(receipt, submitted)
    types = fetch_json(f"{AUTHOR_API}/game/version-types", token)
    versions = fetch_json(f"{AUTHOR_API}/game/versions", token)
    files = list(public_files())
    pending = []
    ready = []
    for plan in plans:
        name = plan.path.name
        matches = [item for item in files if item["fileName"] == name]
        if len(matches) > 1:
            raise ValueError(f"Multiple public CurseForge records for {name}")
        if matches:
            record = matches[0]
            verify_public(plan, record)
            report(f"- Already public and verified: {file_link(plan, record['id'])}")
        elif previous := submitted.get(name):
            if previous["project"] != PROJECT or previous["sha256"] != plan.sha256:
                raise ValueError(f"CI artifact or project changed after submission: {name}")
            if previous["id"] is None:
                raise ValueError(f"Previous upload outcome unclear for {name}. Check the author dashboard.")
            pending.append((plan, previous["id"]))
            report(f"- Previously submitted: {file_link(plan, previous['id'])}")
        else:
            payload = plan.payload.copy()
            payload["gameVersions"] = version_ids(payload.pop("gameVersionNames"), types, versions)
            ready.append((plan, payload))
    for plan, payload in ready:
        name = plan.path.name
        submitted[name] = {"project": PROJECT, "sha256": plan.sha256, "id": None}
        save_receipt(receipt, submitted)
        try:
            file_id = upload(PROJECT, plan.path, payload, token)
        except UploadRejected:
            del submitted[name]
            save_receipt(receipt, submitted)
            raise
        submitted[name]["id"] = file_id
        save_receipt(receipt, submitted)
        report(f"- Submitted: {file_link(plan, file_id)}")
        pending.append((plan, file_id))

    deadline = monotonic() + wait_seconds
    while pending:
        remaining = []
        for plan, file_id in pending:
            try:
                record = fetch_json(f"{PUBLIC_FILES}/{file_id}")["data"]
            except HTTPError as error:
                if error.code != 404:
                    raise
                record = None
            if record is None:
                remaining.append((plan, file_id))
            else:
                verify_public(plan, record)
                report(f"- Public and verified: {file_link(plan, file_id)}")
        pending = remaining
        delay = min(15, deadline - monotonic())
        if not pending or delay <= 0:
            break
        sleep(delay)
    for plan, file_id in pending:
        report(f"- Accepted, awaiting public visibility: {file_link(plan, file_id)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--build-run-id", required=True, type=int)
    parser.add_argument("--version", required=True, help="Stable version, for example v1.0.0")
    parser.add_argument("--target", default="all")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", args.version):
        parser.error("--version must be a stable vX.Y.Z version")
    token = os.environ.pop("CURSEFORGE_UPLOAD_TOKEN", "").strip()
    if not args.dry_run and not token:
        parser.error("CURSEFORGE_UPLOAD_TOKEN is required for publication")
    try:
        with TemporaryDirectory(prefix="pickupcard-curseforge-") as directory:
            plans = build_plan(args.repo, args.build_run_id, args.version, args.target, Path(directory))
            for plan in plans:
                report(f"- {plan.path.name} ({plan.sha256})")
                report(f"  {json.dumps(plan.payload, ensure_ascii=False)}")
            if not args.dry_run:
                recover_receipt(args.repo, args.version, args.receipt)
                publish(plans, token, args.receipt)
    except (ValueError, OSError, KeyError, BadZipFile, subprocess.CalledProcessError) as error:
        print(f"CurseForge publication failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
