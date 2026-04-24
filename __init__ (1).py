online_store:
  host: localhost
  port: 6379
  db: 0
  password: null
  ttl_seconds: 86400
  max_connections: 20

offline_store:
  base_path: data/offline

registry:
  db_path: data/registry.db

serving:
  host: 0.0.0.0
  port: 8000
  workers: 4

monitoring:
  drift_threshold: 0.05
  check_interval_seconds: 3600
