# Development lab loop

A change reaches a verdict on the normal path only after a branch push, a pull request and a
`Flux CI / build` run (one job at a time, tens of minutes). This page describes a shorter loop that
runs before that path: Tilt keeps Flux running in a Kubernetes namespace on a lab cluster, on
synthetic data, and copies every saved file into the running pod. It does not change the release
path: production is still built, tested and deployed only by the CI and deploy pipeline.

| Loop | Where | Turnaround | Answers |
| --- | --- | --- | --- |
| Local | Workstation (`python app.py`, `npm run dev`; README "Development mode") | Seconds | UI behaviour against whatever local database you have |
| Lab | Namespace `flux-lab` on the lab cluster, driven by Tilt | A few seconds from saving an `api/` file to the restarted API; under a second from saving a `frontend/` file to the updated page | Does this source boot, render on a representative estate, and pass the Python suite, lint and build in the CI toolchain |
| CI | Gitea `Flux CI / build` | Tens of minutes | The merge gate |

![The three loops: the workstation with its local loop, the lab registry, the flux-lab namespace on the lab cluster, Gitea, and production on Azure App Service](diagrams/flux-lab.svg)

The picture is a [homelab-diagram](https://github.com/Goblinmine/homelab-diagram) project,
`docs/diagrams/flux-lab.homelab.json`. To change it, open that file in the editor, then export the SVG
over `docs/diagrams/flux-lab.svg`. It carries no lab address or identifier, like the rest of this page.

## What runs

The root `Tiltfile` builds two images from this checkout, pushes them to a private path of the lab
registry and runs them as one pod in namespace `flux-lab` (`lab/runtime.yaml`):

| Container | Image | Runs |
| --- | --- | --- |
| `api` | `lab/api.Dockerfile`: Python 3.12, `requirements.txt` + `requirements-dev.txt` under `constraints.txt` (as CI installs them), plus pytest and watchfiles | `scripts/lab_seed.py`, then `uvicorn api.main:app --reload --reload-dir api` on port 8765 |
| `web` | `lab/web.Dockerfile`: Node 22, `npm ci` from the lockfile | The Vite dev server on port 18765; its `/api` proxy reaches the API on `127.0.0.1:8765` in the same pod |

The cluster's kube context and the registry path are read from `lab/lab.local.json`, which is
untracked (template `lab/lab.example.json`), so no lab identifier is committed. The Tiltfile refuses
to run against any other context.

| Local URL (while `tilt up` runs) | What |
| --- | --- |
| `http://localhost:10352` | Tilt UI (`tilt up --port 10352`) |
| `http://localhost:18765` | Flux through the Vite dev server, with hot module replacement |
| `http://localhost:18766/api/health` | The API directly (`/docs` for the OpenAPI UI) |

These ports are chosen not to collide with other Tilt loops on the same workstation (Tilt's default
10350 and the ports other projects forward). Vite listens on 18765 inside the pod too, so the HMR
websocket needs no override.

## Daily use

```powershell
tilt up --port 10352                                     # UI :10352, web :18765, API :18766
tilt up --port 10352 -- --pytest "tests/test_cost.py"    # choose what lab-pytest runs
tilt down                                                # removes the lab objects; namespace and pull secret remain (no --port flag)
```

- **Backend.** A save under the checkout is copied into the `api` container; `uvicorn --reload`
  restarts the server only for changes under `api/`, typically within a few seconds.
- **Frontend.** A save under `frontend/` is copied into the `web` container and Vite pushes the module
  to the open page without a reload, typically in under a second.
- **Image rebuilds.** A change to `requirements*.txt`, `constraints.txt`, `frontend/package*.json` or a
  lab Dockerfile rebuilds that image, pushes it and replaces the pod (build, push, then the seed and
  startup; under a minute for a dependency change with a warm cache). The first `tilt up` on a cold
  Docker cache adds the base images and the full `pip install`/`npm ci`.
- **Fresh data.** The database lives in the pod's `emptyDir`; any pod replacement (an image rebuild,
  `kubectl delete pod`) reseeds it in about 10 s.

### Checks in the pod

Manual resources in the Tilt UI (or `tilt trigger <name> --port 10352`). They run against the source
synced into the pod, with the image's interpreters and locked dependencies. The Python checks unset
the pod's `FLUX_*` settings first, so tests see the environment CI gives them.

| Resource | Runs |
| --- | --- |
| `lab-pytest` | `python -m pytest -q <paths>`; default `tests/test_lab_seed.py tests/test_api_integration.py tests/test_config_operational_guard.py` |
| `lab-tests-full` | CI's Python gate: a throwaway PostgreSQL 16 from `scripts/ci_postgres.py`, then `scripts/run_tests_parallel.py --workers 4`. The heaviest check; it fits inside the API container's memory limit |
| `lab-web-lint` | `npm run lint` (`tsc -b` and eslint) |
| `lab-web-build` | `npm run build` (`tsc -b && vite build`, the frontend CI gate); fits inside the web container's memory limit |

Not in the lab: the Playwright end-to-end and accessibility suites (`npm run test:e2e`), which need
browser binaries the web image does not carry. Run them locally.

## Boundaries

- **Synthetic data only.** `scripts/lab_seed.py` generates every row from a fixed random seed:
  four fictitious subscriptions (`00000000-0000-4000-8000-0000000000a1` to `…a4`, named "Lab …"),
  240 resources across nine resource types and four regions, 46 inventory-rule opportunities, 54
  Advisor cost recommendations, 120 days of resource-level daily cost (57,600 rows for two cost
  types, with injected spikes so the anomaly pages have findings), 14 months of monthly cost and
  three reservations. It then runs the derived steps a synchronization runs (opportunity confidence,
  valuation, cost anomalies, the current tables). The database is about 29 MB and takes about 10 s to
  build. No production database, snapshot or export is copied into the lab, and none may be.
  `tests/test_lab_seed.py` keeps the seed working as the schema changes.
- **Offline.** No Azure credential, Key Vault reference, model key or MCP token is configured. The
  embedded sync worker is off (`FLUX_SYNC_WORKER_MODE=external`), so no collector runs; Cost
  Management, the Cost Details backfill, AVD, the FinOps Toolkit download, Ask Flux AI and `/mcp` are
  disabled by their settings; every outbound endpoint Flux reads from the environment (ARM, retail
  prices, FOCUS storage, wiki, ServiceNow, model providers) points at a closed loopback port. The
  `flux-lab-isolated` NetworkPolicy denies all ingress and egress, so DNS, public and LAN requests
  from the pod fail.
- **Mock sign-in.** `FLUX_AUTH_MODE=mock` with `FLUX_ALLOW_MOCK_AUTH=true` signs every request in as
  "Lab Administrator". The production guard is unaffected: mock auth fails closed whenever
  `WEBSITE_SITE_NAME` is set, and the seed refuses to run there.
- **Development planes.** DuckDB serves both planes (`FLUX_OPERATIONAL_DATABASE_ENABLED=false`) and
  reads are direct (`FLUX_ANALYTICS_SNAPSHOT_MODE=direct`), as in local development. Snapshot
  publishing and the PostgreSQL operational store are exercised by the test suite, not by the running
  lab.
- **No ingress.** Only `kubectl port-forward`, which Tilt opens. No Ingress, LoadBalancer or DNS name.
- **Not a release source.** Lab images report commit `lab` and are never promoted.

## One-time setup

- Tilt 0.37.8 or later on `PATH`; Docker on the workstation, signed in to the lab registry with push
  rights; a kubeconfig holding the lab cluster's context.
- `lab/lab.local.json` from `lab/lab.example.json`, naming that context and a registry path whose
  organisation is private.
- The namespace and a pull secret for that registry:

```bash
kubectl --context <lab context> create namespace flux-lab
kubectl --context <lab context> label namespace flux-lab \
  app.kubernetes.io/part-of=flux-lab purpose=dev-lab app.kubernetes.io/managed-by=tilt
kubectl --context <lab context> -n flux-lab create secret docker-registry lab-registry \
  --docker-server=<registry host> --docker-username=<user> --docker-password=<read token>
```

Resource requests are modest (API 250m CPU / 768 MiB, web 100m / 512 MiB) with memory limits of 3 GiB
and 2 GiB, sized for the in-pod checks.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Tilt: *copy lab/lab.example.json to lab/lab.local.json* | The untracked lab config is missing in this checkout |
| Tilt: *flux-lab deploys only to context …* | The current kube context differs from `lab/lab.local.json` |
| Push fails with 401, or the pod shows `ImagePullBackOff` | The registry login on the workstation or the `lab-registry` secret is missing or stale |
| `tilt up` without `--port 10352` | Tilt takes 10350 and may collide with another running Tilt |
| A test passes in the pod but fails in CI, or the reverse | Check `FLUX_*` variables: the checks unset the pod's, CI sets none apart from `FLUX_TEST_POSTGRES_URL` |
| Tilt log lines *failed to create fsnotify watcher: too many open files* | The node's inotify instance limit is exhausted for log streaming. Pod logs in the Tilt UI may stop; sync, reload and HMR keep working. `kubectl logs` still reads them |
| A request in the lab hangs, then fails | Expected for any path that calls out: egress is denied |
