"""App Service must not silently fall back to DuckDB operational state."""

import os
import unittest
from unittest.mock import patch

from api.config import Settings

PG_URL = "postgresql://flux.example/flux"


def _settings(**overrides) -> Settings:
    values = {
        "operational_database_enabled": True,
        "operational_database_url": PG_URL,
        "allow_duckdb_operational_fallback": False,
    }
    values.update(overrides)
    return Settings(**values)


class OperationalDatabaseGuardTests(unittest.TestCase):
    def test_app_service_with_postgres_starts(self) -> None:
        with patch.dict(os.environ, {"WEBSITE_SITE_NAME": "FluxFinOps"}):
            _settings().require_operational_database()

    def test_app_service_refuses_when_flag_is_off(self) -> None:
        with patch.dict(os.environ, {"WEBSITE_SITE_NAME": "FluxFinOps"}):
            with self.assertRaises(RuntimeError) as raised:
                _settings(operational_database_enabled=False).require_operational_database()
        self.assertIn("FLUX_OPERATIONAL_DATABASE_ENABLED", str(raised.exception))

    def test_app_service_refuses_when_url_is_empty(self) -> None:
        with patch.dict(os.environ, {"WEBSITE_SITE_NAME": "FluxFinOps"}):
            with self.assertRaises(RuntimeError) as raised:
                _settings(operational_database_url="").require_operational_database()
        self.assertIn("FLUX_OPERATIONAL_DATABASE_URL", str(raised.exception))

    def test_validate_enforces_the_guard(self) -> None:
        with patch.dict(os.environ, {"WEBSITE_SITE_NAME": "FluxFinOps"}):
            with self.assertRaises(RuntimeError):
                _settings(operational_database_enabled=False).validate()

    def test_rollback_escape_hatch_allows_duckdb(self) -> None:
        with patch.dict(os.environ, {"WEBSITE_SITE_NAME": "FluxFinOps"}):
            _settings(
                operational_database_enabled=False,
                allow_duckdb_operational_fallback=True,
            ).require_operational_database()

    def test_escape_hatch_reads_from_environment(self) -> None:
        with patch.dict(os.environ, {"FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK": "1"}):
            self.assertTrue(Settings().allow_duckdb_operational_fallback)
        with patch.dict(os.environ, {"FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK": "0"}):
            self.assertFalse(Settings().allow_duckdb_operational_fallback)

    def test_local_development_is_unaffected(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEBSITE_SITE_NAME", None)
            _settings(
                operational_database_enabled=False,
                operational_database_url="",
            ).require_operational_database()


if __name__ == "__main__":
    unittest.main()
