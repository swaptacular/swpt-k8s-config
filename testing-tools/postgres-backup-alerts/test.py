"""Run python3 test.py [overlay] with PyYAML, kustomize and promtool."""

from pathlib import Path
import subprocess
import sys
import tempfile

import yaml


ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "apps" / (sys.argv[1] if len(sys.argv) > 1 else "example")
SERVICE = "db-010"


def inventory(name=SERVICE, created=0, replicas=1, namespace=None):
    labels = f'namespace="{namespace or NAMESPACE}",statefulset="{name}",service="kube-state-metrics"'
    return {
        f'kube_statefulset_created{{{labels}}}': created,
        f'kube_statefulset_replicas{{{labels}}}': replicas,
    }


def spilo(newest=1, count=7, failed=0, segment_found=1, integrity=1, timeline=1, up=1,
          storage=1, errors=0, namespace=None, primary=1, ordinal=0):
    namespace = namespace or NAMESPACE
    labels = (f'namespace="{namespace}",service="{SERVICE}",'
              f'job="{namespace}/spilo",pod="{SERVICE}-{ordinal}"')
    metrics = {
        f'patroni_primary{{{labels}}}': primary,
        f'up{{{labels},endpoint="backup-exporter"}}': up,
        f'walg_backups{{{labels},backup_type="full"}}': count,
        f'walg_storage_up{{{labels}}}': storage,
        f'walg_scrape_errors_total{{{labels}}}': errors,
        f'walg_wal_verify_status{{{labels},operation="integrity"}}': integrity,
        f'walg_wal_verify_status{{{labels},operation="timeline"}}': timeline,
        f'walg_wal_integrity_status{{{labels},timeline_id="1"}}': segment_found,
        f'pg_stat_archiver_failed_count{{{labels}}}': failed,
    }
    if count:
        metrics.update({
            f'walg_backup_info{{{labels},backup_name="base",backup_type="full"}}': 1,
            f'walg_backup_finish_timestamp{{{labels},backup_name="base"}}': newest,
            # A newer delta must not reset the full backup age.
            f'walg_backup_info{{{labels},backup_name="delta",backup_type="delta"}}': 1,
            f'walg_backup_finish_timestamp{{{labels},backup_name="delta"}}': 90000,
        })
    return metrics


def firing(alert, severity):
    return {
        "labels": (f'ALERTS{{alertname="Postgres{alert}",alertstate="firing",'
                   f'namespace="{NAMESPACE}",service="{SERVICE}",severity="{severity}"}}'),
        "value": 1,
    }


def scenario(name, series, expectations):
    # Test the entire firing set at each minute specified, including unexpected alerts.
    end = max(expectations)
    return {
        "name": name,
        "interval": "1m",
        "input_series": [
            {"series": key, "values": f"{v}+0x{end}" if isinstance(v, int) else v}
            for key, v in series.items() if v is not None
        ],
        "promql_expr_test": [
            {"expr": 'ALERTS{alertstate="firing"}', "eval_time": f"{minute}m",
             "exp_samples": expected}
            for minute, expected in expectations.items()
        ],
    }


def check(manifest):
    overdue = firing("BackupOverdue", "warning")
    critical = firing("BackupCritical", "critical")
    low = firing("BackupRetentionLow", "warning")
    integrity = firing("WALIntegrityFailure", "critical")
    archiver = firing("WALArchivingFailed", "warning")
    blind = firing("BackupMonitoringMissing", "critical")
    check_failed = firing("BackupCheckFailed", "warning")
    other = "another-node" if NAMESPACE == "other-node" else "other-node"
    tests = [
        scenario("ignore another namespace with the same database name",
                 {**inventory(), **spilo(), **inventory(created=-300000, namespace=other),
                  **spilo(namespace=other, up=0, integrity=0, count=0, storage=0,
                          segment_found=0, failed="0 1+0x70")}, {10: [], 15: [], 60: []}),
        scenario("daily backup missed twice, then recovered",
                 {**inventory(), **spilo(newest="1+0x2890 173460")},
                 {1565: [], 1566: [overdue], 2885: [overdue], 2886: [critical], 2891: []}),
        scenario("new installation with no backups", {**inventory(), **spilo(count=0, segment_found=None)},
                 {1440: [], 1566: [overdue], 2886: [critical], 4380: [critical], 4381: [critical, low]}),
        scenario("low retention on existing cluster", {**inventory(created=-300000), **spilo(count=2)},
                 {59: [], 60: [low]}),
        scenario("brief gap during backup", {**inventory(), **spilo(segment_found="0 1+0x15")},
                 {0: [], 10: [], 15: []}),
        scenario("persistent missing segments", {**inventory(), **spilo(segment_found=0)},
                 {9: [], 10: [integrity]}),
        scenario("integrity failure", {**inventory(), **spilo(integrity=0)}, {10: [integrity]}),
        scenario("failed timeline verification", {**inventory(), **spilo(timeline=0)},
                 {9: [], 10: [integrity]}),
        scenario("WAL verification warning", {**inventory(), **spilo(integrity=2)},
                 {29: [], 30: [check_failed]}),
        scenario("unknown timeline status", {**inventory(), **spilo(timeline=-1)},
                 {29: [], 30: [check_failed]}),
        scenario("storage unavailable despite cached backups",
                 {**inventory(), **spilo(storage="0+0x30 1")},
                 {29: [], 30: [check_failed], 31: []}),
        scenario("storage recovers at the warning boundary",
                 {**inventory(), **spilo(storage="0+0x29 1")},
                 {29: [], 30: []}),
        scenario("one startup error", {**inventory(), **spilo(errors="0 1+0x30")},
                 {11: [], 25: []}),
        scenario("repeated command errors despite cached backups",
                 {**inventory(), **spilo(errors="0 1+0x9 2+0x25")},
                 {21: [], 31: [], 36: []}),
        scenario("command fails every ten minutes, then recovers",
                 {**inventory(), **spilo(errors="0 1+0x9 2+0x9 3+0x9 4+0x9 5+0x9 6+0x9 7+0x30")},
                 {40: [], 41: [check_failed], 60: [check_failed], 76: []}),
        scenario("positive count but missing finish time", {**inventory(), **spilo(newest=None)},
                 {15: [blind]}),
        scenario("missing per-timeline data", {**inventory(), **spilo(segment_found=None)},
                 {15: [blind]}),
        scenario("legacy zero failure gauge during rollout",
                 {**inventory(), **spilo(),
                  f'walg_wal_integrity_status{{job="{NAMESPACE}/spilo",namespace="{NAMESPACE}",'
                  f'service="{SERVICE}",pod="{SERVICE}-0",status="FAILURE"}}': 0},
                 {10: [], 15: []}),
        scenario("ignore errors on a replica",
                 {**inventory(), **spilo(), **spilo(primary=0, ordinal=1, storage=0, integrity=0)},
                 {15: [], 30: []}),
        scenario("a replica cannot hide low retention or a missing timestamp",
                 {**inventory(created=-300000), **spilo(count=2, newest=None),
                  **spilo(primary=0, ordinal=1)}, {60: [blind, low]}),
        scenario("archive counter reset, then one failure",
                 {**inventory(), **spilo(failed="5 0 0 1+0x17")},
                 {1: [], 3: [archiver], 20: []}),
        scenario("lost discovery, ignoring unrelated and scaled-down workloads",
                 {**inventory(), **inventory("dragonfly"), **inventory("db-01", replicas=0)},
                 {14: [], 15: [blind]}),
        scenario("scrape succeeds but WAL metric missing", {**inventory(), **spilo(integrity=None)},
                 {15: [blind]}),
        scenario("exporter down, then recovered", {**inventory(), **spilo(up="0+0x15 1")},
                 {14: [], 15: [blind], 16: []}),
        scenario("healthy replica needs no WAL-G metrics",
                 {**inventory(), **spilo(),
                  f'up{{job="{NAMESPACE}/spilo",namespace="{NAMESPACE}",service="{SERVICE}",'
                  f'pod="{SERVICE}-1",endpoint="backup-exporter"}}': 1},
                 {15: []}),
        scenario("healthy replica does not mask failed primary scrape",
                 {**inventory(), **spilo(up=0),
                  f'up{{job="{NAMESPACE}/spilo",namespace="{NAMESPACE}",service="{SERVICE}",'
                  f'pod="{SERVICE}-1",endpoint="backup-exporter"}}': 1},
                 {15: [blind]}),
    ]

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        spec = manifest["spec"]
        (path / "rules.yaml").write_text(yaml.safe_dump(spec))
        (path / "tests.yaml").write_text(yaml.safe_dump({
            "rule_files": ["rules.yaml"], "evaluation_interval": "1m", "tests": tests,
        }))
        subprocess.run(["promtool", "check", "rules", "rules.yaml"], cwd=path, check=True)
        subprocess.run(["promtool", "test", "rules", "tests.yaml"], cwd=path, check=True)


# Build only installed nodes. The overlay supplies the namespace in the expressions.
nodes = 0
for directory in sorted(OVERLAY.iterdir()):
    if not (directory / "kustomization.yaml").exists():
        continue
    output = subprocess.check_output([
        "kustomize", "build", "--load-restrictor", "LoadRestrictionsNone", directory,
    ])
    docs = list(yaml.load_all(output, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)))
    if not any(d["kind"] == "postgresql" for d in docs):
        continue
    manifest, = [d for d in docs if d["kind"] == "PrometheusRule"
                 and d["metadata"]["name"] == "postgres-backup-alerts"]
    NAMESPACE = manifest["metadata"]["namespace"]
    assert NAMESPACE == directory.name
    assert "NAMESPACE" not in str(manifest)
    print(f"Testing {NAMESPACE}", flush=True)
    check(manifest)
    nodes += 1
assert nodes, "No PostgreSQL nodes found"
