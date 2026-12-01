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

from .contracts import LAKEHOUSE, expect, known_issue


OVERRIDES = {
    "S3_BUCKET": "fixture-bucket",
    "SPARK_CATALOG_NAME": "fixturecat",
    "NVIDIA_SOURCE_PATH": "/unit/raw",
    "NVIDIA_NS_BRONZE": "unitbronze",
    "NVIDIA_SILVER_MODE": "inplace",
}


def compose():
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
        env={**os.environ, **OVERRIDES},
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
@known_issue("M03")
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
    "job", ["helm-minio", "helm-polaris", "compose-minio", "batch"]
)
@known_issue("M04")
def test_failed_job_propagates_io_error(tmp_path, request, job):
    marker = tmp_path / "failed-child"
    env = {"MARKER": str(marker), "PATH": str(tmp_path)}
    if job == "batch":
        shutil.copy(
            LAKEHOUSE / "evaluation/alpasim/run_batch.sh", tmp_path / "run_batch.sh"
        )
        executable(tmp_path / "run_scene.sh", 'touch "$MARKER"; exit 42')
        executable(tmp_path / "repo/.venv/bin/python", "exit 43")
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


@pytest.mark.parametrize(
    "doc", ["deploy/README.md", "deploy/helm/lakehouse/templates/NOTES.txt"]
)
@pytest.mark.parametrize("boundary", ["entry", "arguments"])
@known_issue("M05")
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
@known_issue("M20")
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
