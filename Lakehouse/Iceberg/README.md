
> [!NOTE]
> The stack's ports listen on `127.0.0.1` only, so `localhost` below means the machine
> that runs Compose. From another machine, open an SSH tunnel
> (`ssh -L 8088:localhost:8088 -L 9001:localhost:9001 <host>`) and keep using `localhost`.
> To publish the ports on a network address instead, set `LAKEHOUSE_BIND_ADDR` in `.env`
> and change the default passwords; the stack refuses to start otherwise. Trino and the
> Spark UI have no login and have their own switches. See `.env.example`.

# Version Check

### 🛠 Versions

| Software | Version | Repository / Base Image |
| --- | --- | --- |
| **Apache Polaris** | `1.5.0` (`POLARIS_VERSION`) | `apache/polaris` |
| **MinIO** | `2025-09-07T16-13-09Z` | `quay.io/minio/minio` |
| **Apache Spark** | `3.5.5` | `tabulario/spark-iceberg` |
| **Scala** | `2.12.18` | `tabulario/spark-iceberg` |
| **Apache Iceberg** | `1.8.1` | `tabulario/spark-iceberg` |

---

### 🔍 How to Verify Versions

You can verify the installed software versions using the following commands:

1. **Apache Polaris**

    Inspect the catalog image selected by Compose and its health status.

    ```bash
    docker compose images polaris
    docker compose ps polaris
    ```

2. **MinIO**

    Execute the version command inside the MinIO container to check the specific release tag.
    
    ```bash
    docker exec -it minio minio --version
    ```

3. **Apache Spark & Scala**

    Run the `spark-submit` command inside your Spark container to view both Spark and Scala versions.
    
    ```bash
    # Run inside the Spark container
    spark-submit --version
    ```

4. **Apache Iceberg**

    Since Iceberg is bundled as a library, check the version by inspecting the JAR filename in the `jars` directory.
    
    ```bash
    ls jars | grep iceberg
    # Example: iceberg-spark-runtime-3.5_2.12-1.8.1.jar
    # (3.5 = Spark, 2.12 = Scala, 1.8.1 = Iceberg version)\
    ```

---

# Start Iceberg

0. **Open the lakehouse directory from the repository root**
    ```bash
    cd Lakehouse/Iceberg
    ```

1.  **Create a `.env` file**
    ```bash
    cp example.env .env
    ```
      - Refer to the `example.env` file for configuration.
    > [!NOTE]
    > The `MINIO_ROOT_USER` and `AWS_ACCESS_KEY_ID`, as well as the `MINIO_ROOT_PASSWORD` and `AWS_SECRET_ACCESS_KEY` in the `.env` file, must match each other. 
    >
    > The USER must be at least 5 characters long, and the PASSWORD must be at least 8 characters long.

2.  **Grant execution permissions and run `start.sh`**

    ```bash
    chmod +x start.sh
    ./start.sh
    ```

3. **Verify initial provisioning**

    ```bash
    docker compose ps --all preflight polaris-bootstrap setup_bucket polaris-setup superset-init
    ```

    The five one-shot services should exit successfully. `preflight` fails, and no
    service that publishes a port or stores a password starts, when the ports are
    published beyond this machine while the default passwords are still in use
    (`docker compose logs preflight` names them). The bucket and named
    Polaris catalog are created during setup. Open the MinIO console at
    `http://localhost:9001` to inspect the configured bucket.

    To change a password or key later, set it in `.env` and run `./start.sh` again. For
    some there is more to do or to know:

    - Put a value that contains `$`, or `#` after a space, in single quotes. Without them
      Compose drops that part. Write a single quote inside them as `\'`.
    - `SUPERSET_ADMIN_PASSWORD` is applied at every start, except for the default
      `admin`. Change it in `.env`: a password that is changed inside Superset lasts
      only until the next start. Earlier versions of this stack applied it only at the
      very first start. So after an update from one of them, put the password that you log
      in with into `.env` before you start: an older one there would replace it.
    - After a change of `SUPERSET_SECRET_KEY`, `superset-init` encrypts the passwords of
      the saved database connections again. It knows the key of `example.env`; any other
      former key has to be in `SUPERSET_PREVIOUS_SECRET_KEY` for that start.
    - `POLARIS_ROOT_CLIENT_SECRET`, `POLARIS_PG_PASSWORD` and `SUPERSET_DB_PASSWORD` are
      stored in the databases at the first start, and have to be changed there first:
      the first one as `.env.example` describes, the other two in `psql` with
      `ALTER ROLE <user> PASSWORD '<new password>'`. Do not use `$` in
      `POLARIS_PG_PASSWORD`, nor `@` or `%` in `SUPERSET_DB_PASSWORD`: Polaris and
      Superset would read them as something else.

    `polaris-bootstrap` also succeeds when `polaris_pg_data/` already holds the
    catalog. It fails, and Polaris does not start, when that catalog was created by
    a Polaris release with another database schema: the log then says `Incompatible
    JDBC schema version`. `.env.example` explains which release goes with which
    catalog (`POLARIS_VERSION`).

    Polaris is started with `polaris.features.PURGE_VIEW_METADATA_ON_DROP=false`
    (`docker-compose.yml`, and the Helm chart). With their defaults, Polaris 1.3.0
    and 1.5.0 answer `Unable to purge entity` to every `DROP VIEW`, and the Gold
    stage drops the score-selected views of earlier runs that it no longer rebuilds;
    it ends with an error that names this setting when the catalog refuses. A stack
    that is already running takes the setting when `./start.sh` runs again, which
    recreates the `polaris` container. A dropped view leaves its metadata files in
    the bucket.

4. **Verify Spark can read the catalog**

    ```bash
    docker compose exec -w /opt/spark spark-iceberg python -c 'from nvidia_ingestion.config import NvidiaPipelineConfig, build_spark_session; c = NvidiaPipelineConfig(); s = build_spark_session(c); s.sql(f"SHOW NAMESPACES IN {c.spark_catalog_name}").show(); s.stop()'
    ```

    A fresh warehouse can return an empty namespace list. Spark exposes its job UI
    on port 4040 while the application is running. Compose stores the MinIO
    objects in `minio_data/` and the PostgreSQL-backed Polaris catalog in
    `polaris_pg_data/` alongside the Compose file.

5. **Query through Trino (optional)**

    ```bash
    docker compose exec trino trino --execute "SHOW SCHEMAS FROM iceberg"
    docker compose exec trino trino --execute "SELECT count(*) FROM iceberg.nvidia_gold.camera"
    ```

    Trino reads the tables of the catalog, also those whose names are not all lower
    case (`iceberg.rest-catalog.case-insensitive-name-matching` in
    `trino/etc/catalog/iceberg.properties`), and the Silver and Gold layers of
    `nvidia_ingestion`.

    Silver and Gold are Iceberg views, and a view carries its SQL per engine. Spark
    stores a Spark text only, and for such a view Trino answers
    `Cannot read unsupported dialect 'spark'`. The Silver and Gold stages therefore
    store the query a second time, written for Trino
    (`nvidia_ingestion/trino_views.py`), and print how many views carry it:

    - Views built before this keep their Spark text, and stay unreadable from Trino,
      until the stages run again (`python -m nvidia_ingestion.pipeline --silver --gold`).
      The Gold stage scores the clips again and replaces `clip_scores`, so give it
      the options of the run that built the views (`--backend`, `--top-pct`,
      `--failures-pct`). To keep the Gold of a run, release it before the next one
      ([Suites of Gold](evaluation/README.md#suites-of-gold)).
    - The text for Trino names the catalog as Trino knows it: the file name of its
      properties file under `trino/etc/catalog/`, `iceberg` here. Set
      `TRINO_CATALOG_NAME` when that differs from `SPARK_CATALOG_NAME`; `off` stores
      no text for Trino.
    - While a stage rebuilds a view, Trino can answer with the error above for that
      view for a moment. A view that could not be given its text for Trino is named in
      a `[WARN]` line; the run does not fail for it, since Spark reads the view either
      way.
    - Other views created from Spark (the legacy `transform_silver.py`, `build_gold.py`
      and `full_ingest.py`, the benchmark scripts) carry a Spark text only. From Trino,
      query the tables behind them.
    - A view finds its columns by position. One that an earlier release wrote with
      `SELECT *` shows values under the wrong names once the table below it was loaded
      with other columns; Trino refuses it then. A Silver view over registered files
      takes `clip_id` from their names, and shows other ids once `nvidia_runner bronze`
      has copied the data into files of its own. The loads and the Silver builds name
      such views in a `[WARN]` line, and the Gold builders stop at them. Build Silver
      again, then Gold.
    - Trino refuses two names that differ only in case (`Duplicate table names are not
      supported`). `register_bronze`, `nvidia_runner` and `full_ingest.py` put raw tables
      such as `lidar` and `egomotion` into `nvidia_bronze`, next to the `Lidar` and
      `EgoMotion` of the pipeline, which keeps its own raw tables in `nvidia_bronze_raw`.
      Their Silver views have the raw names too, and Gold scoring copies these. If you use
      only the pipeline now, drop the raw ones in Spark, the views in `nvidia_gold` first,
      then those in `nvidia_silver`, then the tables in `nvidia_bronze`: every load prints
      the statements. Do not add `PURGE` and do not drop them from Trino, for the tables
      refer to the dataset's own files. While `nvidia_runner` is in use, keep them: its
      Gold tables are built from these Silver views.

6. **Look at the results of driving policies in Superset (optional)**

    ```bash
    python superset/build_eval_import.py
    ```

    puts a dashboard over the `eval` tables there ([Scorecard](evaluation/README.md#scorecard)). It
    needs `requests` and `pyyaml`. `superset/build_nvidia_import.py` and
    `superset/setup_nvidia_dashboard.py` belong to an earlier layout of the tables, and their charts
    find nothing in a lakehouse that `nvidia_ingestion/pipeline.py` has built.
