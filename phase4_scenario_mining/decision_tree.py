"""Find traffic conditions associated with a large pairwise performance gap."""

import math

import pandas as pd
from sklearn.tree import DecisionTreeClassifier


TRAFFIC_FEATURES = ["Q", "D", "P", "r", "B", "A"]


def analyze_controller_pair(
    performance: pd.DataFrame,
    controller1: str,
    controller2: str,
    performance_metric: str,
    gap_threshold: float,
) -> tuple[DecisionTreeClassifier, pd.DataFrame]:
    """Fit a tree for one pair and return it with its leaf conditions."""
    if controller1 == controller2:
        raise ValueError("Choose two distinct controllers.")
    if not math.isfinite(gap_threshold) or gap_threshold < 0:
        raise ValueError("gap_threshold must be finite and nonnegative.")

    controllers = [controller1, controller2]
    pair = performance.loc[
        performance["period"].eq("all_day")
        & performance["controller"].isin(controllers)
    ].pivot(
        index=["scenario_id", *TRAFFIC_FEATURES],
        columns="controller",
        values=performance_metric,
    ).reindex(columns=controllers)

    if pair.empty or pair.isna().any().any():
        raise ValueError("Each scenario in the comparison needs both controller values.")

    gap = (pair[controller1] - pair[controller2]).abs()
    informative = gap.ge(gap_threshold).astype(int).reset_index(drop=True)
    features = pd.get_dummies(
        pair.index.to_frame(index=False)[TRAFFIC_FEATURES],
        columns=["r"],
        prefix_sep="=",
        dtype=int,
    )
    tree = DecisionTreeClassifier(random_state=0)
    tree.fit(features, informative)
    return tree, _summarize_leaves(tree, features, informative)


def _summarize_leaves(
    tree: DecisionTreeClassifier,
    features: pd.DataFrame,
    informative: pd.Series,
) -> pd.DataFrame:
    """Describe each root-to-leaf path and count its training scenarios."""
    structure = tree.tree_
    leaf_stats = informative.groupby(tree.apply(features)).agg(
        scenario_count="size",
        informative_count="sum",
        informative_fraction="mean",
    )
    conditions = {}

    def visit(node: int, path: list[str]) -> None:
        left = structure.children_left[node]
        right = structure.children_right[node]
        if left == right:
            conditions[node] = " AND ".join(path) or "All scenarios"
            return

        feature = features.columns[structure.feature[node]]
        threshold = structure.threshold[node]
        if feature.startswith("r="):
            category = feature.removeprefix("r=")
            visit(left, [*path, f"r != {category}"])
            visit(right, [*path, f"r == {category}"])
        else:
            visit(left, [*path, f"{feature} <= {threshold:.8g}"])
            visit(right, [*path, f"{feature} > {threshold:.8g}"])

    visit(0, [])
    leaf_stats.insert(0, "condition", leaf_stats.index.map(conditions))
    return leaf_stats.reset_index(drop=True)
