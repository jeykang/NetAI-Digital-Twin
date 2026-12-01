"""Provision the configured Polaris catalog after the realm and bucket are ready."""
import json
import os
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


def ensure_catalog(env):
    catalog_uri = env["POLARIS_URI"].rstrip("/")
    management_uri = catalog_uri.removesuffix("/api/catalog") + "/api/management/v1/catalogs"
    realm = {"Polaris-Realm": env["POLARIS_REALM"]}
    form = urlencode({
        "grant_type": "client_credentials",
        "client_id": env["POLARIS_ROOT_CLIENT_ID"],
        "client_secret": env["POLARIS_ROOT_CLIENT_SECRET"],
        "scope": env["POLARIS_SCOPE"],
    }).encode()
    with urlopen(Request(catalog_uri + "/v1/oauth/tokens", form, realm), timeout=30) as response:
        token = json.load(response)["access_token"]
    headers = {**realm, "Authorization": "Bearer " + token, "Content-Type": "application/json"}
    name = env["POLARIS_CATALOG_NAME"]
    lookup = Request(management_uri + "/" + quote(name, safe=""), headers=headers)
    try:
        with urlopen(lookup, timeout=30):
            return
    except HTTPError as error:
        if error.code != 404:
            raise

    warehouse = "s3://" + env["S3_BUCKET"]
    endpoint = env["AWS_S3_ENDPOINT"]
    catalog = {
        "name": name, "type": "INTERNAL", "readOnly": False,
        "properties": {"default-base-location": warehouse},
        "storageConfigInfo": {
            "storageType": "S3", "allowedLocations": [warehouse],
            "endpoint": endpoint, "endpointInternal": endpoint, "pathStyleAccess": True,
        },
    }
    data = json.dumps({"catalog": catalog}).encode()
    try:
        with urlopen(Request(management_uri, data, headers), timeout=30):
            pass
    except HTTPError as error:
        if error.code != 409:
            raise
        # Another installer can create the same catalog between the GET and POST.
        with urlopen(lookup, timeout=30):
            pass


if __name__ == "__main__":
    ensure_catalog(os.environ)
