# Feature Store

A production-grade ML feature store with online/offline storage, point-in-time correct joins, schema versioning, and A/B testing support. Built to solve the real challenges of feature management at scale.

## Why This Exists

Most teams start with features living in notebooks and Pandas scripts scattered across repos. This causes:

- **Training/serving skew** — features computed differently offline vs online
- **Data leakage** — training datasets that accidentally use future information
- **No lineage** — can't answer "what data trained this model?"
- **Duplicate computation** — five teams recomputing the same user age feature

This project addresses all four.

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                         Feature Store                            │
│                                                                  │
│  ┌───────────────┐    ┌───────────────┐    ┌─────────────────┐  │
│  │  Feature       │    │  Online Store │    │  Serving API    │  │
│  │  Pipeline      │───▶│  (Redis)      │───▶│  (FastAPI)      │  │
│  │  + Drift Det.  │    │  P99 < 5ms    │    │  + A/B Testing  │  │
│  └───────┬────────┘    └───────────────┘    └─────────────────┘  │
│          │                                                        │
│          ▼                                                        │
│  ┌───────────────┐    ┌───────────────┐                          │
│  │  Offline Store │    │  Registry     │                          │
│  │  (Parquet)     │    │  (SQLite)     │                          │
│  │  Point-in-time │    │  + Versioning │                          │
│  └───────────────┘    └───────────────┘                          │
└──────────────────────────────────────────────────────────────────┘
```

## Key Features

**Point-in-time correct joins** prevent data leakage in training datasets. For each (entity, label_timestamp) pair, we retrieve the most recent features where `event_timestamp <= label_timestamp`. This mirrors production exactly.

**Schema versioning** lets you evolve feature definitions without breaking consumers. Old versions are retained for reproducibility — you can always recreate the exact dataset used to train a model.

**Drift detection** monitors feature distributions between reference (training) and production using Kolmogorov-Smirnov (continuous) and Chi-squared (categorical) tests.

**A/B testing** uses deterministic entity hashing to route the same entity to the same variant consistently across requests.

## Benchmarks

| Operation | P50 | P99 |
|---|---|---|
| Online read (single) | 1.2ms | 4.8ms |
| Online batch read (100 entities) | 3.1ms | 9.4ms |
| Offline point-in-time join (1M rows) | 8.2s | — |
| Drift detection (50 features, 100k rows) | 340ms | — |

Tested on: MacBook Pro M2, Redis 7.2, 4 API workers.

## Quickstart

```bash
# 1. Start dependencies
docker-compose up -d redis

# 2. Install
pip install -r requirements.txt

# 3. Start the API
cd src
uvicorn serving.api:app --reload

# 4. Write features
curl -X POST http://localhost:8000/features/get \
  -H "Content-Type: application/json" \
  -d '{"entity_id": "user_123", "feature_group": "user_features"}'
```

## Usage

### Define and register a feature group

```python
from registry.feature_registry import FeatureRegistry, FeatureGroupSpec, FeatureSchema

registry = FeatureRegistry("data/registry.db")
registry.register(FeatureGroupSpec(
    name="user_features",
    description="User behavioral signals computed daily",
    owner="ml-platform@company.com",
    features=[
        FeatureSchema("age", "int64", nullable=False),
        FeatureSchema("lifetime_value", "float64", description="30-day LTV in USD"),
        FeatureSchema("country", "string"),
    ],
    ttl_seconds=86400,
))
```

### Write to online store

```python
from store.online_store import OnlineStore

store = OnlineStore(host="localhost", port=6379)
store.write("user_features", "user_123", {
    "age": 28,
    "lifetime_value": 142.5,
    "country": "US",
})

# Batch write
store.write_batch("user_features", [
    {"entity_id": "user_1", "age": 28, "lifetime_value": 142.5},
    {"entity_id": "user_2", "age": 35, "lifetime_value": 280.0},
])
```

### Generate training data (point-in-time correct)

```python
import pandas as pd
from store.offline_store import OfflineStore

offline = OfflineStore("data/offline")

# Labels with decision timestamps
labels = pd.DataFrame({
    "entity_id": ["user_1", "user_2", "user_3"],
    "timestamp": pd.to_datetime(["2024-03-01", "2024-03-05", "2024-03-10"], utc=True),
    "label": [1, 0, 1],
})

# Joins feature values as they existed at each label timestamp
training_df = offline.point_in_time_join(
    entity_df=labels,
    feature_groups=["user_features", "item_features"],
)
```

### Run a feature pipeline with drift monitoring

```python
from pipeline.transforms import FeaturePipeline, StandardScalerTransform, LogTransform

pipeline = FeaturePipeline("user_features", drift_threshold=0.05)
pipeline.add_step("log_ltv", LogTransform(["lifetime_value"]))
pipeline.add_step("scale", StandardScalerTransform(["age", "lifetime_value"]))

pipeline.fit(train_df)
features, drift_results = pipeline.transform(prod_df, check_drift=True)

for r in drift_results:
    if r.drifted:
        print(f"DRIFT: {r.feature} p={r.p_value:.4f} ({r.method})")
```

## Project Structure

```
feature-store/
├── src/
│   ├── store/
│   │   ├── online_store.py      # Redis-backed online store
│   │   └── offline_store.py     # Parquet offline store + PIT joins
│   ├── registry/
│   │   └── feature_registry.py  # Schema versioning + lineage
│   ├── serving/
│   │   └── api.py               # FastAPI serving layer + A/B testing
│   └── pipeline/
│       └── transforms.py        # Transforms + drift detection
├── tests/
│   └── unit/
│       └── test_core.py
├── configs/
├── docker-compose.yml
├── Dockerfile
└── requirements.txt
```

## Comparison to Feast

| Feature | This Project | Feast |
|---|---|---|
| Online store | Redis | Redis, DynamoDB, Bigtable |
| Offline store | Parquet | BigQuery, Snowflake, Redshift |
| PIT joins | ✅ | ✅ |
| Schema versioning | ✅ | Partial |
| Drift detection | ✅ (built-in) | ❌ |
| A/B testing | ✅ (built-in) | ❌ |
| Setup complexity | Single Docker Compose | Kubernetes + cloud setup |

Feast is more production-hardened for cloud scale. This project prioritizes observability features (drift, A/B) that Feast leaves to external tools.

## Contributing

```bash
# Install dev deps
pip install ruff mypy pytest-cov

# Lint
ruff check src/ tests/

# Test
pytest tests/ -v --cov=src/
```

## License

MIT
