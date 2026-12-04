import os

# APP_ENV now defaults to "production". The offline suite exercises dev behaviour
# (dev tokens, unscoped tokens), so pin it before app settings are imported.
os.environ.setdefault("APP_ENV", "dev")

# The suite covers baseline and visit questions over the whole catalog. A deployment's
# baseline-only scope in .env must not leak into it; tests that need a scope set it explicitly.
os.environ["CATALOG_SCOPE_FILE"] = ""
os.environ["NL2SQL_RECORD_SCOPE"] = ""

# A deployment switch in .env must not change the default workflow under test.
os.environ["NL2SQL_PATIENT_OVERVIEW"] = "false"
os.environ["NL2SQL_BROAD_TERMS"] = ""
