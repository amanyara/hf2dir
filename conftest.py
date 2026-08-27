import os
import sys

# Ensure the project root (containing the `app` package) is importable and that
# tests never touch real volumes: point state at a temp dir under the repo.
ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("DB_PATH", ":memory:")
os.environ.setdefault("LOG_DIR", os.path.join(ROOT, ".pytest_logs"))
os.environ.setdefault("CONFIG_YAML", os.path.join(ROOT, "config", "config.example.yaml"))
os.environ.setdefault("NOTIFY_DRY_RUN", "true")
