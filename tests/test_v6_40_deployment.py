"""V6-40: the deployment configuration and the runbook must stay honest.

Where this runs: the plain `unittest` suite
(`uv run python -m unittest discover -s tests`). It needs **no Docker, no
network and no database** — it reads the committed manifests and the runbook
and pins their shape, so a later edit that breaks a promise made here fails
the suite instead of a deployment.

What is pinned, and why:

* the image installs from the committed lock file, on the Python version this
  repository records, as a non-root user, and carries both deploy units'
  commands — one artifact, two commands;
* the compose topology is the approved one: a database with pgvector, Redis,
  the API, the worker and an ingress, with the ingress not buffering the three
  streaming routes and enforcing the application's own upload ceiling;
* the committed example profiles carry **placeholders only** and satisfy the
  shipped production validator (`core/config.py::production_config_errors`),
  which is the strongest available statement that a staging environment built
  from them passes V6-10;
* the runbook states the deploy order, the expand/contract rule, the
  no-downgrade rollback rule, the RPO/RTO figures and the object-storage gap.

The credential detection is the repository's own, reused from
`tests/test_frontend_bundle_secrets.py`, so the two cannot drift apart: a
rule that is loosened there is loosened here, and a value that would be
flagged in the SPA bundle is flagged in an environment file too.
"""

import importlib.util
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
DOCKERFILE = DEPLOY / "Dockerfile"
COMPOSE_STAGING = DEPLOY / "docker-compose.yml"
COMPOSE_PRODUCTION = DEPLOY / "docker-compose.production.yml"
INGRESS_STAGING = DEPLOY / "nginx" / "ingress.conf"
INGRESS_PRODUCTION = DEPLOY / "nginx" / "ingress.production.conf"
PROXY_HEADERS = DEPLOY / "nginx" / "proxy-headers.inc"
ENV_STAGING = DEPLOY / "env" / "staging.env.example"
ENV_PRODUCTION = DEPLOY / "env" / "production.env.example"
RUNBOOK = ROOT / "docs" / "deployment-v6.md"

# The streaming routes the ingress must not buffer (docs/architecture-v6.md).
SSE_ROUTES = (
    "/api/chat/stream",
    "/api/chat/messages/stream",
    "/api/inbox/events",
)

# The settings the production validator refuses to start without.
REQUIRED_IN_PRODUCTION = (
    "JWT_SECRET_KEY",
    "CORS_ORIGINS",
    "SQL_ECHO",
    "RATE_LIMIT_BACKEND",
    "API_KEY_PEPPER",
    "INTEGRATION_WEBHOOK_SECRET",
    "TRUSTED_PROXY_IPS",
    "DOCS_ENABLED",
)

# A setting whose NAME says it is secret material.
SECRET_NAME = re.compile(r"(SECRET|TOKEN|PASSWORD|PEPPER|_KEY)$")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def parse_env(text: str) -> dict[str, str]:
    """The KEY=VALUE pairs of an environment file, comments ignored."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        key, separator, value = stripped.partition("=")
        if not separator:
            continue
        values[key.strip()] = value.strip()
    return values


def load_compose(path: Path) -> dict:
    return yaml.safe_load(read(path))


def nginx_block(text: str, marker: str) -> str:
    """The block that starts with `marker`, braces matched."""
    start = text.find(marker)
    if start < 0:
        raise AssertionError(f"no block starting with {marker!r}")
    depth = 0
    for index in range(start, len(text)):
        character = text[index]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unterminated block {marker!r}")


def max_upload_mb_default() -> int:
    """The application's own upload ceiling, read from the source.

    Read from the source rather than imported, because the imported value
    depends on the developer's `.env` and the test must not.
    """
    source = read(ROOT / "src" / "site_gpt" / "app" / "core" / "config.py")
    match = re.search(
        r'MAX_UPLOAD_MB\s*=\s*int\(os\.getenv\("MAX_UPLOAD_MB",\s*"(\d+)"\)\)',
        source,
    )
    if match is None:
        raise AssertionError("MAX_UPLOAD_MB has no literal default in core/config.py")
    return int(match.group(1))


def find_credentials(text: str) -> list[str]:
    """The repository's own credential rules, applied to `text`.

    Loaded from the sibling module by path, so the rule set is the one the
    SPA-bundle gate uses rather than a copy that can drift.
    """
    path = ROOT / "tests" / "test_frontend_bundle_secrets.py"
    spec = importlib.util.spec_from_file_location("_frontend_bundle_secrets", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise AssertionError(f"cannot load the credential rules from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.find_credentials(text)


class DockerfileTests(unittest.TestCase):
    """One immutable image for both deploy units."""

    def setUp(self):
        self.dockerfile = read(DOCKERFILE)

    def test_the_python_version_is_the_one_this_repository_records(self):
        recorded = read(ROOT / ".python-version").strip()
        self.assertTrue(recorded, ".python-version is empty")
        self.assertIn(
            recorded,
            self.dockerfile,
            "the Dockerfile does not pin the recorded Python version",
        )
        self.assertIn(f"ARG PYTHON_VERSION={recorded}", self.dockerfile)

    def test_the_dependencies_come_from_the_committed_lock_file(self):
        self.assertIn("uv.lock", self.dockerfile)
        sync = re.findall(r"uv sync[^\n]*", self.dockerfile)
        self.assertTrue(sync, "the image does not run `uv sync`")
        for command in sync:
            self.assertTrue(
                "--locked" in command or "--frozen" in command,
                f"{command!r} does not install from the committed lock file",
            )
        # The lock file is copied before the sources, so a source change does
        # not reinstall the world.
        self.assertLess(
            self.dockerfile.index("uv.lock"),
            self.dockerfile.index("COPY src ./src"),
        )

    def test_the_image_runs_as_a_non_root_user(self):
        users = re.findall(r"^USER\s+(\S+)", self.dockerfile, re.MULTILINE)
        self.assertTrue(users, "the image never switches user")
        self.assertNotIn("root", users)
        self.assertIn("useradd", self.dockerfile)

    def test_both_deploy_units_have_a_pinned_command(self):
        # The API is the image's default command...
        self.assertIn("site_gpt.app.main:app", self.dockerfile)
        self.assertIn("CMD", self.dockerfile)
        # ...and the worker is the second unit, from the same image.
        staging = load_compose(COMPOSE_STAGING)
        worker_command = " ".join(staging["services"]["worker"]["command"])
        self.assertIn("site_gpt.app.worker", worker_command)
        self.assertIn("python", worker_command)

    def test_the_health_check_uses_the_liveness_probe(self):
        self.assertIn("HEALTHCHECK", self.dockerfile)
        command = next(
            line
            for line in self.dockerfile.splitlines()
            if line.strip().startswith("CMD python")
        )
        self.assertIn("/health/live", command)
        # The readiness probe is a deployment concern, not the image's: a
        # dependency-degraded process must not be restarted in a crash loop.
        self.assertNotIn("/health/ready", command)

    def test_the_repository_layout_the_application_reads_is_kept(self):
        # `api/routes.py` serves the widget from a path relative to the
        # working directory, and Alembic resolves ./alembic the same way.
        self.assertIn("WORKDIR", self.dockerfile)
        self.assertIn("COPY src ./src", self.dockerfile)
        self.assertIn("COPY alembic ./alembic", self.dockerfile)
        self.assertIn("COPY alembic.ini ./", self.dockerfile)

    def test_the_upload_directory_belongs_to_the_unprivileged_user(self):
        self.assertIn("/app/uploads", self.dockerfile)
        self.assertRegex(self.dockerfile, r"chown[^\n]*app")


class ComposeTopologyTests(unittest.TestCase):
    """The topology D2 approved, as the manifests describe it."""

    def setUp(self):
        self.staging = load_compose(COMPOSE_STAGING)
        self.production = load_compose(COMPOSE_PRODUCTION)

    def test_the_rehearsal_carries_every_component_of_the_topology(self):
        services = self.staging["services"]
        for name in ("db", "redis", "api", "worker", "ingress"):
            self.assertIn(name, services, f"no {name} service")

    def test_the_database_carries_the_pgvector_extension(self):
        image = self.staging["services"]["db"]["image"]
        self.assertIn("pgvector", image)

    def test_redis_refuses_eviction_and_persists(self):
        # The job queue lives in a Redis list and has no copy elsewhere: an
        # evicting policy or a restart without persistence deletes work.
        command = " ".join(self.staging["services"]["redis"]["command"])
        self.assertIn("noeviction", command)
        self.assertIn("appendonly", command)

    def test_the_api_and_the_worker_are_the_same_artifact(self):
        api = self.staging["services"]["api"]
        worker = self.staging["services"]["worker"]
        self.assertEqual(api["image"], worker["image"])
        self.assertEqual(api["build"], worker["build"])

    def test_the_api_is_not_reachable_except_through_the_ingress(self):
        api = self.staging["services"]["api"]
        self.assertNotIn("ports", api, "the API must not publish a host port")
        self.assertIn("expose", api)
        self.assertIn("ports", self.staging["services"]["ingress"])

    def test_the_uploaded_bytes_go_to_the_object_store(self):
        # The rehearsal stands up an S3-compatible service in place of the
        # managed bucket, so the rehearsal exercises the production path.
        services = self.staging["services"]
        self.assertIn("storage", services, "no object store in the rehearsal")
        self.assertNotIn("ports", services["storage"], "the bucket must not be public")

    def test_no_deployment_mounts_an_upload_volume(self):
        # A volume is one host's disk: it is not shared between the API and the
        # worker the way the bucket is, and it is not what D2 approved.
        for compose in (self.staging, self.production):
            self.assertNotIn("uploads", compose.get("volumes", {}))
            for name in ("api", "worker"):
                mounts = compose["services"][name].get("volumes") or []
                for mount in mounts:
                    self.assertNotIn("uploads", str(mount))

    def test_the_production_profile_starts_no_local_database_or_redis(self):
        services = self.production["services"]
        self.assertNotIn("db", services)
        self.assertNotIn("redis", services)
        for name in ("api", "worker", "ingress"):
            self.assertIn(name, services)

    def test_the_production_profile_pins_the_promoted_artifact(self):
        for name in ("api", "worker"):
            service = self.production["services"][name]
            self.assertNotIn("build", service, "production must not build the image")
            self.assertIn("SITE_GPT_IMAGE", service["image"])

    def test_the_two_environments_do_not_share_one_profile_file(self):
        staging_env = self.staging["services"]["api"]["env_file"]
        production_env = self.production["services"]["api"]["env_file"]
        self.assertNotEqual(staging_env, production_env)
        self.assertEqual(["env/staging.env"], list(staging_env))
        self.assertEqual(["env/production.env"], list(production_env))

    def test_the_worker_disables_the_http_health_check(self):
        # The image probes the API's listener, which the worker does not have.
        for compose in (self.staging, self.production):
            worker = compose["services"]["worker"]
            self.assertEqual({"disable": True}, worker.get("healthcheck"))


class IngressTests(unittest.TestCase):
    """The proxy settings the streaming routes and the upload limit need."""

    def setUp(self):
        self.staging = read(INGRESS_STAGING)
        self.production = read(INGRESS_PRODUCTION)

    def test_the_streaming_routes_are_not_buffered(self):
        for text in (self.staging, self.production):
            for route in SSE_ROUTES:
                block = nginx_block(text, f"location {route} {{")
                self.assertIn(
                    "proxy_buffering off;",
                    block,
                    f"{route} is buffered — the frames would arrive in batches",
                )
                self.assertIn("proxy_cache off;", block)

    def test_the_upload_ceiling_matches_the_application(self):
        ceiling = max_upload_mb_default()
        for text in (self.staging, self.production):
            found = re.findall(r"client_max_body_size\s+(\d+)m;", text)
            self.assertTrue(found, "the ingress does not cap the request body")
            for value in found:
                self.assertEqual(
                    int(value),
                    ceiling,
                    "the ingress body limit and MAX_UPLOAD_MB disagree",
                )

    def test_the_forwarded_headers_are_set(self):
        headers = read(PROXY_HEADERS)
        for header in ("Host", "X-Forwarded-For", "X-Forwarded-Proto"):
            self.assertIn(header, headers)
        for text in (self.staging, self.production):
            for route in SSE_ROUTES:
                block = nginx_block(text, f"location {route} {{")
                self.assertIn("proxy-headers.inc", block)

    def test_every_api_location_proxies_to_the_api(self):
        # A location without a proxy_pass is served as a static file, and
        # nginx answers 404 for every API route through it. The staging
        # rehearsal hit exactly that, so it is pinned here.
        markers = [
            "location /api/ {",
            "location /widget.js {",
            "location /chat/ {",
            "location = /health {",
            "location = /health/live {",
            "location = /health/ready {",
        ] + [f"location {route} {{" for route in SSE_ROUTES]
        for text in (self.staging, self.production):
            for marker in markers:
                block = nginx_block(text, marker)
                self.assertIn(
                    "proxy_pass http://site_gpt_api;",
                    block,
                    f"{marker} does not proxy to the API",
                )

    def test_the_production_ingress_terminates_tls(self):
        self.assertIn("ssl_certificate", self.production)
        self.assertIn("listen 443 ssl;", self.production)
        self.assertNotIn("ssl_certificate", self.staging)

    def test_the_rehearsal_serves_the_spa_and_production_does_not(self):
        # The SPA is a CDN in production; the rehearsal serves it from the
        # ingress so the routing is exercised end to end.
        self.assertIn("/usr/share/nginx/html", self.staging)
        self.assertNotIn("/usr/share/nginx/html", self.production)


class ExampleProfileTests(unittest.TestCase):
    """The committed examples: placeholders only, and a valid production profile."""

    def setUp(self):
        self.staging_text = read(ENV_STAGING)
        self.production_text = read(ENV_PRODUCTION)
        self.staging = parse_env(self.staging_text)
        self.production = parse_env(self.production_text)

    def test_no_example_carries_a_credential(self):
        for name, text in (
            ("staging", self.staging_text),
            ("production", self.production_text),
        ):
            found = find_credentials(text)
            self.assertEqual(
                found,
                [],
                f"the {name} example carries credential-shaped content: {found}",
            )

    def test_every_secret_in_an_example_is_a_placeholder(self):
        for name, values in (
            ("staging", self.staging),
            ("production", self.production),
        ):
            for key, value in values.items():
                if not value or not SECRET_NAME.search(key):
                    continue
                self.assertIn(
                    "REPLACE_ME",
                    value,
                    f"{name}: {key} is not a placeholder",
                )
            self.assertIn("REPLACE_ME", values["DATABASE_URL"])

    def test_the_examples_do_not_carry_the_development_fallback(self):
        for values in (self.staging, self.production):
            self.assertNotEqual(
                values["JWT_SECRET_KEY"],
                "your-secret-key-change-this-in-production",
            )

    def test_the_staging_profile_satisfies_the_production_validator(self):
        from site_gpt.app.core import config

        self.assertEqual(
            config.production_config_errors(self.staging),
            [],
            "the committed staging profile would not boot in production",
        )

    def test_the_production_profile_satisfies_the_production_validator(self):
        from site_gpt.app.core import config

        self.assertEqual(
            config.production_config_errors(self.production),
            [],
            "the committed production profile would not boot in production",
        )

    def test_a_missing_required_value_is_refused(self):
        from site_gpt.app.core import config

        for name in REQUIRED_IN_PRODUCTION:
            with self.subTest(missing=name):
                values = {
                    key: value
                    for key, value in self.staging.items()
                    if key != name
                }
                self.assertIn(
                    name,
                    config.production_config_errors(values),
                    f"the validator accepted a profile without {name}",
                )

    def test_an_unsafe_value_is_refused(self):
        from site_gpt.app.core import config

        for name, value in (
            ("JWT_SECRET_KEY", "your-secret-key-change-this-in-production"),
            ("CORS_ORIGINS", "*"),
            ("SQL_ECHO", "true"),
            ("RATE_LIMIT_BACKEND", "memory"),
            ("DOCS_ENABLED", "true"),
            ("TRUSTED_PROXY_IPS", "not-an-ip"),
        ):
            with self.subTest(value=name):
                values = dict(self.staging)
                values[name] = value
                self.assertIn(name, config.production_config_errors(values))

    def test_the_console_stays_off_without_an_operator_allowlist(self):
        from site_gpt.app.core import config

        for values in (self.staging, self.production):
            self.assertEqual(values["PLATFORM_CONSOLE_ENABLED"], "false")
            self.assertEqual(
                config.production_config_errors(values),
                [],
            )

    def test_the_console_would_need_the_operator_allowlist(self):
        from site_gpt.app.core import config

        values = dict(self.staging)
        values["PLATFORM_CONSOLE_ENABLED"] = "true"
        self.assertIn(
            "OPERATOR_ALLOWED_NETWORKS",
            config.production_config_errors(values),
        )

    def test_the_two_profiles_are_different_documents(self):
        self.assertNotEqual(self.staging, self.production)
        self.assertEqual(self.staging["REDIS_HOST"], "redis")
        self.assertNotEqual(self.production["REDIS_HOST"], "redis")
        self.assertNotEqual(self.staging["CORS_ORIGINS"], self.production["CORS_ORIGINS"])

    def test_the_redis_timeout_outlives_the_stream_heartbeat(self):
        for values in (self.staging, self.production):
            self.assertGreater(
                float(values["REDIS_SOCKET_TIMEOUT_SECONDS"]),
                float(values["INBOX_STREAM_HEARTBEAT_SECONDS"]),
            )

    def test_the_upload_ceiling_in_the_profile_matches_the_application(self):
        ceiling = max_upload_mb_default()
        for values in (self.staging, self.production):
            self.assertEqual(int(values["MAX_UPLOAD_MB"]), ceiling)

    def test_both_profiles_select_the_object_store(self):
        # The uploaded bytes go to the bucket in every deployment; the local
        # backend is refused under the production profile.
        for name, values in (("staging", self.staging), ("production", self.production)):
            with self.subTest(profile=name):
                self.assertEqual(values["STORAGE_BACKEND"], "s3")
                self.assertTrue(values["OBJECT_STORAGE_BUCKET"])
                self.assertTrue(values["OBJECT_STORAGE_PREFIX"])
                self.assertTrue(values["OBJECT_STORAGE_ACCESS_KEY"])
                self.assertTrue(values["OBJECT_STORAGE_SECRET_KEY"])


class RunbookTests(unittest.TestCase):
    """The runbook has to say the things an operator cannot infer."""

    def setUp(self):
        self.text = read(RUNBOOK)
        self.lower = self.text.lower()

    def test_the_deploy_order_is_stated(self):
        line = next(
            (
                line
                for line in self.text.splitlines()
                if "migrate (expand-only)" in line
            ),
            None,
        )
        self.assertIsNotNone(line, "the deploy order is not stated")
        positions = [line.index(token) for token in ("migrate", "worker", "API", "SPA")]
        self.assertEqual(
            positions,
            sorted(positions),
            "the deploy order is not migrate -> worker -> API -> SPA",
        )

    def test_the_expand_contract_rule_is_stated(self):
        self.assertIn("expand now, contract later", self.lower)
        self.assertIn("backward compatible", self.lower)

    def test_the_no_downgrade_rollback_rule_is_stated(self):
        self.assertIn("alembic downgrade", self.lower)
        self.assertIn("not the rollback path", self.lower)

    def test_the_recovery_objectives_are_stated(self):
        self.assertRegex(self.text, r"RPO\s*24")
        self.assertRegex(self.text, r"RTO\s*8")

    def test_the_object_store_state_is_recorded(self):
        # The adapter landed, so the runbook has to say where the bytes go and
        # that no volume is involved — not that no adapter exists.
        self.assertIn("object storage", self.lower)
        self.assertIn("storage adapter", self.lower)
        self.assertIn("no upload volume", self.lower)
        self.assertNotIn("no object-storage adapter", self.lower)

    def test_the_known_gaps_name_their_risk_rows(self):
        for row in ("R2", "R8", "R9", "R13"):
            self.assertIn(row, self.text, f"risk row {row} is not referenced")
        self.assertIn("risk-register-v6.md", self.text)

    def test_the_runbook_points_at_the_approved_topology(self):
        self.assertIn("architecture-v6.md", self.text)
        self.assertIn("preflight-v6.md", self.text)
        self.assertIn("deploy/docker-compose.yml", self.text)
        self.assertIn("deploy/docker-compose.production.yml", self.text)

    def test_the_runbook_states_the_health_and_alert_contract(self):
        for signal in (
            "/health",
            "/health/live",
            "/health/ready",
            "/api/ops/status",
            "scripts/ops_status.py",
            "OPS_STATUS_URLS",
            "OPS_EXPECTED_WORKERS",
        ):
            self.assertIn(signal, self.text)
        for code in (
            "api.database_unreachable",
            "api.redis_unreachable",
            "api.error_rate",
            "worker.count_low",
            "queue.depth_high",
            "redis.durability_unsafe",
        ):
            self.assertIn(code, self.text, f"alert code {code} is not documented")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
