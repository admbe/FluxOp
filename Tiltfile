# Flux lab loop (namespace flux-lab on the lab cluster). Runbook and boundaries: docs/DEV-LAB.md.
#
#   tilt up --port 10352                                      # Tilt UI http://localhost:10352
#   tilt up --port 10352 -- --pytest "tests/test_cost.py"     # choose what lab-pytest runs
#
# Web (Vite dev server, HMR): http://localhost:18765    API: http://localhost:18766/api/health
#
# The lab cluster's kube context and registry live in lab/lab.local.json (untracked; template
# lab/lab.example.json). Saving a file under api/ syncs it into the running pod, where
# `uvicorn --reload` restarts the server; saving under frontend/ syncs it into the Vite container,
# which hot-reloads the page. No commit, push, CI run or image build is involved. A change to
# requirements*.txt, constraints.txt, the frontend lockfile or a lab Dockerfile rebuilds that image,
# pushes it to the lab registry and replaces the pod (and with it the synthetic database).

lab = read_json('lab/lab.local.json', default={})
context = lab.get('context', '')
if not context or not lab.get('registry'):
    fail('copy lab/lab.example.json to lab/lab.local.json and set the lab context and registry (docs/DEV-LAB.md)')
allow_k8s_contexts(context)
if k8s_context() != context:
    fail('flux-lab deploys only to context ' + context + ' (lab/lab.local.json); current: ' + k8s_context())

config.define_string('pytest', usage='test paths lab-pytest runs, relative to /app in the pod')
cfg = config.parse()
pytest_paths = cfg.get('pytest', 'tests/test_lab_seed.py tests/test_api_integration.py tests/test_config_operational_guard.py')

# A private registry path; the cluster pulls with the lab-registry secret in flux-lab.
default_registry(lab['registry'])

# Build with the docker CLI so BuildKit reads lab/<name>.Dockerfile.dockerignore.
api_build = 'docker build -f lab/api.Dockerfile -t '
custom_build(
    'flux-lab-api',
    command=api_build + '$EXPECTED_REF .',
    command_bat=api_build + '%EXPECTED_REF% .',
    deps=['.'],
    ignore=[
        '.git', '.claude', 'data', '.pytest_cache', '**/__pycache__', '**/*.pyc',
        'frontend/node_modules', 'frontend/dist', 'frontend/test-results', 'frontend/.playwright',
        'frontend/*.tsbuildinfo', 'lab/lab.local.json',
    ],
    live_update=[
        fall_back_on(['requirements.txt', 'requirements-dev.txt', 'constraints.txt', 'lab/api.Dockerfile',
                      'lab/api.Dockerfile.dockerignore']),
        # The whole tree, so the tests in the pod see current sources (some read frontend/ and docs/);
        # uvicorn reloads only for changes under api/.
        sync('.', '/app'),
    ],
)

web_build = 'docker build -f lab/web.Dockerfile -t '
custom_build(
    'flux-lab-web',
    command=web_build + '$EXPECTED_REF .',
    command_bat=web_build + '%EXPECTED_REF% .',
    deps=['frontend', 'lab/web.Dockerfile', 'lab/web.Dockerfile.dockerignore'],
    ignore=['frontend/node_modules', 'frontend/dist', 'frontend/test-results', 'frontend/.playwright',
            'frontend/*.tsbuildinfo'],
    live_update=[
        fall_back_on(['frontend/package.json', 'frontend/package-lock.json', 'lab/web.Dockerfile',
                      'lab/web.Dockerfile.dockerignore']),
        sync('frontend', '/app/frontend'),
    ],
)

k8s_yaml('lab/runtime.yaml')
k8s_resource('flux-lab', port_forwards=['18765:18765', '18766:8765'], labels=['lab'],
             objects=['flux-lab-isolated:networkpolicy'],
             links=[link('http://localhost:18765', 'Flux (Vite)'),
                    link('http://localhost:18766/api/health', 'API health'),
                    link('http://localhost:18766/docs', 'API docs')])

def pod(container):
    return ['kubectl', '--context', context, '-n', 'flux-lab', 'exec', 'deploy/flux-lab', '-c', container, '--']

# Checks against the synced source in the pod: the image's Python 3.12 / Node 22 and locked dependencies.
# The Python checks drop the pod's FLUX_* settings first, so tests see the environment CI gives them.
clean_env = 'for v in $(env | grep -o "^FLUX_[A-Z0-9_]*"); do unset "$v"; done; '
local_resource('lab-pytest',
               cmd=pod('api') + ['sh', '-c', clean_env + 'exec python -m pytest -q -p no:cacheprovider ' + pytest_paths],
               resource_deps=['flux-lab'], labels=['checks'],
               trigger_mode=TRIGGER_MODE_MANUAL, auto_init=False)
# CI's Python gate: a throwaway PostgreSQL 16 from the pgserver wheel (scripts/ci_postgres.py), then
# scripts/run_tests_parallel.py over every tests/test_*.py module.
ci_gate = ('export GITHUB_ENV="$(mktemp)"; python scripts/ci_postgres.py start >/dev/null || exit 1; ' +
           'set -a; . "$GITHUB_ENV"; set +a; python scripts/run_tests_parallel.py --workers 4; rc=$?; ' +
           'python scripts/ci_postgres.py stop >/dev/null; exit $rc')
local_resource('lab-tests-full', cmd=pod('api') + ['sh', '-c', clean_env + ci_gate],
               resource_deps=['flux-lab'], labels=['checks'],
               trigger_mode=TRIGGER_MODE_MANUAL, auto_init=False)
local_resource('lab-web-lint', cmd=pod('web') + ['npm', 'run', 'lint'],
               resource_deps=['flux-lab'], labels=['checks'],
               trigger_mode=TRIGGER_MODE_MANUAL, auto_init=False)
local_resource('lab-web-build', cmd=pod('web') + ['npm', 'run', 'build'],
               resource_deps=['flux-lab'], labels=['checks'],
               trigger_mode=TRIGGER_MODE_MANUAL, auto_init=False)
