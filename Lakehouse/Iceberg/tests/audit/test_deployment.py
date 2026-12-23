import argparse
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from .contracts import LAKEHOUSE, expect


OVERRIDES = {
    "S3_BUCKET": "fixture-bucket",
    "SPARK_CATALOG_NAME": "fixturecat",
    "NVIDIA_SOURCE_PATH": "/unit/raw",
    "NVIDIA_NS_BRONZE": "unitbronze",
    "NVIDIA_SILVER_MODE": "inplace",
}


def compose(**settings):
    if (
        not shutil.which("docker")
        or subprocess.run(
            ["docker", "compose", "version"], capture_output=True
        ).returncode
    ):
        pytest.skip("requires the local Docker Compose config renderer")
    data = subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            str(LAKEHOUSE / "docker-compose.yml"),
            "config",
            "--format",
            "json",
        ],
        env={**os.environ, **OVERRIDES, **settings},
        stderr=subprocess.DEVNULL,
    )
    return json.loads(data)["services"]


@pytest.fixture
def chart(tmp_path):
    if not shutil.which("helm"):
        pytest.skip("requires the local Helm template renderer")
    yaml = pytest.importorskip("yaml")
    env = {
        **os.environ,
        **{
            f"HELM_{kind}_HOME": str(tmp_path / kind)
            for kind in ("DATA", "CACHE", "CONFIG")
        },
    }
    data = subprocess.check_output(
        ["helm", "template", "fixture", str(LAKEHOUSE / "deploy/helm/lakehouse")],
        env=env,
        stderr=subprocess.DEVNULL,
    )
    return {m["metadata"]["name"]: m for m in yaml.safe_load_all(data) if m}


def container(manifests, name):
    return manifests["fixture-" + name]["spec"]["template"]["spec"]["containers"][0]


@pytest.mark.parametrize("boundary", ["compose", "s3"])
# Audit regression M03
def test_source_overrides_reach_producer_and_reader(
    config, tmp_path, monkeypatch, boundary
):
    if boundary == "compose":
        env = compose()["spark-iceberg"]["environment"]
        missing = [k for k, v in OVERRIDES.items() if env.get(k) != v]
        expect(not missing, f"Spark lost configured overrides {missing}")
        return
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    pytest.importorskip("boto3")
    from nvidia_ingestion import nvidia_runner, stream_to_s3
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    bucket = OVERRIDES["S3_BUCKET"]
    config.storage.bucket = bucket
    monkeypatch.setenv("S3_BUCKET", bucket)
    pq.write_table(pa.table({"clip_id": ["clip-A"]}), tmp_path / "clip_index.parquet")
    writes, reads = [], {}
    sink = SimpleNamespace(
        put_object=lambda **kw: writes.append((kw["Bucket"], kw["Key"]))
    )
    monkeypatch.setattr(stream_to_s3, "_s3_client", lambda *a, **kw: sink)
    nvidia_runner.run_upload_s3(
        config, SimpleNamespace(s3_prefix="experiment", dry_run=False)
    )
    fs = MagicMock()
    sensor = MagicMock()
    sensor.isDirectory.return_value = True
    sensor.getPath.return_value.getName.return_value = "egomotion"
    fs.listStatus.return_value = [sensor]
    spark = MagicMock()
    spark._jvm.java.net.URI = str
    spark._jvm.org.apache.hadoop.fs.Path = str
    spark._jvm.org.apache.hadoop.fs.FileSystem.get.return_value = fs
    reg = BronzeRegistrar(spark, config)

    def capture(name, uri):
        reads[name] = uri
        return 1

    monkeypatch.setattr(reg, "_register", capture)
    reg.register_all_s3("experiment")
    listed = [c.args[0] for c in fs.listStatus.call_args_list]
    assert writes and {"clip_index", "camera_intrinsics", "egomotion"} <= reads.keys()
    expect(
        listed == [f"s3a://{bucket}/experiment"]
        and all(b == bucket and k.startswith("experiment/") for b, k in writes)
        and all(
            f"s3a://{b}/{k}".startswith(reads["clip_index"].rstrip("/") + "/")
            for b, k in writes
        )
        and all(
            uri.startswith(f"s3a://{bucket}/experiment/") for uri in reads.values()
        ),
        "upload and registration did not both address the configured bucket and prefix",
    )


def executable(path, script):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(0o755)


@pytest.mark.parametrize(
    "job",
    ["helm-minio", "helm-polaris", "compose-minio", "batch-launch", "batch-summary"],
)
# Audit regression M04
def test_failed_job_propagates_io_error(tmp_path, request, job):
    marker = tmp_path / "failed-child"
    env = {"MARKER": str(marker), "PATH": str(tmp_path)}
    if job.startswith("batch-"):
        shutil.copy(
            LAKEHOUSE / "evaluation/alpasim/run_batch.sh", tmp_path / "run_batch.sh"
        )
        if job == "batch-launch":
            executable(tmp_path / "run_scene.sh", 'touch "$MARKER"; exit 42')
            executable(tmp_path / "repo/.venv/bin/python", "exit 0")
        else:
            executable(tmp_path / "run_scene.sh", "exit 0")
            executable(
                tmp_path / "repo/.venv/bin/python",
                'echo partial > "$4"; touch "$MARKER"; exit 43',
            )
        executable(tmp_path / "df", "echo 20G")
        env["PATH"] += os.pathsep + os.defpath
        (tmp_path / "scenes").write_text("clipgt-a123\n")
        command = ["/bin/bash", "run_batch.sh", "scenes", "trial", "1"]
    else:
        if job.startswith("helm"):
            ctr = container(
                request.getfixturevalue("chart"),
                "minio-setup" if job == "helm-minio" else "polaris-bootstrap",
            )
            command = ctr.get("command", []) + ctr.get("args", [])
        else:
            spec = compose()["setup_bucket"]
            command = spec["entrypoint"] + spec["command"]
        # Only these local doubles are available to the rendered shell.
        executable(
            tmp_path / "mc", 'if [ "$1" = mb ]; then : > "$MARKER"; exit 42; fi\nexit 0'
        )
        executable(tmp_path / "bootstrap", ': > "$MARKER"; exit 42')
        # the chart's bootstrap Job runs the admin tool through files/polaris_bootstrap.sh
        executable(tmp_path / "java", ': > "$MARKER"; echo "database is gone"; exit 42')
        env.update(POLARIS_REALM="POLARIS", POLARIS_ROOT_CLIENT_ID="root",
                   POLARIS_ROOT_CLIENT_SECRET="fixture")
        if Path(command[0]).name == "sh":
            command[0] = "/bin/sh"
    proc = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, timeout=8
    )
    assert marker.is_file(), "fixture must reach the failing child"
    expect(proc.returncode != 0, f"{job} reported success after child I/O failure")
    if job.startswith("batch-"):
        assert not (tmp_path / "runs/trial-c01/per_clip.parquet").exists()


@pytest.mark.parametrize(
    "doc", ["deploy/README.md", "deploy/helm/lakehouse/templates/NOTES.txt"]
)
@pytest.mark.parametrize("boundary", ["entry", "arguments"])
# Audit regression M05
def test_documented_bronze_command_reaches_registration_parser(
    doc, boundary, monkeypatch
):
    line = next(
        line
        for line in (LAKEHOUSE / doc).read_text().splitlines()
        if " -- spark-submit " in line and "bronze" in line.lower()
    )
    script, *args = shlex.split(line.split(" -- spark-submit ")[1])

    class Parsed(Exception):
        pass

    parse = argparse.ArgumentParser.parse_args

    def stop_after_parse(parser, *a, **kw):
        parse(parser, *a, **kw)
        raise Parsed()

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", stop_after_parse)
    monkeypatch.setattr(sys, "argv", [script, *args])
    try:
        if boundary == "entry":
            runpy.run_path(str(LAKEHOUSE / script), run_name="__main__")
        else:
            from nvidia_ingestion import register_bronze

            register_bronze.main()
    except Parsed:
        return
    except ImportError as exc:
        if "attempted relative import" not in str(exc):
            raise
        expect(False, "documented script fails package-relative import")
    except SystemExit as exc:
        if exc.code != 2:
            raise
        expect(False, "documented argument vector rejected by Bronze parser")
    pytest.fail("registration bypassed the parser probe")


@pytest.mark.parametrize(
    "requirement", ["spark-image", "realm-command", "warehouse-catalog"]
)
# Audit regression M20
def test_fresh_helm_release_provides_ingestion_environment(chart, requirement):
    if requirement == "spark-image":
        image = container(chart, "spark")["image"].rsplit("/", 1)
        image[-1] = image[-1].split(":", 1)[0].split("@", 1)[0]
        expect(
            "/".join(image).islower(),
            "default image repository has uppercase characters",
        )
    elif requirement == "realm-command":
        job = container(chart, "polaris-bootstrap")
        override = job.get("command", [])
        shell_bootstrap = any(
            re.search(r"(?:^|[;&|]\s*|\bexec\s+)bootstrap\s", arg.strip())
            for arg in override + job.get("args", [])
        )
        expect(
            not (override and Path(override[0]).name == "sh" and shell_bootstrap),
            "chart replaces packaged admin entrypoint with unavailable bootstrap executable",
        )
    else:
        jobs = [
            m["spec"]["template"]["spec"]
            for m in chart.values()
            if m["kind"] in ("Job", "Deployment")
        ]
        expect(
            any("/api/management/v1/catalogs" in str(spec) for spec in jobs),
            "fresh Helm release has no warehouse-catalog provisioning step",
        )


def test_default_chart_mounts_runnable_core_packages(chart):
    import ast

    spark = container(chart, "spark")
    volumes = chart["fixture-spark"]["spec"]["template"]["spec"]["volumes"]
    configs = {v["name"]: v["configMap"]["name"] for v in volumes if "configMap" in v}
    modules = {}
    for mount in spark["volumeMounts"]:
        if mount["name"] not in configs:
            continue
        package = Path(mount["mountPath"]).name
        shipped = chart[configs[mount["name"]]]["data"]
        for filename, source in shipped.items():
            if filename.endswith(".py"):
                modules[f"{package}.{Path(filename).stem}"] = ast.parse(source)
        # data a shipped module reads from its own directory has to travel with it
        for filename in shipped:
            for data_file in re.findall(r'__file__\)\), "([^"]+)"\)', shipped[filename]):
                expect(data_file in shipped, f"{package}/{filename} reads {data_file}, not shipped")
    assert {
        "nvidia_ingestion.run_register_bronze",
        "nvidia_ingestion.pipeline",
    } <= modules.keys()
    for name, tree in modules.items():
        for imp in (
            node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        ):
            package = name.split(".")[0]
            dependency = f"{package}.{imp.module}" if imp.level else imp.module
            if dependency and dependency.startswith(
                ("nvidia_ingestion.", "kaist_ingestion.")
            ):
                assert dependency in modules, (
                    f"{name} imports missing module {dependency}"
                )


def test_chart_catalog_job_creates_the_requested_warehouse_once(chart, monkeypatch):
    import io
    from urllib import request
    from urllib.error import HTTPError

    resources = {}
    creates = []

    def respond(req, timeout):
        if req.full_url.endswith("/v1/oauth/tokens"):
            return io.BytesIO(b'{"access_token":"fixture"}')
        assert req.headers["Polaris-realm"] == "unit"
        if req.get_method() == "POST":
            assert req.full_url.endswith("/api/management/v1/catalogs")
            catalog = json.loads(req.data)["catalog"]
            resources[catalog["name"]] = catalog
            creates.append(catalog["name"])
        elif req.full_url.endswith("/api/management/v1/catalogs/test%20catalog"):
            if "test catalog" not in resources:
                raise HTTPError(req.full_url, 404, "absent", {}, None)
        else:
            pytest.fail("unexpected management operation")
        return io.BytesIO(b"{}")

    monkeypatch.setattr(request, "urlopen", respond)
    env = dict(
        POLARIS_URI="https://unit.invalid/api/catalog",
        POLARIS_REALM="unit",
        POLARIS_ROOT_CLIENT_ID="fixture",
        POLARIS_ROOT_CLIENT_SECRET="fixture",
        POLARIS_SCOPE="unit",
        POLARIS_CATALOG_NAME="test catalog",
        S3_BUCKET="unit-warehouse",
        AWS_S3_ENDPOINT="https://storage.invalid",
    )
    module = {"__name__": "setup_under_test"}
    (script,) = container(chart, "catalog-setup")["args"]
    exec(compile(script, "rendered-catalog-job", "exec"), module)
    for _ in range(2):
        module["ensure_catalog"](env)
    assert creates == ["test catalog"]
    result = resources["test catalog"]
    assert result["properties"]["default-base-location"] == "s3://unit-warehouse"
    assert result["storageConfigInfo"]["endpoint"] == env["AWS_S3_ENDPOINT"]


DEVELOPMENT_SECRETS = {
    "MINIO_ROOT_PASSWORD": "minioadmin",
    "AWS_SECRET_ACCESS_KEY": "minioadmin",
    "POLARIS_ROOT_CLIENT_SECRET": "s3cr3t",
    "SUPERSET_SECRET_KEY": "this_is_a_very_secret_key",
    "SUPERSET_ADMIN_PASSWORD": "admin",
}


def preflight(**env):
    return subprocess.run(
        ["/bin/sh", str(LAKEHOUSE / "deploy/compose-preflight.sh")],
        env={"PATH": os.defpath, **env}, capture_output=True, text=True, timeout=20,
    )


# Review finding: default credentials and an unauthenticated Trino on every interface
def test_stack_is_not_published_on_development_credentials():
    changed = {name: "changed-" + name.lower() for name in DEVELOPMENT_SECRETS}
    expect(preflight().returncode == 0, "the default (loopback) configuration is refused")
    expect(preflight(LAKEHOUSE_BIND_ADDR="127.0.0.1", **DEVELOPMENT_SECRETS).returncode == 0,
           "development credentials are refused on loopback")

    for exposed in ("0.0.0.0", "192.168.1.20", "::"):
        refused = preflight(LAKEHOUSE_BIND_ADDR=exposed, **DEVELOPMENT_SECRETS)
        expect(refused.returncode != 0 and all(n in refused.stderr for n in DEVELOPMENT_SECRETS),
               f"{exposed}: started on development credentials: {refused.stderr!r}")
        expect(preflight(LAKEHOUSE_BIND_ADDR=exposed).returncode != 0, f"{exposed}: started with no credentials")
    for name in DEVELOPMENT_SECRETS:
        one_left = preflight(LAKEHOUSE_BIND_ADDR="0.0.0.0", **{**changed, name: DEVELOPMENT_SECRETS[name]})
        expect(one_left.returncode != 0 and name in one_left.stderr
               and not any(other in one_left.stderr for other in DEVELOPMENT_SECRETS if other != name),
               f"{name} left at its default: {one_left.stderr!r}")

    opened = preflight(LAKEHOUSE_BIND_ADDR="0.0.0.0", TRINO_BIND_ADDR="0.0.0.0", **changed)
    expect(opened.returncode == 0 and "TRINO_BIND_ADDR" in opened.stderr and "no login" in opened.stderr,
           f"publishing Trino without a login went unremarked: {opened.stderr!r}")
    expect("WARNING" not in preflight(LAKEHOUSE_BIND_ADDR="0.0.0.0", **changed).stderr,
           "warned although Trino and the Spark UI stay on loopback")


def test_startup_check_sees_the_credentials_the_services_use():
    for settings in ({name: "" for name in DEVELOPMENT_SECRETS},         # nothing set: the defaults
                     {name: "changed-" + name.lower() for name in DEVELOPMENT_SECRETS}):
        services = compose(**settings)
        seen = services["preflight"]["environment"]
        expected = {name: settings[name] or DEVELOPMENT_SECRETS[name] for name in DEVELOPMENT_SECRETS}
        expect({name: seen.get(name) for name in DEVELOPMENT_SECRETS} == expected,
               "the start-up check does not receive the credentials the services use")
        expect(services["minio"]["environment"]["MINIO_ROOT_PASSWORD"] == expected["MINIO_ROOT_PASSWORD"]
               and services["superset"]["environment"]["SUPERSET_SECRET_KEY"] == expected["SUPERSET_SECRET_KEY"]
               and services["superset-init"]["environment"]["ADMIN_PASSWORD"] == expected["SUPERSET_ADMIN_PASSWORD"]
               and services["trino"]["environment"]["POLARIS_ROOT_CLIENT_SECRET"]
               == expected["POLARIS_ROOT_CLIENT_SECRET"],
               "the check and the services read different settings")


BOOTSTRAP = LAKEHOUSE / "deploy/helm/lakehouse/files/polaris_bootstrap.sh"
# what the admin tool of each release prints, taken from runs against a real database
ALREADY_BOOTSTRAPPED = (
    "java.lang.IllegalArgumentException: It appears this metastore manager has already been "
    "bootstrapped. To continue bootstrapping, please first purge the metastore with the "
    "`purge` command.\nBootstrap encountered errors during operation."
)
WRONG_SCHEMA = (
    "java.lang.IllegalStateException: Incompatible JDBC schema version 4 (expected 6). Please "
    "apply the required DDL migration before starting Polaris.\n"
    "Bootstrap encountered errors during operation."
)


def bootstrap(tmp_path, printed, status, **env):
    """Run the bootstrap script with a `java` that prints `printed` and exits `status`."""
    (tmp_path / "printed").write_text(printed + "\n")
    executable(tmp_path / "java",
               f'echo "$*" > "{tmp_path}/called"\nwhile IFS= read -r line; do echo "$line"; done '
               f'< "{tmp_path}/printed"\nexit {status}')
    settings = {"POLARIS_REALM": "POLARIS", "POLARIS_ROOT_CLIENT_ID": "root",
                "POLARIS_ROOT_CLIENT_SECRET": "fixture-secret", **env}
    return subprocess.run(
        ["/bin/sh", str(BOOTSTRAP)], capture_output=True, text=True, timeout=20,
        env={"PATH": str(tmp_path), **{k: v for k, v in settings.items() if v is not None}},
    )


# The stack ran `polaris-admin bootstrap` at every start. Against the existing catalog
# the 1.5.0 admin tool exits with code 3, and `polaris` waits for that step to succeed.
def test_bootstrap_accepts_an_existing_realm_and_nothing_else(tmp_path):
    first = bootstrap(tmp_path, "Realm 'POLARIS' successfully bootstrapped.\n"
                                "Bootstrap completed successfully.", 0)
    expect(first.returncode == 0, f"a first bootstrap failed: {first.stderr}")
    called = (tmp_path / "called").read_text().split()
    expect(called == ["-jar", "/deployments/polaris-admin-tool.jar", "bootstrap", "-r", "POLARIS",
                      "-c", "POLARIS,root,fixture-secret"], f"admin tool called with {called}")

    again = bootstrap(tmp_path, ALREADY_BOOTSTRAPPED, 3)
    expect(again.returncode == 0, "an existing realm stops the stack from starting")
    expect("already been bootstrapped" in again.stdout and "nothing to do" in again.stdout,
           "the admin tool's own message, or the reason for ignoring it, is not shown")
    expect("fixture-secret" not in again.stdout + again.stderr, "the root secret is printed")

    for label, printed, status in (("schema of another release", WRONG_SCHEMA, 3),
                                   ("database not reachable", "Connection refused", 3),
                                   ("killed", "", 137)):
        failed = bootstrap(tmp_path, printed, status)
        expect(failed.returncode == status, f"{label}: exit {failed.returncode}, expected {status}")

    (tmp_path / "called").unlink()
    unset = bootstrap(tmp_path, "unused", 0, POLARIS_ROOT_CLIENT_SECRET=None)
    expect(unset.returncode != 0 and not (tmp_path / "called").exists(),
           "bootstrapped without a root secret")


def test_compose_and_chart_bootstrap_through_the_same_script(request):
    spec = compose()["polaris-bootstrap"]
    mounted = {v["target"]: v for v in spec["volumes"]}
    expect(spec["entrypoint"] == ["/bin/sh", "/polaris_bootstrap.sh"] and not spec.get("command"),
           f"compose bootstrap runs {spec['entrypoint']} {spec.get('command')}")
    expect(Path(mounted["/polaris_bootstrap.sh"]["source"]) == BOOTSTRAP
           and mounted["/polaris_bootstrap.sh"].get("read_only"), f"mounted: {mounted}")
    # a shell stands between Compose and the admin tool: dash drops names with dots
    dotted = sorted(name for name in spec["environment"] if "." in name)
    expect(not dotted, f"settings the shell may not pass on: {dotted}")
    expect({"POLARIS_PERSISTENCE_TYPE", "QUARKUS_DATASOURCE_JDBC_URL", "QUARKUS_DATASOURCE_USERNAME",
            "QUARKUS_DATASOURCE_PASSWORD", "POLARIS_REALM", "POLARIS_ROOT_CLIENT_ID",
            "POLARIS_ROOT_CLIENT_SECRET"} <= set(spec["environment"]),
           f"bootstrap environment: {sorted(spec['environment'])}")

    values = (LAKEHOUSE / "deploy/helm/lakehouse/values.yaml").read_text()
    in_chart = dict(re.findall(r'^  (image|adminImage): "apache/polaris[a-z-]*:([^"]+)"', values, re.M))
    services = compose()
    in_compose = {"image": services["polaris"]["image"].rsplit(":", 1)[1],
                  "adminImage": spec["image"].rsplit(":", 1)[1]}
    expect(in_chart == in_compose, f"chart pins {in_chart}, compose pins {in_compose}")

    if shutil.which("helm"):
        job = container(request.getfixturevalue("chart"), "polaris-bootstrap")
        expect(job["command"] == ["/bin/sh", "-c"] and job["args"][0].strip() == BOOTSTRAP.read_text().strip(),
               "the chart's bootstrap Job does not run files/polaris_bootstrap.sh")
        names = {e["name"] for e in job["env"]}
        expect({"POLARIS_REALM", "POLARIS_ROOT_CLIENT_ID", "POLARIS_ROOT_CLIENT_SECRET"} <= names,
               f"the Job does not set what the script reads: {sorted(names)}")


def test_chart_images_are_pinned(chart):
    images = sorted({c["image"] for m in chart.values() if m["kind"] in ("Job", "Deployment", "StatefulSet")
                     for group in ("initContainers", "containers")
                     for c in m["spec"]["template"]["spec"].get(group, [])})
    floating = [i for i in images if ":" not in i.rsplit("/", 1)[-1] or i.endswith(":latest")]
    expect(len(images) >= 6 and not floating, f"chart images without a fixed version: {floating or images}")
    expect(container(chart, "minio-setup")["image"] == container(chart, "minio")["image"],
           "the bucket Job does not use the MinIO server image")


# Review findings: ports published on all interfaces; images floating on `latest`
def test_compose_publishes_locally_and_pins_images():
    def published(services):
        return {(name, port["published"]): port.get("host_ip")
                for name, spec in services.items() for port in spec.get("ports", [])}

    services = compose()
    ports = published(services)
    expect(len(ports) >= 11 and set(ports.values()) == {"127.0.0.1"},
           f"published beyond this machine by default: {ports}")
    publishing = {name for name, _ in ports}
    unguarded = [name for name in publishing
                 if services[name].get("depends_on", {}).get("preflight", {}).get("condition")
                 != "service_completed_successfully"]
    expect(not unguarded, f"services publish ports without waiting for the start-up check: {unguarded}")

    opened = published(compose(LAKEHOUSE_BIND_ADDR="0.0.0.0"))
    still_local = {name for (name, _), host in opened.items() if host == "127.0.0.1"}
    expect(still_local == {"trino", "spark-iceberg"},
           f"services without a login follow LAKEHOUSE_BIND_ADDR: local only = {still_local}")
    expect(opened[("superset", "8088")] == "0.0.0.0" and opened[("minio", "9000")] == "0.0.0.0",
           "LAKEHOUSE_BIND_ADDR does not reach the port mappings")

    images = {name: spec.get("image") for name, spec in services.items() if spec.get("image")}
    floating = sorted(name for name, image in images.items()
                      if ":" not in image.rsplit("/", 1)[-1] or image.endswith(":latest"))
    expect(not floating, f"images without a fixed version: {floating}")
    # the bucket is created with the mc that the pinned MinIO server image ships
    expect(images["setup_bucket"] == images["minio"] and "RELEASE." in images["minio"],
           f"bucket setup runs {images['setup_bucket']}, the server {images['minio']}")
    expect(images["polaris"].rsplit(":", 1)[1] == images["polaris-bootstrap"].rsplit(":", 1)[1],
           "Polaris and its admin tool are on different releases")
    mixed = compose(POLARIS_VERSION="1.3.0-incubating", POLARIS_ADMIN_VERSION="1.5.0")
    expect(mixed["polaris"]["image"].endswith(":1.3.0-incubating")
           and mixed["polaris-bootstrap"]["image"].endswith(":1.5.0"),
           "POLARIS_ADMIN_VERSION does not reach the admin tool image")
    version = compose(POLARIS_VERSION="1.8.0", SUPERSET_VERSION="6.0.0")
    expect(version["polaris"]["image"].endswith(":1.8.0")
           and version["polaris-bootstrap"]["image"].endswith(":1.8.0")
           and version["superset"]["build"]["args"]["SUPERSET_VERSION"] == "6.0.0"
           and version["superset-init"]["build"]["args"]["SUPERSET_VERSION"] == "6.0.0",
           "the version settings do not reach the images")
    dockerfile = (LAKEHOUSE / "superset/Dockerfile").read_text()
    expect("FROM apache/superset:${SUPERSET_VERSION}" in dockerfile and ":latest" not in dockerfile,
           "the Superset image is built from a floating base")


# Trino writes every name in lower case and the REST catalog keeps the case: with the
# catalog file as it was, Trino 479 listed the canonical tables and answered "Table
# 'iceberg.nvidia_bronze.camera' does not exist" to a query on any of them
def test_trino_can_reach_the_tables_with_capitals_in_their_names():
    source = (LAKEHOUSE / "nvidia_ingestion/canonical_bronze.py").read_text()
    names = re.findall(r'"(\w+)"', re.search(r"^CANONICAL_TABLES = \[(.*?)^\]", source, re.S | re.M).group(1))
    assert "Camera" in names and any(name != name.lower() for name in names)

    lines = (LAKEHOUSE / "trino/etc/catalog/iceberg.properties").read_text().splitlines()
    settings = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    expect(settings.get("iceberg.catalog.type") == "rest", "the Trino catalog is not the REST catalog")
    expect(settings.get("iceberg.rest-catalog.case-insensitive-name-matching") == "true",
           "Trino looks the canonical tables up by their lower-case names, which the catalog does not have")


# Polaris 1.3.0 and 1.5.0, started with their defaults, answer "Unable to purge entity"
# to every DROP VIEW, and the Gold stage drops the views of earlier runs that it no
# longer rebuilds. Both servers were run with this setting, and with its other
# spellings: the upper-case POLARIS_FEATURES_ form is ignored by 1.5.0 and keeps 1.3.0
# from starting, and the quoted key of the Polaris documentation is no variable name
# for Kubernetes 1.29 (its rule is the pattern below).
VIEW_DROP = "polaris.features.PURGE_VIEW_METADATA_ON_DROP"


@pytest.mark.parametrize("deployment", ["compose", "chart"])
def test_polaris_is_started_so_that_it_drops_a_view(request, deployment):
    builder = (LAKEHOUSE / "nvidia_ingestion/edge_case_scorer.py").read_text()
    advised = re.search(r'^_VIEW_DROP_SETTING = "(.+)"$', builder, re.M)
    expect(advised and advised.group(1) == VIEW_DROP + "=false",
           f"the Gold stage advises {advised and advised.group(1)}, the stack sets {VIEW_DROP}=false")

    yaml = pytest.importorskip("yaml")
    if deployment == "compose":
        services = yaml.safe_load((LAKEHOUSE / "docker-compose.yml").read_text())["services"]
        settings = {}
        for service, spec in services.items():
            entries = spec.get("environment") or {}
            if isinstance(entries, list):
                entries = dict((str(entry).split("=", 1) + [None])[:2] for entry in entries)
            settings[service] = {name: None if value is None else str(value) for name, value in entries.items()}
        server = settings["polaris"]
    else:
        chart = request.getfixturevalue("chart")
        settings = {}
        for name, manifest in chart.items():
            pod = manifest.get("spec", {}).get("template", {}).get("spec", {})
            for group in ("initContainers", "containers"):
                for part in pod.get(group, []):
                    settings[f"{name}/{part['name']}"] = {e["name"]: e.get("value") for e in part.get("env", [])}
        server = {e["name"]: e.get("value") for e in container(chart, "polaris")["env"]}
        refused = sorted({name for names in settings.values() for name in names
                          if not re.fullmatch(r"[-._a-zA-Z][-._a-zA-Z0-9]*", name)})
        expect(len(settings) >= 8 and not refused, f"variable names Kubernetes 1.29 refuses: {refused}")

    expect(server.get(VIEW_DROP) == "false", f"Polaris is started with {VIEW_DROP}={server.get(VIEW_DROP)!r}")
    # the setting that Polaris's own message names would let it delete the files of a
    # table too, and Bronze tables are registered over the dataset's own files
    purging = sorted((where, name) for where, names in settings.items() for name in names
                     if "PURGE" in name.upper())
    expect(len(purging) == 1 and purging[0][1] == VIEW_DROP, f"settings about purging: {purging}")


# Review finding: one metadata file that was never uploaded stopped the whole S3 registration
def test_s3_registration_skips_tables_that_were_not_uploaded(config, monkeypatch):
    from nvidia_ingestion.register_bronze import BronzeRegistrar

    # release 26.03 ships feature_presence.parquet, so sensor_presence is never uploaded;
    # one calibration table is missing as well
    uploaded = {"clip_index", "data_collection", "camera_intrinsics", "sensor_extrinsics", "egomotion"}
    fs = MagicMock()
    fs.exists.side_effect = lambda uri: uri.rstrip("/").rsplit("/", 1)[1] in uploaded
    sensor = MagicMock()
    sensor.isDirectory.return_value = True
    sensor.getPath.return_value.getName.return_value = "egomotion"
    fs.listStatus.return_value = [sensor]
    spark = MagicMock()
    spark._jvm.java.net.URI = str
    spark._jvm.org.apache.hadoop.fs.Path = str
    spark._jvm.org.apache.hadoop.fs.FileSystem.get.return_value = fs
    reg = BronzeRegistrar(spark, config)
    registered = {}

    def register(name, uri):
        if name not in uploaded:
            raise FileNotFoundError(uri)        # what the import does with a path that is not there
        registered[name] = uri
        return 1

    monkeypatch.setattr(reg, "_register", register)
    results = reg.register_all_s3("experiment")
    expect(set(registered) == uploaded, f"registered {sorted(registered)}")
    expect(results == {**{name: 1 for name in uploaded}, "sensor_presence": 0, "vehicle_dimensions": 0},
           f"registration results: {results}")
    bucket = config.storage.bucket
    expect(all(uri.startswith(f"s3a://{bucket}/experiment/") for uri in registered.values()),
           "tables were registered from another location than the upload")


# Review finding: the mount tool wrote under /tmp/nvidia-fuse, registration read /mnt/nvidia-fuse,
# found nothing, registered no sensor data and exited 0
def test_fuse_registration_reads_where_the_mount_tool_mounts(config, tmp_path, monkeypatch):
    probe = (
        "import inspect, json\n"
        "from nvidia_ingestion import fuse_mount, nvidia_runner, pipeline, register_bronze as rb\n"
        "default = lambda f: inspect.signature(f).parameters['fuse_root'].default\n"
        "print(json.dumps([fuse_mount.DEFAULT_FUSE_ROOT, default(fuse_mount.get_active_mounts),\n"
        "    default(rb.BronzeRegistrar.register_all_fuse), default(rb.BronzeRegistrar.register_fuse_sensor),\n"
        "    default(rb.run_fuse_registration), default(pipeline.run_pipeline),\n"
        "    default(nvidia_runner.run_register_fuse), default(nvidia_runner.run_zerocopy_fuse)]))\n"
    )
    for setting, expected in (({}, "/mnt/nvidia-fuse"), ({"NVIDIA_FUSE_ROOT": "/srv/fuse"}, "/srv/fuse")):
        env = {k: v for k, v in os.environ.items() if k != "NVIDIA_FUSE_ROOT"}
        out = subprocess.check_output([sys.executable, "-c", probe], cwd=LAKEHOUSE, env={**env, **setting})
        roots = json.loads(out)
        expect(set(roots) == {expected}, f"mount tool and readers use different roots: {roots}")

    from nvidia_ingestion.register_bronze import BronzeRegistrar

    reg = BronzeRegistrar(MagicMock(), config)
    registered = []
    monkeypatch.setattr(reg, "_register", lambda table, *a: registered.append(table) or 1)
    (tmp_path / "clip_index.parquet").write_bytes(b"metadata that must not be re-registered alone")
    (tmp_path / "empty-root" / "radar").mkdir(parents=True)
    for root in ("not-mounted", "empty-root"):
        with pytest.raises(FileNotFoundError, match="no mounted sensor archives"):
            reg.register_all_fuse(str(tmp_path / root))
    expect(registered == [], f"tables were replaced although nothing is mounted: {registered}")

    archive = tmp_path / "fuse" / "labels" / "egomotion" / "egomotion.chunk_0000.zip"
    archive.mkdir(parents=True)
    (archive / "clip.egomotion.parquet").write_bytes(b"parquet bytes")
    results = reg.register_all_fuse(str(tmp_path / "fuse"))
    expect(results["egomotion"] == 1 and "egomotion" in registered, f"mounted archives were not registered: {results}")
