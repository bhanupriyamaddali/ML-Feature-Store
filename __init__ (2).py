"""
Feature computation pipeline with Pandas-based transforms,
schema validation, and statistical drift detection.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd
from scipy import stats

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Transform base classes
# ---------------------------------------------------------------------------


class FeatureTransform(ABC):
    """Base class for all feature transformations."""

    @abstractmethod
    def fit(self, df: pd.DataFrame) -> "FeatureTransform":
        ...

    @abstractmethod
    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        ...

    def fit_transform(self, df: pd.DataFrame) -> pd.DataFrame:
        return self.fit(df).transform(df)


class StandardScalerTransform(FeatureTransform):
    def __init__(self, columns: list[str]):
        self.columns = columns
        self._mean: Optional[pd.Series] = None
        self._std: Optional[pd.Series] = None

    def fit(self, df: pd.DataFrame) -> "StandardScalerTransform":
        self._mean = df[self.columns].mean()
        self._std = df[self.columns].std().replace(0, 1)
        return self

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df[self.columns] = (df[self.columns] - self._mean) / self._std
        return df


class LogTransform(FeatureTransform):
    def __init__(self, columns: list[str], shift: float = 1.0):
        self.columns = columns
        self.shift = shift

    def fit(self, df: pd.DataFrame) -> "LogTransform":
        return self

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        for col in self.columns:
            df[col] = np.log1p(df[col] + self.shift - 1)
        return df


class BucketizerTransform(FeatureTransform):
    """Equal-frequency bucketization (quantile binning)."""

    def __init__(self, column: str, n_bins: int = 10, output_col: Optional[str] = None):
        self.column = column
        self.n_bins = n_bins
        self.output_col = output_col or f"{column}_bin"
        self._bins: Optional[list[float]] = None

    def fit(self, df: pd.DataFrame) -> "BucketizerTransform":
        _, self._bins = pd.qcut(df[self.column].dropna(), self.n_bins, retbins=True, duplicates="drop")
        return self

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df[self.output_col] = pd.cut(df[self.column], bins=self._bins, labels=False, include_lowest=True)
        return df


# ---------------------------------------------------------------------------
# Drift detection
# ---------------------------------------------------------------------------


@dataclass
class DriftResult:
    feature: str
    statistic: float
    p_value: float
    drifted: bool
    method: str


class DriftDetector:
    """
    Statistical drift detection using KS test (continuous) and
    Chi-squared (categorical). Flags features that exceed a p-value threshold.

    References
    ----------
    Kolmogorov-Smirnov: Massey (1951), JASA
    Chi-squared: Pearson (1900)
    """

    def __init__(self, p_threshold: float = 0.05):
        self.p_threshold = p_threshold
        self._reference_stats: dict[str, dict] = {}

    def fit_reference(self, df: pd.DataFrame) -> None:
        """Store reference distribution statistics."""
        for col in df.columns:
            if pd.api.types.is_numeric_dtype(df[col]):
                self._reference_stats[col] = {
                    "type": "continuous",
                    "data": df[col].dropna().values,
                }
            else:
                counts = df[col].value_counts(normalize=True)
                self._reference_stats[col] = {
                    "type": "categorical",
                    "distribution": counts,
                }
        logger.info("Drift detector fitted on %d features", len(self._reference_stats))

    def detect(self, df: pd.DataFrame) -> list[DriftResult]:
        results = []
        for col in df.columns:
            if col not in self._reference_stats:
                continue
            ref = self._reference_stats[col]
            try:
                if ref["type"] == "continuous":
                    stat, p = stats.ks_2samp(ref["data"], df[col].dropna().values)
                    method = "KS"
                else:
                    # Align categories
                    ref_dist = ref["distribution"]
                    cur_dist = df[col].value_counts(normalize=True)
                    all_cats = ref_dist.index.union(cur_dist.index)
                    ref_freq = ref_dist.reindex(all_cats, fill_value=0).values
                    cur_freq = cur_dist.reindex(all_cats, fill_value=0).values
                    # avoid zero expected frequencies
                    ref_freq = np.maximum(ref_freq, 1e-10)
                    cur_freq = np.maximum(cur_freq, 1e-10)
                    stat, p = stats.chisquare(cur_freq, f_exp=ref_freq)
                    method = "Chi2"

                results.append(
                    DriftResult(
                        feature=col,
                        statistic=float(stat),
                        p_value=float(p),
                        drifted=p < self.p_threshold,
                        method=method,
                    )
                )
            except Exception as exc:
                logger.warning("Drift check failed for %s: %s", col, exc)

        drifted = [r for r in results if r.drifted]
        if drifted:
            logger.warning(
                "Drift detected in %d/%d features: %s",
                len(drifted),
                len(results),
                [r.feature for r in drifted],
            )
        return results


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


@dataclass
class PipelineStep:
    name: str
    transform: FeatureTransform


class FeaturePipeline:
    """
    Sequential feature transformation pipeline with optional drift monitoring.

    Example
    -------
    >>> pipeline = FeaturePipeline(name="user_features")
    >>> pipeline.add_step("scale", StandardScalerTransform(["age", "ltv"]))
    >>> pipeline.add_step("log_spend", LogTransform(["total_spend"]))
    >>> fitted = pipeline.fit(train_df)
    >>> features = fitted.transform(prod_df)
    """

    def __init__(self, name: str, drift_threshold: float = 0.05):
        self.name = name
        self._steps: list[PipelineStep] = []
        self._drift_detector = DriftDetector(p_threshold=drift_threshold)
        self._fitted = False

    def add_step(self, name: str, transform: FeatureTransform) -> "FeaturePipeline":
        self._steps.append(PipelineStep(name=name, transform=transform))
        return self

    def fit(self, df: pd.DataFrame) -> "FeaturePipeline":
        current = df.copy()
        for step in self._steps:
            current = step.transform.fit_transform(current)
            logger.debug("Fitted step '%s'", step.name)
        self._drift_detector.fit_reference(current)
        self._fitted = True
        return self

    def transform(
        self,
        df: pd.DataFrame,
        check_drift: bool = True,
    ) -> tuple[pd.DataFrame, list[DriftResult]]:
        if not self._fitted:
            raise RuntimeError("Pipeline not fitted. Call fit() first.")
        current = df.copy()
        for step in self._steps:
            current = step.transform.transform(current)

        drift_results: list[DriftResult] = []
        if check_drift:
            drift_results = self._drift_detector.detect(current)

        return current, drift_results

    def fit_transform(self, df: pd.DataFrame) -> tuple[pd.DataFrame, list[DriftResult]]:
        self.fit(df)
        return self.transform(df, check_drift=False)
