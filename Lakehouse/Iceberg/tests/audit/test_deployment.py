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
        for filename, source in chart[configs[mount["name"]]]["data"].items():
            modules[f"{package}.{Path(filename).stem}"] = ast.parse(source)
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
    # quay.io/minio/mc keeps `latest` until a release tag has been confirmed (MINIO_MC_TAG)
    expect(floating == ["setup_bucket"], f"images without a fixed version: {floating}")
    expect(images["polaris"].rsplit(":", 1)[1] == images["polaris-bootstrap"].rsplit(":", 1)[1],
           "Polaris and its admin tool are on different releases")
    version = compose(POLARIS_VERSION="1.8.0", SUPERSET_VERSION="6.0.0", MINIO_MC_TAG="RELEASE.x")
    expect(version["polaris"]["image"].endswith(":1.8.0")
           and version["polaris-bootstrap"]["image"].endswith(":1.8.0")
           and version["setup_bucket"]["image"].endswith(":RELEASE.x")
           and version["superset"]["build"]["args"]["SUPERSET_VERSION"] == "6.0.0"
           and version["superset-init"]["build"]["args"]["SUPERSET_VERSION"] == "6.0.0",
           "the version settings do not reach the images")
    dockerfile = (LAKEHOUSE / "superset/Dockerfile").read_text()
    expect("FROM apache/superset:${SUPERSET_VERSION}" in dockerfile and ":latest" not in dockerfile,
           "the Superset image is built from a floating base")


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
