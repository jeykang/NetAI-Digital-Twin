# Lakehouse deployment

Helm chart to deploy the medallion lakehouse (Polaris + Postgres + MinIO + Spark) to
Kubernetes. All knobs are parameterized in `helm/lakehouse/values.yaml` (defaults mirror
`docker-compose.yml` / `.env.example`, so dev is unaffected); override per environment.

## Key property: deploy before or after the data lands
Ingestion is **register-in-place over data-at-rest** — the services come up empty and only
touch raw data when you run the ingestion jobs. So the SSD data can be uploaded first and
the lakehouse stood up later (or vice-versa). Register-in-place stores **absolute paths** in
Iceberg manifests, so the raw-data mount (`rawData.mountPath`) must stay **stable** after
registration. Existing snapshots created by an older registrar may still name its staging
links. Keep those paths and any backing FUSE mounts available for as long as those
snapshots must be readable. A new registration publishes the original selected
Parquet paths in one Iceberg commit.

## Deploy
```bash
# Run from Lakehouse/Iceberg.
# dev / self-contained (in-cluster MinIO + chart-managed secrets + PVCs)
helm upgrade --install lakehouse deploy/helm/lakehouse -n lakehouse --create-namespace

# prod (external secret + admin-bound raw-data PVC + real image)
kubectl create secret generic lakehouse-secrets -n lakehouse \
  --from-literal=POLARIS_CREDENTIAL=... --from-literal=AWS_ACCESS_KEY_ID=... # (see .env.example [SECRET] rows)
helm upgrade --install lakehouse deploy/helm/lakehouse -n lakehouse \
  -f deploy/helm/lakehouse/values-prod.yaml
```

An upgrade that changes a setting, a chart-managed secret or the mounted code restarts the
pods that read it. A pipeline that is running in the Spark pod ends with the pod, so upgrade
between runs. The first upgrade from a chart whose pods do not have the `checksum/`
annotations restarts all of them, whatever it changes. The content of an external secret is
not compared: after a change in it, restart the pods with
`kubectl rollout restart deployment,statefulset -n lakehouse`.

Helm 3 reports success even if the Spark pod cannot start, also with `--wait` or
`--atomic`. So check it after an install or upgrade:
```bash
kubectl rollout status deployment/lakehouse-spark -n lakehouse
```

## Run ingestion after uploading the data

The default pod uses the public Spark/Iceberg image with the core Python packages
mounted by the chart. The install jobs bootstrap the realm, create the bucket, and
provision the named warehouse catalog. A custom image can supply its own packages
with `spark.mountCoreCode=false`.

Register the extracted files in `rawData.mountPath` (Bronze) and filter them (Silver).
```bash
POD=$(kubectl get pod -l app=spark -n lakehouse -o name | head -1)
kubectl exec -it $POD -n lakehouse -- python -m nvidia_ingestion.pipeline --bronze --silver

# To run only raw Bronze registration instead:
kubectl exec -it $POD -n lakehouse -- spark-submit nvidia_ingestion/run_register_bronze.py nfs
```

Gold selects the hardest clips by scores that are computed outside Spark and stored next to
the dataset. Run the programs that compute them on a machine that has this repository and can
write to the same files; `planning/README.md` lists them under "Difficulty signals". Then build
Gold. Without a score for any clip this stage stops and names the folders it searched.
```bash
kubectl exec -it $POD -n lakehouse -- python -m nvidia_ingestion.pipeline --gold
```

The next run replaces this Gold. `python -m nvidia_ingestion.release_gold make NAME` keeps it under a name
that evaluations can cite (`evaluation/README.md`, "Suites of Gold"); add `--out` with a folder that the pod
can write to.

## Layout
- `helm/lakehouse/` — the chart (`values.yaml` = definable variables; `values-prod.yaml` = overlay).
- `docker/Dockerfile.spark` — the Spark image with ingestion code baked in (built by CI).
- Config contract + `[SECRET]` flags: repo-root `.env.example`. Config code: `kaist_ingestion/config.py`, `nvidia_ingestion/config.py` (env-driven, pyspark-free to import).
